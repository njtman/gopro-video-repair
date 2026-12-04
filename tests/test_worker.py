"""Exercise the real worker protocol, synthetic recovery and process cancellation."""
from fractions import Fraction
import json
import os
from pathlib import Path
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from fixtures import make_fixture, make_telemetry_proxy
from reporting import run_tests

ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(os.environ.get('GOPRO_WORKER_SCRIPT', str(ROOT / 'tools/worker.py')))
FFMPEG = os.environ.get('GOPRO_WORKER_FFMPEG') or shutil.which('ffmpeg')
FFPROBE = os.environ.get('GOPRO_WORKER_FFPROBE') or shutil.which('ffprobe')


def run(*args):
    return subprocess.run(list(map(str, args)), check=True, capture_output=True, text=True)


class WorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = tempfile.TemporaryDirectory(prefix='gopro-worker-fixture-')
        cls.addClassCleanup(cls.fixture.cleanup)
        cls.source = Path(cls.fixture.name)
        cls.frames = make_fixture(cls.source, Fraction(30), run)
        cls.proxy = cls.source / 'GL000001.LRV'
        make_telemetry_proxy(cls.proxy)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='gopro worker output ')
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.output = self.directory / 'recovered.MP4'
        self.request = {'version': 1, 'job_id': 'test-job',
                        'reference': str(self.source / 'good.MP4'),
                        'damaged': str(self.source / 'GX000001.MP4'),
                        'output': str(self.output), 'lrv': None}

    def command(self, ffmpeg=FFMPEG):
        return [sys.executable, '-B', str(WORKER), '--ffmpeg', ffmpeg, '--ffprobe', FFPROBE]

    def invoke(self, request=None):
        result = subprocess.run(self.command(), input=json.dumps(request or self.request),
                                capture_output=True, text=True, timeout=30)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertTrue(events, result.stderr)
        self.assertTrue(all(event['version'] == 1 for event in events))
        return result, events

    def test_recovers_without_lrv_with_separate_logs_and_exact_timing(self):
        result, events = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([e['event'] for e in events], ['started'] + ['stage'] * 7 + ['completed'])
        self.assertEqual([e['index'] for e in events if e['event'] == 'stage'], list(range(1, 8)))
        self.assertTrue(all(e['job_id'] == 'test-job' for e in events))
        summary = events[-1]['result']
        self.assertFalse(summary['telemetry_included'])
        self.assertEqual(summary['frame_rate'], '30/1')
        self.assertIn('[2/7]', result.stderr)
        report = json.loads(run(FFPROBE, '-v', 'error', '-show_streams', '-show_packets', '-of', 'json', self.output).stdout)
        video = next(s for s in report['streams'] if s['codec_type'] == 'video')
        audio = next(s for s in report['streams'] if s['codec_type'] == 'audio')
        self.assertEqual((video['codec_name'], video['codec_tag_string']), ('hevc', 'hvc1'))
        self.assertEqual((audio['codec_name'], audio['sample_rate'], audio['channels']), ('aac', '48000', 2))
        packets = [p for p in report['packets'] if p['codec_type'] == 'video']
        self.assertEqual(len(packets), self.frames)
        base = Fraction(video['time_base'])
        for index, packet in enumerate(packets):
            self.assertEqual(int(packet['pts']) * base, Fraction(index, 30))
            self.assertEqual(int(packet['dts']) * base, Fraction(index, 30))
            self.assertEqual(int(packet['duration']) * base, Fraction(1, 30))
        self.assertEqual(run(FFMPEG, '-v', 'error', '-i', self.output, '-f', 'null', '-').stderr.strip(), '')
        self.assertFalse(list(self.directory.glob('.recover-gopro-*')))

    def test_recovers_with_lrv_preserving_packet_hashes_and_timestamps(self):
        self.request['lrv'] = str(self.proxy)
        result, events = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = events[-1]['result']
        self.assertTrue(summary['telemetry_included'])

        def packets(path):
            return json.loads(run(FFPROBE, '-v', 'error', '-select_streams', 'd', '-show_packets',
                '-show_data_hash', 'sha256', '-of', 'json', path).stdout)['packets']

        source, recovered = packets(self.proxy), packets(self.output)
        offset = summary['skipped_seconds']
        retained = [p for p in source if float(p['pts_time']) >= offset - 0.001
                    and float(p['pts_time']) < offset + summary['duration_seconds'] - 0.001]
        self.assertEqual([p['data_hash'] for p in recovered], [p['data_hash'] for p in retained])
        for actual, expected in zip(recovered, retained):
            for field in ('pts_time', 'dts_time'):
                self.assertAlmostEqual(float(actual[field]), float(expected[field]) - offset, delta=0.002)

    def test_refuses_overwrite_with_actionable_structured_error(self):
        self.output.write_bytes(b'existing output')
        result, events = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events[-1]['event'], 'failed')
        self.assertIn('refusing to overwrite', events[-1]['message'])
        self.assertEqual(self.output.read_bytes(), b'existing output')

    def test_rejects_unknown_protocol_or_tool_fields(self):
        for change in ({'version': 2}, {'tools': {'ffmpeg': '/bin/echo'}}, {'job_id': '../invalid'}):
            with self.subTest(change=change):
                request = {**self.request, **change}
                result, events = self.invoke(request)
                self.assertEqual(result.returncode, 2)
                self.assertEqual([e['event'] for e in events], ['failed'])
                self.assertEqual(events[-1]['code'], 'invalid_request')
        self.assertFalse(self.output.exists())

    def test_reports_missing_or_invalid_reference_without_publishing_output(self):
        invalid = self.directory / 'invalid-reference.MP4'
        invalid.write_bytes(bytes(2048))
        for reference in (self.directory / 'missing.MP4', invalid):
            with self.subTest(reference=reference.name):
                self.request['reference'] = str(reference)
                result, events = self.invoke()
                self.assertEqual(result.returncode, 1)
                self.assertEqual(events[-1]['event'], 'failed')
                self.assertEqual(events[-1]['code'], 'recovery_failed')
                self.assertIn(str(reference), events[-1]['message'])
                self.assertFalse(self.output.exists())
                self.assertFalse(list(self.directory.glob('.recover-gopro-*')))

    def test_publication_race_fails_and_post_commit_signal_completes(self):
        for scenario in ('race', 'signal'):
            with self.subTest(scenario=scenario):
                harness = self.directory / 'worker-harness.py'
                harness.write_text(f'''
import os, runpy, signal, sys
sys.path.insert(0, {str(WORKER.parent)!r})
from gopro_video_repair import recovery as engine
if {scenario!r} == 'race':
    validate = engine.validate_final
    def validate_then_create(*args, **kwargs):
        result = validate(*args, **kwargs)
        with open({str(self.output)!r}, 'wb') as stream:
            stream.write(b'keep competing output')
        return result
    engine.validate_final = validate_then_create
else:
    link = os.link
    def link_then_signal(*args, **kwargs):
        link(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGTERM)
    os.link = link_then_signal
sys.argv[0] = {str(WORKER)!r}
runpy.run_path({str(WORKER)!r}, run_name='__main__')
''')
                result = subprocess.run([sys.executable, '-B', str(harness), *self.command()[3:]],
                    input=json.dumps(self.request), capture_output=True, text=True, timeout=30)
                events = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual(result.returncode, 1 if scenario == 'race' else 0, result.stderr)
                self.assertEqual(events[-1]['event'], 'failed' if scenario == 'race' else 'completed')
                self.assertEqual(sum(e['event'] in ('completed', 'failed', 'cancelled') for e in events), 1)
                if scenario == 'race':
                    self.assertEqual(self.output.read_bytes(), b'keep competing output')
                    self.output.unlink()
                else:
                    self.assertEqual(events[-1]['result']['output'], str(self.output.resolve()))
                    self.assertTrue(self.output.is_file())
                    self.assertNotIn('No final output was published', result.stderr)
                self.assertFalse(list(self.directory.glob('.recover-gopro-*')))

    def cancel_at(self, index, ffmpeg=FFMPEG, child_marker=None):
        with tempfile.TemporaryFile(mode='w+') as log:
            process = subprocess.Popen(self.command(ffmpeg), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=log, text=True, start_new_session=True)
            events = queue.Queue()

            def read():
                for line in process.stdout:
                    events.put(json.loads(line))
                events.put(None)

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            observed = []
            try:
                process.stdin.write(json.dumps(self.request)); process.stdin.close()
                deadline = time.monotonic() + 10
                while True:
                    event = events.get(timeout=max(0.1, deadline - time.monotonic()))
                    self.assertIsNotNone(event, 'Worker exited before cancellation stage')
                    observed.append(event)
                    if event.get('event') == 'stage' and event['index'] == index:
                        break
                if child_marker:
                    while not child_marker.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(child_marker.exists(), 'FFmpeg child did not start')
                    time.sleep(0.05)
                else:
                    time.sleep(0.02)
                os.killpg(process.pid, signal.SIGINT)
                self.assertEqual(process.wait(timeout=10), 130)
                reader.join(timeout=2)
                while not events.empty():
                    event = events.get_nowait()
                    if event is not None: observed.append(event)
                self.assertEqual(observed[-1]['event'], 'cancelled')
                self.assertFalse(self.output.exists())
                self.assertFalse(list(self.directory.glob('.recover-gopro-*')))
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL); process.wait()
                process.stdout.close()

    def test_cancel_during_python_scan_cleans_temporary_files(self):
        damaged = self.directory / 'large-sparse.MP4'
        with damaged.open('wb') as output:
            output.truncate(1024 ** 3)
        self.request['damaged'] = str(damaged)
        self.cancel_at(2)

    def test_cancel_during_ffmpeg_terminates_child_and_cleans_temporary_files(self):
        marker = self.directory / 'child.pid'
        proxy = self.directory / 'ffmpeg-proxy'
        proxy.write_text('#!/bin/bash\nset -eu\n'
            'for arg in "$@"; do\n  if [[ "$arg" == null ]]; then\n'
            f'    echo $$ > {shlex.quote(str(marker))}\n'
            f'    exec {shlex.quote(str(FFMPEG))} -v error -re -stream_loop -1 -i '
            f'{shlex.quote(str(self.source / "good.MP4"))} -map 0:v -c copy -f null -\n'
            '  fi\ndone\n'
            f'exec {shlex.quote(str(FFMPEG))} "$@"\n')
        proxy.chmod(0o755)
        self.cancel_at(4, str(proxy), marker)
        pid = int(marker.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == '__main__':
    raise SystemExit(run_tests(WorkerTests))
