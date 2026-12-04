"""Rebuildable macOS CI tools; no application code or credentials enter the cache."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[3]
RECIPE = ROOT / 'apps/desktop/scripts/build-ffmpeg.sh'


def run(*args, **kwargs):
    subprocess.run(list(map(str, args)), check=True, **kwargs)


def assignment(path, name):
    return re.search(r'^' + name + r'=([\w.]+)$', path.read_text(), re.M)[1]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def download(url, path, expected):
    run('curl', '--fail', '--location', '--retry', '3', '--proto', '=https', url, '-o', path)
    if digest(path) != expected:
        raise ValueError('Source checksum mismatch: ' + str(path))


def verify(prefix, version):
    for name in ('ffmpeg', 'ffprobe'):
        banner = subprocess.check_output([str(prefix / 'ffmpeg/bin' / name), '-version'], text=True)
        if banner.splitlines()[0].split()[2] != version:
            raise ValueError('Unexpected cached ' + name + ' version')
    print('Verified native CI FFmpeg/ffprobe ' + version, flush=True)


def build(prefix):
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise ValueError('These CI tools require Apple Silicon macOS.')
    ffmpeg = json.loads((ROOT / 'apps/desktop/runtime-lock.json').read_text())['ffmpeg']
    docker_recipe = ROOT / 'docker/build-ffmpeg.sh'
    if (assignment(docker_recipe, 'version') != ffmpeg['version']
            or assignment(docker_recipe, 'checksum') != ffmpeg['sha256']):
        raise ValueError('Docker and desktop FFmpeg pins differ; update both before building CI tools.')
    x265_recipe = ROOT / 'docker/build-ci-x265.sh'
    x265_version, x265_sha = (assignment(x265_recipe, name) for name in ('version', 'checksum'))
    build_files = (RECIPE, x265_recipe, ROOT / 'LICENSE', ROOT / 'BUILD-LICENSE', Path(__file__))
    inputs = {'ffmpeg': ffmpeg, 'x265_version': x265_version, 'x265_sha256': x265_sha,
              'build_files': {str(path.relative_to(ROOT)): digest(path) for path in build_files},
              'architecture': platform.machine(), 'deployment_target': '15.0'}
    receipt = prefix / 'inputs.json'
    if receipt.exists() and json.loads(receipt.read_text()) == inputs:
        print('Reusing verified tool cache.', flush=True)
        verify(prefix, ffmpeg['version'])
        return
    if prefix.exists() and any(prefix.iterdir()):
        raise ValueError('Use an empty prefix or a matching cache; refusing to overwrite existing files.')
    sources = prefix / 'source'
    sources.mkdir(parents=True)
    ffmpeg_archive = sources / ('ffmpeg-' + ffmpeg['version'] + '.tar.xz')
    x265_archive = sources / ('x265_' + x265_version + '.tar.gz')
    download(ffmpeg['url'], ffmpeg_archive, ffmpeg['sha256'])
    download('https://github.com/Multicorewareinc/x265/releases/download/' + x265_version + '/' + x265_archive.name,
             x265_archive, x265_sha)
    environment = {**os.environ, 'MACOSX_DEPLOYMENT_TARGET': '15.0',
                   'PKG_CONFIG_PATH': str(prefix / 'x265/lib/pkgconfig')}
    with tempfile.TemporaryDirectory(prefix='gopro-native-ci-build-') as directory:
        work = Path(directory)
        x265, ffmpeg_source = work / 'x265', work / 'ffmpeg'
        for source, archive in ((x265, x265_archive), (ffmpeg_source, ffmpeg_archive)):
            source.mkdir()
            run('tar', '-xf', archive, '-C', source, '--strip-components=1')
        run('cmake', '-S', x265 / 'source', '-B', work / 'x265-build',
            '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_INSTALL_PREFIX=' + str(prefix / 'x265'),
            '-DCMAKE_OSX_DEPLOYMENT_TARGET=15.0', '-DCMAKE_POLICY_VERSION_MINIMUM=3.5',
            '-DENABLE_SHARED=OFF', '-DENABLE_CLI=OFF', '-DENABLE_LIBNUMA=OFF', '-DENABLE_ASSEMBLY=OFF', env=environment)
        run('cmake', '--build', work / 'x265-build', '--parallel', '2', env=environment)
        run('cmake', '--install', work / 'x265-build', env=environment)
        run('bash', RECIPE, ffmpeg_source, prefix / 'ffmpeg',
            '--pkg-config-flags=--static', '--enable-gpl', '--enable-libx265',
            '--enable-encoder=libx265,aac', '--enable-decoder=pcm_s16le,rawvideo,wrapped_avframe',
            '--enable-indev=lavfi', '--enable-filter=testsrc2,sine', env=environment)
        shutil.copy2(x265 / 'COPYING', sources / 'x265-COPYING')
        shutil.copy2(ffmpeg_source / 'COPYING.GPLv2', sources)
    for source in build_files:
        shutil.copy2(source, sources)
    verify(prefix, ffmpeg['version'])
    receipt.write_text(json.dumps(inputs, indent=2) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    args = parser.parse_args()
    build(args.prefix.expanduser().resolve())
