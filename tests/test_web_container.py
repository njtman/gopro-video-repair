"""Real Compose distribution: same-origin UI/API, media, persistence and shutdown."""
from fractions import Fraction
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest
import uuid
from urllib.parse import urlencode

from fixtures import make_fixture, make_telemetry_proxy
from reporting import run_tests
from smoke import run

ROOT = Path(__file__).resolve().parents[1]
IMAGE = os.environ.get('GOPRO_WEB_DOCKER_IMAGE', 'gopro-video-repair-web:local')


class WebContainerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gopro-web-container-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = 'gopro-test-' + uuid.uuid4().hex[:12]
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        self.env = {**os.environ, 'GOPRO_WEB_IMAGE': IMAGE, 'GOPRO_WEB_PORT': str(self.port),
                    'GOPRO_SENTRY_WEB_DSN': '', 'GOPRO_SENTRY_BACKEND_DSN': '',
                    'GOPRO_APP_ENVIRONMENT': 'development',
                    'GOPRO_MAX_STORAGE_BYTES': str(512 * 1024**2),
                    'GOPRO_MAX_UPLOAD_BYTES': str(128 * 1024**2)}
        self.addCleanup(lambda: self.compose('down', '--volumes', '--remove-orphans'))
        self.compose('up', '--no-build', '--pull', 'never', '-d')
        self.ready()

    def compose(self, *args):
        return subprocess.run(['docker', 'compose', '-p', self.project, '-f', str(ROOT/'compose.yaml'), *args],
                              env=self.env, cwd=ROOT, capture_output=True, text=True, check=True, timeout=60)

    def ready(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if self.request('GET', '/api/version')[0] == 200:
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.1)
        self.fail(self.compose('logs', '--no-color').stdout)

    def request(self, method, path, data=None, headers=None):
        fields = {'Origin': self.origin, **(headers or {})}
        if isinstance(data, dict):
            data = json.dumps(data).encode()
            fields['Content-Type'] = 'application/json'
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=20)
        try:
            connection.request(method, path, body=data, headers=fields)
            response = connection.getresponse()
            body = response.read()
            if response.getheader('Content-Type', '').startswith('application/json'):
                body = json.loads(body)
            return response.status, body
        finally:
            connection.close()

    def upload(self, role, path, name=None):
        with path.open('rb') as source:
            status, value = self.request('POST', '/api/uploads?' + urlencode({'role': role, 'name': name or path.name}),
                                         source, {'Content-Length': str(path.stat().st_size)})
        self.assertEqual(status, 201, value)
        return value['id']

    def fixture(self):
        source = self.root/'fixture'
        source.mkdir()
        make_fixture(source, Fraction(30), run)
        make_telemetry_proxy(source/'GL000001.LRV', hilights=(500, 1500, 2500, 3500))
        return source

    def container_id(self):
        return self.compose('ps', '-q', 'web').stdout.strip()

    def test_same_origin_ui_guards_health_and_private_nonroot_store(self):
        for path, expected in (('/', b'GoPro Video Repair'), ('/app.js', b'initSettings'),
                               ('/locales/fr.mjs', b'translated'), ('/sentry-sdk.js', b'Sentry'),
                               ('/acknowledgments.txt', b'PolyForm Noncommercial')):
            status, body = self.request('GET', path)
            self.assertEqual(status, 200, path)
            self.assertIn(expected, body, path)
        for headers in ({'Host': 'attacker.example'}, {'Host': '127.0.0.1:8080'},
                        {'Origin': 'http://localhost:'+str(self.port)}, {'Origin': 'null'},
                        {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual(self.request('GET', '/api/version', headers=headers)[0], 403)
        metadata = json.loads(run('docker', 'inspect', self.container_id()).stdout)[0]
        self.assertEqual(metadata['Config']['User'], '10001:10001')
        self.assertTrue(metadata['HostConfig']['ReadonlyRootfs'])
        self.assertEqual(metadata['HostConfig']['PortBindings']['8080/tcp'][0]['HostIp'], '127.0.0.1')
        self.assertEqual(metadata['Config']['Healthcheck']['Test'],
                         ['CMD', 'python3', '/app/docker/web-healthcheck.py'])
        run('docker', 'exec', self.container_id(), 'python3', '/app/docker/web-healthcheck.py')
        run('docker', 'exec', self.container_id(), 'python3', '-c',
            "import os; from pathlib import Path; assert os.getuid()==10001; assert Path('/data').stat().st_mode&0o777==0o700")
        status, reporting = self.request('GET', '/api/reporting')
        self.assertFalse(reporting['enabled'])
        self.assertFalse(reporting['usageEnabled'])

    def test_mixed_recovery_download_recreation_and_scoped_cleanup(self):
        source = self.fixture()
        reference = self.upload('reference', source/'good.MP4')
        one = self.upload('damaged', source/'GX000001.MP4')
        two = self.upload('damaged', source/'GX000001.MP4', 'GX000002.MP4')
        lrv = self.upload('lrv', source/'GL000001.LRV')
        status, batch = self.request('POST', '/api/batches', {'request_id': 'compose-recovery', 'clips': [
            {'client_id': 'one', 'reference_id': reference, 'damaged_id': one, 'lrv_id': lrv},
            {'client_id': 'two', 'reference_id': reference, 'damaged_id': two, 'lrv_id': None}]})
        self.assertEqual(status, 202, batch)
        identifier = batch['id']
        for _ in range(300):
            status, batch = self.request('GET', '/api/batches/'+identifier)
            if batch['status'] == 'completed':
                break
            time.sleep(0.1)
        self.assertEqual([clip['status'] for clip in batch['clips']], ['completed', 'completed'], batch)
        downloads = []
        for index, clip in enumerate(batch['clips']):
            self.assertEqual(clip['result']['telemetry_included'], index == 0)
            url = clip['result']['download_url']
            status, data = self.request('GET', url)
            self.assertEqual(status, 200)
            output = self.root/f'result-{index}.MP4'
            output.write_bytes(data)
            report = json.loads(run('ffprobe', '-v', 'error', '-show_streams', '-show_chapters', '-of', 'json', output).stdout)
            self.assertEqual([Fraction(chapter['start_time']) for chapter in report['chapters']],
                             [Fraction(1, 2), Fraction(3, 2)] if index == 0 else [])
            video = next(s for s in report['streams'] if s['codec_type'] == 'video')
            audio = next(s for s in report['streams'] if s['codec_type'] == 'audio')
            self.assertEqual((video['codec_name'], video['codec_tag_string'], video['avg_frame_rate']), ('hevc', 'hvc1', '30/1'))
            self.assertEqual((audio['sample_rate'], audio['channels']), ('48000', 2))
            self.assertEqual(run('ffmpeg', '-v', 'error', '-i', output, '-f', 'null', '-').stderr.strip(), '')
            if index == 0:
                def packets(path):
                    return json.loads(run('ffprobe', '-v', 'error', '-select_streams', 'd', '-show_packets',
                        '-show_data_hash', 'sha256', '-of', 'json', path).stdout)['packets']
                for original, recovered in zip(packets(source/'GL000001.LRV')[1:3], packets(output), strict=True):
                    self.assertEqual(original['data_hash'], recovered['data_hash'])
                    self.assertEqual(Fraction(recovered['pts_time']), Fraction(original['pts_time'])-1)
            downloads.append((url, hashlib.sha256(data).digest()))
        self.assertEqual(self.request('POST', '/api/reporting', {'consent': False})[0], 200)
        before = self.container_id()
        self.compose('up', '--no-build', '--pull', 'never', '--force-recreate', '-d')
        self.ready()
        self.assertNotEqual(self.container_id(), before)
        self.assertTrue(self.request('GET', '/api/reporting')[1]['consentDecided'])
        for url, digest in downloads:
            status, data = self.request('GET', url)
            self.assertEqual(status, 200)
            self.assertEqual(hashlib.sha256(data).digest(), digest)
        status, cleared = self.request('POST', '/api/recoveries/discard', {'batch_ids': [identifier]})
        self.assertEqual(status, 200, cleared)
        self.assertEqual(self.request('GET', '/api/storage')[1]['upload_count'], 0)
        self.assertEqual(self.request('GET', downloads[0][0])[0], 410)

    def test_stop_reaps_active_work_and_restart_keeps_inputs(self):
        source = self.fixture()
        large = self.root/'GX000002.MP4'
        payload = (source/'GX000001.MP4').read_bytes()
        with large.open('wb') as stream:
            for _ in range((64 * 1024**2)//len(payload)+1):
                stream.write(payload)
        reference = self.upload('reference', source/'good.MP4')
        damaged = self.upload('damaged', large)
        status, job = self.request('POST', '/api/jobs', {'reference_id': reference, 'damaged_id': damaged})
        self.assertEqual(status, 202, job)
        self.compose('stop', '--timeout', '15')
        self.compose('start')
        self.ready()
        status, job = self.request('GET', '/api/jobs/'+job['job_id'])
        self.assertIn(job['status'], ('cancelled', 'interrupted'), job)
        self.assertEqual(self.request('GET', '/api/storage')[1]['upload_count'], 2)
        run('docker', 'exec', self.container_id(), 'python3', '-c',
            "from pathlib import Path; assert not list(Path('/data/jobs').rglob('.recover-gopro-*')); assert not list(Path('/data/jobs').rglob('recovered.MP4'))")


if __name__ == '__main__':
    run_tests(WebContainerTests)
