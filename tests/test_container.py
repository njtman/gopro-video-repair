"""Exercise the distribution through Docker's real entrypoint and bind mounts."""
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid

from fixtures import make_fixture, make_telemetry_proxy
from reporting import run_tests
from smoke import run

IMAGE = os.environ.get('GOPRO_DOCKER_IMAGE', 'gopro-recovery:test')


class ContainerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='gopro container ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.inputs = self.root / 'input'
        self.output = self.root / 'output'
        self.inputs.mkdir()
        self.output.mkdir()

    def docker_args(self):
        return ['docker', 'run', '--network', 'none', '--read-only',
                '--user', f'{os.getuid()}:{os.getgid()}',
                '--mount', f'type=bind,src={self.inputs},dst=/input,readonly',
                '--mount', f'type=bind,src={self.output},dst=/output']

    def container(self, *args, options=()):
        return subprocess.run(self.docker_args() + ['--rm', *options, IMAGE, *args],
                              capture_output=True, text=True, timeout=120)

    def fixture(self, rate=Fraction(30)):
        return make_fixture(self.inputs, rate, run)

    def validate(self, output, rate=Fraction(30), count=60, telemetry=False):
        report = json.loads(run('ffprobe', '-v', 'error', '-show_streams', '-show_packets',
                                '-of', 'json', str(output)).stdout)
        streams = report['streams']
        video = next(s for s in streams if s['codec_type'] == 'video')
        audio = next(s for s in streams if s['codec_type'] == 'audio')
        self.assertEqual((video['codec_name'], video['codec_tag_string']), ('hevc', 'hvc1'))
        self.assertEqual((audio['codec_name'], int(audio['sample_rate']), audio['channels']), ('aac', 48000, 2))
        packets = [p for p in report['packets'] if p['stream_index'] == video['index']]
        self.assertEqual(len(packets), count)
        tb = Fraction(video['time_base'])
        for i, packet in enumerate(packets):
            self.assertEqual(int(packet['pts']) * tb, i / rate)
            self.assertEqual(int(packet['dts']) * tb, i / rate)
            self.assertEqual(int(packet['duration']) * tb, 1 / rate)
        self.assertEqual(int(video['duration_ts']) * tb, count / rate)
        self.assertEqual(any(s['codec_tag_string'] == 'gpmd' for s in streams), telemetry)
        self.assertEqual(output.stat().st_uid, os.getuid())
        self.assertEqual(output.stat().st_gid, os.getgid())
        self.assertEqual(run('ffmpeg', '-v', 'error', '-i', str(output), '-f', 'null', '-').stderr.strip(), '')
        self.assertEqual(list(self.output.glob('.recover-gopro-*')), [])

    def single(self, rate):
        count = self.fixture(rate)
        result = self.container('single', '/input/good.MP4', '/input/GX000001.MP4', '/output/recovered.MP4')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.validate(self.output / 'recovered.MP4', rate, count)

    def test_single_30_fps(self):
        self.single(Fraction(30))
        output = self.output / 'recovered.MP4'
        before = hashlib.sha256(output.read_bytes()).digest()
        refused = self.container('single', '/input/good.MP4', '/input/GX000001.MP4', '/output/recovered.MP4')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('refusing to overwrite', refused.stderr)
        self.assertEqual(hashlib.sha256(output.read_bytes()).digest(), before)

    def test_single_30000_1001_fps(self):
        self.single(Fraction(30000, 1001))

    def test_single_60000_1001_fps(self):
        self.single(Fraction(60000, 1001))

    def test_single_24000_1001_fps(self):
        self.single(Fraction(24000, 1001))

    def test_single_with_synthetic_telemetry(self):
        self.fixture()
        make_telemetry_proxy(self.inputs / 'matching.LRV', hilights=(500, 1500, 2500, 3500))
        result = self.container('single', '/input/good.MP4', '/input/GX000001.MP4',
                                '/output/recovered.MP4', '--lrv', '/input/matching.LRV')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.validate(self.output / 'recovered.MP4', telemetry=True)
        chapters = json.loads(run('ffprobe', '-v', 'error', '-show_chapters', '-of', 'json',
                                 str(self.output/'recovered.MP4')).stdout)['chapters']
        self.assertEqual([Fraction(chapter['start_time']) for chapter in chapters],
                         [Fraction(1, 2), Fraction(3, 2)])
        def metadata(path):
            return json.loads(run('ffprobe', '-v', 'error', '-select_streams', 'd',
                                  '-show_packets', '-show_data_hash', 'sha256',
                                  '-of', 'json', str(path)).stdout)['packets']
        source = metadata(self.inputs / 'matching.LRV')
        recovered = metadata(self.output / 'recovered.MP4')
        self.assertEqual(len(recovered), 2)
        for original, packet in zip(source[1:3], recovered):
            self.assertEqual(packet['data_hash'], original['data_hash'])
            self.assertEqual(Fraction(packet['pts_time']), Fraction(original['pts_time']) - 1)

    def test_mixed_batch_and_overwrite_refusal(self):
        self.fixture()
        shutil.copy2(self.inputs / 'GX000001.MP4', self.inputs / 'GX000002.MP4')
        make_telemetry_proxy(self.inputs / 'GL000001.LRV')
        args = ('batch', '--output-dir', '/output', '/input', 'GX000001.MP4', 'GX000002.MP4')
        result = self.container(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('without telemetry', result.stdout)
        self.validate(self.output / 'GX000001-fixed.MP4', telemetry=True)
        self.validate(self.output / 'GX000002-fixed.MP4')
        before = {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.output.iterdir()}
        result = self.container(*args)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Preflight failed', result.stderr)
        self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.output.iterdir()})

    def test_batch_continues_after_failure(self):
        self.fixture()
        shutil.copy2(self.inputs / 'GX000001.MP4', self.inputs / 'GX000002.MP4')
        (self.inputs / 'GX000001.MP4').write_bytes(bytes(2048))
        result = self.container('batch', '--output-dir', '/output', '/input', 'GX000001.MP4', 'GX000002.MP4')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('1 succeeded, 1 failed', result.stdout)
        self.assertFalse((self.output / 'GX000001-fixed.MP4').exists())
        self.validate(self.output / 'GX000002-fixed.MP4')

    def test_unreadable_proxy_preflight(self):
        self.fixture()
        # Use Linux-native tmpfs permissions, including on macOS VM file shares.
        result = self.container('-c', 'mkdir /dev/shm/input; cp /input/* /dev/shm/input/; '
                                'touch /dev/shm/input/GL000001.LRV; '
                                'chmod 000 /dev/shm/input/GL000001.LRV; '
                                'exec /app/docker-entrypoint.sh batch --output-dir /output '
                                '/dev/shm/input GX000001.MP4', options=('--entrypoint', '/bin/sh'))
        self.assertEqual(result.returncode, 1)
        self.assertIn('Unreadable proxy', result.stderr)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_help_nonroot_and_source(self):
        result = self.container('--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('single GOOD.MP4', result.stdout)
        (self.inputs / 'protected').write_text('original')
        result = self.container('-c', 'from pathlib import Path\n'
                                'try: Path("/input/protected").write_text("changed")\n'
                                'except OSError: pass\n'
                                'else: raise SystemExit("Input mount was writable")',
                                options=('--entrypoint', 'python3'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.inputs / 'protected').read_text(), 'original')
        result = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint',
                                 'python3', IMAGE, '-c', 'import os; print(os.getuid())'], capture_output=True, text=True, check=True)
        self.assertNotEqual(int(result.stdout), 0)
        result = self.container('invalid-mode')
        self.assertEqual(result.returncode, 2)
        # Check redistribution material through the image, not the build tree.
        result = self.container('-c', 'from pathlib import Path; import hashlib; p=Path("/opt/ffmpeg/source/ffmpeg-8.1.2.tar.xz"); print(hashlib.sha256(p.read_bytes()).hexdigest()); assert Path("/opt/ffmpeg/source/COPYING.LGPLv2.1").is_file()', options=('--entrypoint', 'python3'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('464beb5e7bf0c311e68b45ae2f04e9cc2af88851abb4082231742a74d97b524c', result.stdout)

    def test_stop_reaches_child_processes(self):
        self.fixture()
        helper = self.inputs / 'signal_test.py'
        helper.write_text('''import os, signal, subprocess, sys, time
from pathlib import Path
p = subprocess.Popen(['ffmpeg','-v','info','-re','-stream_loop','-1','-i','/input/good.MP4','-map','0:v','-c','copy','-f','null','-'], stderr=subprocess.PIPE)
stopped = False
def stop(signum, frame):
    global stopped
    stopped = True
signal.signal(signal.SIGTERM, stop)
Path('/output/ready').touch()
while not stopped:
    time.sleep(0.1)
_, errors = p.communicate(timeout=4)
assert b'received signal 15' in errors, errors.decode()
print('CHILD_STOPPED_AFTER_TERM', flush=True)
sys.exit(143)
''')
        name = 'gopro-stop-' + uuid.uuid4().hex
        self.addCleanup(subprocess.run, ['docker', 'rm', '-f', name], capture_output=True)
        module = run('docker', 'run', '--rm', '--entrypoint', 'python3', IMAGE, '-c',
                     'from pathlib import Path; import gopro_video_repair; '
                     'print(Path(gopro_video_repair.__file__).with_name("__main__.py"))').stdout.strip()
        run(*self.docker_args(), '-d', '--name', name, '--mount',
            f'type=bind,src={helper},dst={module},readonly', IMAGE, 'single')
        deadline = time.monotonic() + 15
        while not (self.output / 'ready').exists():
            if time.monotonic() > deadline:
                self.fail('Signal-test process did not start: ' + run('docker', 'logs', name).stdout)
            time.sleep(0.1)
        # Let the child open its input and install FFmpeg's signal handlers.
        time.sleep(1)
        run('docker', 'stop', '--time', '8', name)
        state = json.loads(run('docker', 'inspect', '--format', '{{json .State}}', name).stdout)
        self.assertFalse(state['Running'])
        self.assertEqual(state['ExitCode'], 143)
        self.assertIn('CHILD_STOPPED_AFTER_TERM', run('docker', 'logs', name).stdout)


if __name__ == '__main__':
    raise SystemExit(run_tests(ContainerTests))
