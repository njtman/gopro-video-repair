"""Wrapper behavior without real media; all artifacts live outside the checkout."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

from reporting import run_tests

ROOT = Path(__file__).resolve().parents[1]


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='gopro batch ')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        shutil.copy2(ROOT / 'tools/recover_gopro_batch.sh', self.directory)
        package = self.directory / 'gopro_video_repair'
        package.mkdir()
        (package / '__init__.py').touch()
        self.stub = package / '__main__.py'
        self.env = {**os.environ, 'PYTHONPATH': str(self.directory)}
        self.stub.write_text('''import json, pathlib, sys
with (pathlib.Path(__file__).parents[1] / 'calls.jsonl').open('a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\\n')
sys.exit(1 if pathlib.Path(sys.argv[2]).name == 'GX000002.MP4' else 0)
''')
        for name in ['good.MP4', 'GX000001.MP4', 'GX000002.MP4', 'GX000003.MP4']:
            (self.directory / name).touch()

    def run_batch(self, *names):
        return subprocess.run(['bash', str(self.directory / 'recover_gopro_batch.sh'),
                               str(self.directory), *names], capture_output=True, text=True, env=self.env)

    def calls(self):
        log = self.directory / 'calls.jsonl'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_mixed_batch_continues_after_failure(self):
        (self.directory / 'GL000002.LRV').touch()
        result = self.run_batch('GX000001.MP4', 'GX000002.MP4', 'GX000003.MP4')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        expected = []
        for i in range(1, 4):
            args = [str(self.directory / name) for name in
                    ['good.MP4', f'GX{i:06}.MP4', f'GX{i:06}-fixed.MP4']]
            if i == 2:
                args += ['--lrv', str(self.directory / 'GL000002.LRV')]
            expected.append(args)
        self.assertEqual(self.calls(), expected)
        self.assertIn('2 succeeded, 1 failed', result.stdout)
        self.assertIn('without telemetry', result.stdout)

    def test_unreadable_proxy_blocks_entire_batch(self):
        proxy = self.directory / 'GL000002.LRV'
        proxy.touch()
        proxy.chmod(0)
        self.addCleanup(proxy.chmod, 0o600)
        if os.access(proxy, os.R_OK):
            self.skipTest('Run as a non-root user to test unreadable permissions')
        result = self.run_batch('GX000001.MP4', 'GX000002.MP4')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unreadable proxy', result.stderr)
        self.assertEqual(self.calls(), [])

    def test_preflight_guards(self):
        for names in [('GX000001.MP4', 'GX000001.MP4'), ('../GX000001.MP4',),
                      ('GX999999.MP4',)]:
            with self.subTest(names=names):
                self.assertNotEqual(self.run_batch(*names).returncode, 0)
                self.assertEqual(self.calls(), [])
        (self.directory / 'GX000001-fixed.MP4').touch()
        self.assertNotEqual(self.run_batch('GX000001.MP4').returncode, 0)
        self.assertEqual(self.calls(), [])
        (self.directory / 'good.MP4').unlink()
        self.assertNotEqual(self.run_batch('GX000003.MP4').returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_separate_output_directory(self):
        output = self.directory / 'separate output'
        output.mkdir()
        result = subprocess.run(['bash', str(self.directory / 'recover_gopro_batch.sh'),
                                 '--output-dir', str(output), str(self.directory),
                                 'GX000001.MP4'], capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[0][2], str(output / 'GX000001-fixed.MP4'))

    def test_interrupt_stops_before_next_clip(self):
        self.stub.write_text('''import pathlib, sys, time
p = pathlib.Path(__file__).parents[1]
with (p / 'started').open('a') as log:
    log.write(pathlib.Path(sys.argv[2]).name + '\\n')
time.sleep(30)
''')
        process = subprocess.Popen(['bash', str(self.directory / 'recover_gopro_batch.sh'),
                                    str(self.directory), 'GX000001.MP4', 'GX000003.MP4'],
                                   start_new_session=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=self.env)
        try:
            deadline = time.monotonic() + 5
            while not (self.directory / 'started').exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    self.fail('Batch did not start its first recovery')
                time.sleep(0.05)
            os.killpg(process.pid, signal.SIGINT)
            process.communicate(timeout=5)
            self.assertEqual(process.returncode, 130)
            self.assertEqual((self.directory / 'started').read_text(), 'GX000001.MP4\n')
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()


if __name__ == '__main__':
    raise SystemExit(run_tests(BatchTests))
