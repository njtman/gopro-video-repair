"""Build/install a wheel and exercise it outside the source checkout."""
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile

from fixtures import make_fixture, make_telemetry_proxy

ROOT = Path(__file__).resolve().parents[1]


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, capture_output=True, text=True, **kwargs)


def check():
    with tempfile.TemporaryDirectory(prefix='gopro-wheel-check-') as name:
        directory = Path(name)
        source = directory/'source'
        source.mkdir()
        for name in ('pyproject.toml', 'README.md', 'LICENSE', 'BUILD-LICENSE'):
            shutil.copy2(ROOT/name, source/name)
        shutil.copytree(ROOT/'src', source/'src', ignore=shutil.ignore_patterns('__pycache__', '*.egg-info'))
        run(sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--wheel-dir', directory/'wheels', source)
        wheel, = (directory/'wheels').glob('*.whl')
        with zipfile.ZipFile(wheel) as archive:
            assert 'gopro_video_repair/resources/application-metadata.json' in archive.namelist()
            assert 'gopro_video_repair/resources/usage-catalog.json' in archive.namelist()
            assert all(name.startswith(('gopro_video_repair/', 'gopro_video_repair-')) for name in archive.namelist())
        venv.EnvBuilder(with_pip=True).create(directory/'installed')
        python = directory/'installed/bin/python'
        run(python, '-m', 'pip', 'install', '--no-deps', '--no-index', wheel)
        environment = {key:value for key,value in os.environ.items()
                       if not key.startswith(('PYTHON', 'GOPRO_'))}
        environment['PYTHONDONTWRITEBYTECODE'] = '1'
        options = {'cwd':directory, 'env':environment}
        run(python, '-m', 'gopro_video_repair', '--help', **options)
        run(directory/'installed/bin/gopro-video-repair', '--help', **options)
        run(python, '-c', 'from gopro_video_repair.application import application_metadata; '
            'from gopro_video_repair.usage import permitted; '
            'assert application_metadata()["environment"] == "development"; '
            'assert permitted("gopro.usage", {"action":"app_opened"})', **options)
        fixture = directory/'fixture'
        fixture.mkdir()
        make_fixture(fixture, Fraction(30), run)
        proxy = fixture/'matching.LRV'
        make_telemetry_proxy(proxy, hilights=(1500, 2500))
        run(python, '-m', 'gopro_video_repair', fixture/'good.MP4',
            fixture/'GX000001.MP4', directory/'cli.MP4', **options)
        request = {'version':1, 'job_id':'wheel-check', 'reference':str(fixture/'good.MP4'),
                   'damaged':str(fixture/'GX000001.MP4'), 'output':str(directory/'worker.MP4'), 'lrv':str(proxy)}
        result = run(directory/'installed/bin/gopro-recovery-worker', '--ffmpeg', shutil.which('ffmpeg'),
                     '--ffprobe', shutil.which('ffprobe'), input=json.dumps(request), **options)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        assert events[-1]['event'] == 'completed'
        assert events[-1]['result']['telemetry_included']
        for name in ('cli.MP4', 'worker.MP4'):
            assert not run('ffmpeg', '-v', 'error', '-i', directory/name, '-f', 'null', '-').stderr.strip()
        report = json.loads(run('ffprobe', '-v', 'error', '-show_chapters', '-of', 'json', directory/'worker.MP4').stdout)
        assert [Fraction(chapter['start_time']) for chapter in report['chapters']] == [Fraction(1, 2), Fraction(3, 2)]
        assert not list(directory.glob('.recover-gopro-*'))
    print('Installed wheel: resources, module/console CLI, worker, telemetry, HiLights and decode checks passed.')


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Run without -O; assertions are required.')
    check()
