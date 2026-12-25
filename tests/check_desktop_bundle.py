"""Check the actual .app with a sanitized worker environment and toy footage.

Host FFmpeg/libx265 generates fixtures; only bundled tools perform recovery.
This is dependency isolation on the development Mac, not clean-Mac validation.
"""
from fractions import Fraction
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import platform
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time

from fixtures import make_fixture, make_telemetry_proxy


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, capture_output=True, text=True, **kwargs)


def check_cancellation(python, worker, ffmpeg, ffprobe, directory, environment):
    damaged = directory / 'cancel-sparse.MP4'
    with damaged.open('wb') as stream:
        stream.truncate(1024 ** 3)
    output = directory / 'cancelled.MP4'
    request = {'version': 1, 'job_id': 'packaged-cancel', 'reference': str(directory / 'good.MP4'),
               'damaged': str(damaged), 'output': str(output), 'lrv': None}
    events = queue.Queue()
    with tempfile.TemporaryFile(mode='w+') as log:
        process = subprocess.Popen(list(map(str, (python, '-B', worker, '--ffmpeg', ffmpeg, '--ffprobe', ffprobe))),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                                   text=True, env=environment, start_new_session=True)
        def read():
            for line in process.stdout:
                events.put(json.loads(line))
            events.put(None)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        observed = []
        try:
            process.stdin.write(json.dumps(request))
            process.stdin.close()
            deadline = time.monotonic() + 10
            while True:
                event = events.get(timeout=max(0.1, deadline - time.monotonic()))
                assert event is not None, 'Worker exited before cancellation stage'
                observed.append(event)
                if event.get('event') == 'stage' and event['index'] == 2:
                    break
            os.killpg(process.pid, signal.SIGINT)
            assert process.wait(timeout=10) == 130
            reader.join(timeout=2)
            assert not reader.is_alive()
            while not events.empty():
                event = events.get_nowait()
                if event is not None:
                    observed.append(event)
            assert observed[-1]['event'] == 'cancelled', observed
            assert not output.exists()
            assert not list(directory.glob('.recover-gopro-*'))
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            process.stdout.close()
    return {'stage': 'recovering_video', 'status': 'passed', 'output_published': False}


def check(app, reporting_check=False):
    if sys.platform != 'darwin':
        raise RuntimeError('Run the packaged-app checks on macOS.')
    if platform.machine() != 'arm64':
        raise RuntimeError('The packaged-app check is scoped to Apple Silicon (arm64).')
    app = app.resolve(strict=True)
    metadata = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    assert metadata['CFBundleName'] == metadata['CFBundleDisplayName'] == 'GoPro Video Repair'
    identifier = 'com.njtman.gopro-recovery.experiment'
    if reporting_check:
        identifier += '.reporting-check'
    assert metadata['CFBundleIdentifier'] == identifier, 'Unexpected installed app identity'
    assert not list(app.rglob('*.dSYM')), 'Debug symbols must stay outside the user download'
    bundle = app / 'Contents/Resources/recovery'
    for name, relative in (('LICENSE', 'engine/LICENSE'), ('BUILD-LICENSE', 'ffmpeg/source/BUILD-LICENSE')):
        expected = (Path(__file__).resolve().parents[1] / name).read_text()
        assert (bundle / relative).read_text() == expected, f'Packaged {name} is stale'
        assert expected in (bundle / 'notices/ACKNOWLEDGMENTS.txt').read_text(), f'Acknowledgments omit {name}'
    try:
        run(sys.executable, '-B', Path(__file__).resolve().parents[1] / 'apps/desktop/scripts/notices.py',
            '--verify', '--bundle', bundle)
    except subprocess.CalledProcessError as error:
        raise RuntimeError('Packaged licensing check failed:\n' + error.stdout + error.stderr) from error
    python = bundle / 'python/bin/python3'
    ffmpeg, ffprobe = (bundle / 'ffmpeg/bin' / name for name in ('ffmpeg', 'ffprobe'))
    worker = bundle / 'engine/worker.py'
    for path in (python, ffmpeg, ffprobe, worker):
        if not path.is_file() or not path.resolve().is_relative_to(app):
            raise RuntimeError(f'Bundled tool missing or escaping the app: {path}')
    run('/usr/bin/codesign', '--verify', '--deep', '--strict', app)
    manifest = json.loads((bundle / 'manifest.json').read_text())
    assert manifest['target'] == 'aarch64-apple-darwin', manifest['target']
    assert manifest['minimum_macos'] == '27.0', manifest['minimum_macos']
    assert metadata['LSMinimumSystemVersion'] == manifest['minimum_macos'], metadata.get('LSMinimumSystemVersion')
    current_macos = run('/usr/bin/sw_vers', '-productVersion').stdout.strip()
    assert tuple(map(int, current_macos.split('.'))) >= tuple(map(int, manifest['minimum_macos'].split('.')))
    python_version = '.'.join(manifest['python']['version'].split('.')[:2])
    canonical = bundle / 'python/bin' / ('python' + python_version)
    assert canonical.is_file() and not canonical.is_symlink()
    assert not (bundle / 'python/lib' / f'libpython{python_version}.dylib').exists(), 'Unused libpython was bundled'
    for name in ('python', 'python3'):
        alias = bundle / 'python/bin' / name
        assert alias.is_symlink(), f'Python alias was materialized as a duplicate: {alias}'
        assert not Path(os.readlink(alias)).is_absolute()
        assert alias.resolve(strict=True) == canonical
    links = []
    for path in bundle.rglob('*'):
        if path.is_symlink():
            assert not Path(os.readlink(path)).is_absolute(), path
            assert path.resolve(strict=True).is_relative_to(bundle), path
            links.append(str(path.relative_to(bundle)))
    package = bundle / 'python/lib' / ('python' + python_version) / 'site-packages/gopro_video_repair'
    for filename, field in (('recovery.py', 'engine_sha256'), ('worker.py', 'worker_sha256')):
        if hashlib.sha256((package / filename).read_bytes()).hexdigest() != manifest[field]:
            raise RuntimeError('Packaged engine does not match its build manifest: ' + filename)
    source_receipt = json.loads((bundle / 'ffmpeg/source/runtime-lock.json').read_text())
    archive = bundle / 'ffmpeg/source' / ('ffmpeg-' + source_receipt['version'] + '.tar.xz')
    if hashlib.sha256(archive.read_bytes()).hexdigest() != source_receipt['sha256']:
        raise RuntimeError('Bundled FFmpeg corresponding source hash differs.')
    # Reject accidental linkage to the build machine's Homebrew or task paths.
    macho_magic = {b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'}
    macho_count = 0
    for path in app.rglob('*'):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open('rb') as source:
            magic = source.read(4)
        if magic not in macho_magic:
            continue
        macho_count += 1
        architectures = run('/usr/bin/lipo', '-archs', path).stdout.split()
        assert architectures == ['arm64'], f'Unexpected architecture(s) in app: {path}: {architectures}'
        dependencies = run('/usr/bin/otool', '-L', path).stdout.splitlines()[1:]
        for line in dependencies:
            dependency = line.strip().split(' (compatibility version')[0]
            if dependency.startswith('/') and not dependency.startswith(('/usr/lib/', '/System/Library/')):
                raise RuntimeError(f'External build-machine dependency: {path}: {dependency}')
    clean_environment = {'PATH': '/usr/bin:/bin', 'PYTHONUTF8': '1',
                         'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUNBUFFERED': '1', 'PYTHONOPTIMIZE': '0'}
    run(python, '-I', '-B', '-c', """
from importlib.util import find_spec
for module in ('pip', 'ensurepip', 'tkinter', '_tkinter', 'sentry_sdk', 'urllib3', 'certifi'):
    assert find_spec(module) is None, f'Unused desktop module was bundled: {module}'
""", env=clean_environment)
    cases = []
    with tempfile.TemporaryDirectory(prefix='gopro-packaged-check-') as name:
        directory = Path(name)
        frames = make_fixture(directory, Fraction(30), run)
        proxy = directory / 'matching.LRV'
        make_telemetry_proxy(proxy, hilights=(500, 1500, 2500, 3500))
        for telemetry in (False, True):
            output = directory / ('with-telemetry.MP4' if telemetry else 'without-telemetry.MP4')
            request = {'version': 1, 'job_id': 'packaged-check', 'reference': str(directory / 'good.MP4'),
                       'damaged': str(directory / 'GX000001.MP4'), 'output': str(output),
                       'lrv': str(proxy) if telemetry else None}
            result = run(python, '-B', worker, '--ffmpeg', ffmpeg, '--ffprobe', ffprobe,
                         input=json.dumps(request), env=clean_environment, timeout=30)
            events = [json.loads(line) for line in result.stdout.splitlines()]
            assert events[0]['event'] == 'started'
            assert Path(events[0]['python']).resolve().is_relative_to(app)
            assert all(Path(tool).resolve().is_relative_to(app) for tool in events[0]['tools'].values())
            assert events[-1]['event'] == 'completed', events
            assert events[-1]['result']['telemetry_included'] == telemetry
            report = json.loads(run(ffprobe, '-v', 'error', '-show_streams', '-show_packets', '-show_chapters', '-of', 'json', output,
                                    env=clean_environment).stdout)
            assert [Fraction(chapter['start_time']) for chapter in report['chapters']] == (
                [Fraction(1, 2), Fraction(3, 2)] if telemetry else []), 'HiLight timing mismatch'
            video = next(s for s in report['streams'] if s['codec_type'] == 'video')
            audio = next(s for s in report['streams'] if s['codec_type'] == 'audio')
            assert (video['codec_name'], video['codec_tag_string']) == ('hevc', 'hvc1')
            assert (audio['codec_name'], audio['sample_rate'], audio['channels']) == ('aac', '48000', 2)
            packets = [p for p in report['packets'] if p['codec_type'] == 'video']
            assert len(packets) == frames
            for index, packet in enumerate(packets):
                for key in ('pts', 'dts'):
                    assert int(packet[key]) * Fraction(video['time_base']) == Fraction(index, 30)
                assert int(packet['duration']) * Fraction(video['time_base']) == Fraction(1, 30)
            assert run(ffmpeg, '-v', 'error', '-i', output, '-f', 'null', '-', env=clean_environment).stderr.strip() == ''
            assert not list(directory.glob('.recover-gopro-*'))
            cases.append({'telemetry': telemetry, 'status': 'passed', 'video_frames': frames,
                          'hilights': len(report['chapters'])})
        cancellation = check_cancellation(python, worker, ffmpeg, ffprobe, directory, clean_environment)
    return {'app': str(app), 'name': metadata['CFBundleDisplayName'], 'identifier': metadata['CFBundleIdentifier'],
            'architecture': manifest['target'], 'minimum_macos': manifest['minimum_macos'],
            'validated_on': current_macos, 'python': manifest['python']['version'],
            'ffmpeg': manifest['ffmpeg']['version'], 'macho_files_audited': macho_count,
            'environment': clean_environment, 'cases': cases, 'cancellation': cancellation,
            'runtime_relative_symlinks': len(links),
            'license_notices': 'passed',
            'clean_machine_validation': 'not performed', 'notarization': 'not performed'}


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Run without Python -O; assertions are required.')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('app', type=Path)
    parser.add_argument('--distribution', action='store_true', help='Also require Developer ID, hardened runtime, a stapled ticket and Gatekeeper acceptance.')
    parser.add_argument('--reporting-check', action='store_true', help='Expect the isolated beta app identifier.')
    args = parser.parse_args()
    distribution = None
    if args.distribution:
        distribution = json.loads(run(sys.executable, '-B', Path(__file__).resolve().parents[1] /
                                      'apps/desktop/scripts/release_macos.py', 'verify', args.app,
                                      '--notarized').stdout)
    report = check(args.app, reporting_check=args.reporting_check)
    if distribution:
        report['distribution'] = distribution
        report['notarization'] = 'passed'
    print(json.dumps(report, indent=2))
