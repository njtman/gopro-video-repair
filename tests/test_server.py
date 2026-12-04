"""API boundaries, durable jobs, bounded output, and the real recovery worker."""
from fractions import Fraction
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from fixtures import make_fixture, make_telemetry_proxy
from reporting import run_tests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/server'))
from server import APIError, Config, RecoveryHTTPServer, RecoveryService

FAKE_WORKER = r'''
import json, os
from pathlib import Path
import signal, subprocess, sys, tempfile, time
r = json.load(sys.stdin)
output = Path(r['output'])
mode = Path(r['damaged']).read_bytes()
def emit(event, **fields):
    print(json.dumps(dict(version=1,job_id=r['job_id'],event=event,**fields)),flush=True)
try:
    with tempfile.TemporaryDirectory(prefix='.recover-gopro-',dir=output.parent) as temp:
        emit('started',python='/private/developer/python',tools={})
        emit('stage',index=1,total=7,stage='reading_reference')
        if mode == b'crash':
            child = subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
            (output.parent/'child.pid').write_text(str(child.pid))
            os._exit(3)
        if mode == b'malformed':
            print('x'*70000,flush=True)
            time.sleep(60)
        if mode == b'flood':
            sys.stderr.write('caf\u00e9\U0001f4f7'*100000)
            sys.stderr.flush()
        if mode in (b'wait', b'stubborn'):
            if mode == b'stubborn':
                signal.signal(signal.SIGINT,signal.SIG_IGN)
            (Path(temp)/'intermediate').write_bytes(b'incomplete')
            (output.parent/'ready').write_text('ready')
            time.sleep(60)
        output.write_bytes(b'validated fake result')
        result=dict(output=str(output),duration_seconds=2.0,
             container_duration_seconds=2.0,skipped_seconds=1.0,frame_rate='30/1',
             width=320,height=180,telemetry_included=r['lrv'] is not None)
        if mode == b'invalid_result':
            result['duration_seconds'] = float('nan')
        emit('completed',result=result)
        if mode == b'false_success':
            sys.exit(4)
except KeyboardInterrupt:
    emit('cancelled')
    sys.exit(130)
'''


def wait_until(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError('Timed out waiting for condition')


class CommitFault:
    """Fail one COMMIT while retaining sqlite's context-manager rollback rules."""
    def __init__(self, connection):
        self.connection = connection
        self.fail = True

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def commit(self):
        if self.fail:
            self.fail = False
            raise sqlite3.OperationalError('simulated COMMIT failure')
        self.connection.commit()

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if kind is not None:
            self.connection.rollback()
            return False
        try:
            self.commit()
        except BaseException:
            self.connection.rollback()
            raise


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = tempfile.TemporaryDirectory(prefix='gopro-server-fixture-')
        cls.addClassCleanup(cls.fixture.cleanup)
        cls.source = Path(cls.fixture.name)
        def run(*args):
            return subprocess.run(list(map(str, args)), check=True, capture_output=True, text=True)
        cls.frames = make_fixture(cls.source, Fraction(30), run)
        make_telemetry_proxy(cls.source / 'GL000001.LRV')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='gopro-server-test-')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.fake = self.directory / 'fake.py'
        self.fake.write_text(FAKE_WORKER)
        self.config = Config(self.directory / 'state', shutil.which('ffmpeg'), shutil.which('ffprobe'),
                             worker=self.fake, max_upload=2*1024**2, max_storage=128*1024**2)
        self.service = RecoveryService(self.config)
        self.http = RecoveryHTTPServer(('127.0.0.1', 0), self.service)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        if self.http is not None:
            self.http.shutdown()
            self.http.server_close()
            self.http = None
            self.service.close()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.http.server_port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            return response.status, dict(response.getheaders()), json.loads(data) if data and response.getheader('Content-Type', '').startswith('application/json') else data
        finally:
            connection.close()

    def upload(self, role, data=b'normal', name=None):
        name = name or ('proxy.LRV' if role == 'lrv' else role + '.MP4')
        code, headers, value = self.request('POST', '/api/uploads?' + urlencode({'role': role, 'name': name}), data)
        self.assertEqual(code, 201, value)
        return value['id']

    def submit(self, mode=b'normal', **fields):
        value = {'reference_id': self.upload('reference'), 'damaged_id': self.upload('damaged', mode), **fields}
        code, _, result = self.request('POST', '/api/jobs', json.dumps(value))
        self.assertEqual(code, 202, result)
        return result['job_id'], value

    def settled(self, identifier):
        return wait_until(lambda: (s if (s := self.service.snapshot(identifier))['status'] in
                                  ('completed', 'failed', 'cancelled', 'interrupted') else None))

    def test_usage_counts_only_committed_repairs_and_never_replayed_status(self):
        self.service.usage_enabled = True
        with patch('server.sentry_reporting.capture_usage') as captured:
            identifier, fields = self.submit(request_id='usage-once')
            self.assertEqual(self.settled(identifier)['status'], 'completed')
            for _ in range(3):
                self.request('GET', f'/api/jobs/{identifier}')
                self.request('GET', f'/api/jobs/{identifier}/events?after=0')
                self.request('GET', f'/api/jobs/{identifier}/result')
            self.service._finish(identifier, 'completed', result=self.service.snapshot(identifier)['result'])
            self.assertEqual(self.request('POST', '/api/jobs', json.dumps(fields))[0], 202)
            repaired = [call for call in captured.call_args_list if call.args[0] == 'gopro.videos.repaired']
            self.assertEqual(len(repaired), 1)
            self.assertEqual(repaired[0].args[1], {'mode':'single','telemetry':False})
            # A distinct recovery attempt of the same uploaded source is another repair.
            fields['request_id'] = 'usage-another-attempt'
            code, _, response = self.request('POST', '/api/jobs', json.dumps(fields))
            self.assertEqual(code, 202)
            self.assertEqual(self.settled(response['job_id'])['status'], 'completed')
            self.assertEqual(sum(call.args[0] == 'gopro.videos.repaired' for call in captured.call_args_list), 2)

    def test_usage_batch_counts_each_successful_clip_once(self):
        self.service.usage_enabled = True
        reference=self.upload('reference')
        clips=[{'client_id':str(index),'reference_id':reference,
                'damaged_id':self.upload('damaged', name=f'clip{index}.MP4'), 'lrv_id':None} for index in range(3)]
        with patch('server.sentry_reporting.capture_usage') as captured:
            code,_,batch=self.request('POST','/api/batches',json.dumps({'request_id':'usage-batch','clips':clips}))
            self.assertEqual(code,202)
            wait_until(lambda: self.service.batch_snapshot(batch['id'])['status']=='completed')
            repairs=[call for call in captured.call_args_list if call.args[0]=='gopro.videos.repaired']
            self.assertEqual(len(repairs),3)
            self.assertTrue(all(call.args[1]['mode']=='batch' for call in repairs))
            for _ in range(3): self.service.batch_snapshot(batch['id'])
            self.assertEqual(sum(call.args[0]=='gopro.videos.repaired' for call in captured.call_args_list),3)

    def test_usage_default_off_and_failed_jobs_do_not_count_repairs(self):
        with patch('server.sentry_reporting.capture_usage') as captured:
            identifier, _ = self.submit(request_id='usage-off')
            self.assertEqual(self.settled(identifier)['status'], 'completed')
            captured.assert_not_called()
            self.service.usage_enabled = True
            identifier, _ = self.submit(mode=b'crash', request_id='usage-failed')
            self.assertEqual(self.settled(identifier)['status'], 'failed')
            self.assertFalse(any(call.args[0] == 'gopro.videos.repaired' for call in captured.call_args_list))

    def test_usage_withdrawal_clears_running_job_eligibility(self):
        self.service.usage_enabled = True
        with patch('server.sentry_reporting.capture_usage') as captured:
            identifier, _ = self.submit(mode=b'stubborn', request_id='usage-withdraw')
            wait_until(lambda: self.service.snapshot(identifier)['stage'])
            self.service.set_reporting_preferences(usage=False)
            with patch.object(self.service, 'backend_reporting_configured', return_value=True):
                self.service.set_reporting_preferences(usage=True)
            self.assertIsNone(self.service._row('jobs', identifier)['usage_started'])
            self.service.cancel(identifier)
            self.assertEqual(self.settled(identifier)['status'], 'cancelled')
            self.assertEqual(len(captured.call_args_list), 1, 'only the pre-withdrawal started metric exists')

    def test_usage_does_not_count_results_when_final_commit_rolls_back(self):
        self.service.usage_enabled = True
        with self.service.db:
            self.service.db.execute("""CREATE TRIGGER fail_usage_settled BEFORE INSERT ON events
                WHEN NEW.payload LIKE '%"event": "settled"%'
                BEGIN SELECT RAISE(ABORT, 'synthetic failed commit'); END""")
        with patch('server.sentry_reporting.capture_usage') as captured:
            identifier, _ = self.submit(request_id='usage-commit-failed')
            self.assertEqual(self.settled(identifier)['status'], 'failed')
            self.assertFalse(any(call.args[0] == 'gopro.videos.repaired' for call in captured.call_args_list))

    def test_legacy_crash_decision_prompts_once_for_both_reporting_choices(self):
        for prior in (False, True):
            for answer in (False, True):
                with self.subTest(prior=prior,answer=answer), tempfile.TemporaryDirectory() as temporary, \
                        patch.object(RecoveryService,'backend_reporting_configured',return_value=True), \
                        patch('server.sentry_reporting.configure'):
                    config=Config(Path(temporary)/'state',self.config.ffmpeg,self.config.ffprobe)
                    service=RecoveryService(config)
                    with service.db:
                        service.db.execute("INSERT INTO settings VALUES('sentry_opt_in',?)",('1' if prior else '0',))
                        service.db.execute("INSERT INTO settings VALUES('consent_decided','1')")
                        service.db.execute("INSERT INTO settings VALUES('consent_version','1')")
                    service.close()
                    service=RecoveryService(config)
                    status=service.reporting_status()
                    self.assertFalse(status['consentDecided'])
                    self.assertFalse(status['usageEnabled']);self.assertEqual(status['enabled'],prior)
                    status=service.set_reporting_preferences(consent=answer)
                    self.assertEqual(status['enabled'],answer);self.assertEqual(status['usageEnabled'],answer)
                    self.assertTrue(status['consentDecided'])
                    service.close()
                    service=RecoveryService(config)
                    try:
                        self.assertTrue(service.reporting_status()['consentDecided'])
                        self.assertEqual(service.reporting_status()['enabled'],answer)
                    finally:service.close()

    def test_usage_consent_is_independent_persistent_and_validated(self):
        self.assertFalse(self.request('GET','/api/reporting')[2]['consentDecided'])
        with patch.object(self.service, 'backend_reporting_configured', return_value=True):
            code, _, state = self.request('POST','/api/reporting',json.dumps({'usage_enabled':True}))
            self.assertEqual(code,200); self.assertTrue(state['usageEnabled']); self.assertFalse(state['enabled'])
            self.assertTrue(state['consentDecided'])
            code, _, state = self.request('POST','/api/reporting',json.dumps({'enabled':True}))
            self.assertEqual(code,200); self.assertTrue(state['usageEnabled']); self.assertTrue(state['enabled'])
            self.request('POST','/api/reporting',json.dumps({'enabled':False}))
            self.assertTrue(self.request('GET','/api/reporting')[2]['usageEnabled'])
        for value in (None, 1, 'yes', {}):
            self.assertEqual(self.request('POST','/api/reporting',json.dumps({'usage_enabled':value}))[0],400)
        self.stop()
        with patch.object(RecoveryService, 'backend_reporting_configured', return_value=True):
            service = RecoveryService(self.config)
            try:
                self.assertTrue(service.reporting_status()['usageEnabled'])
                self.assertFalse(service.reporting_status()['enabled'])
            finally: service.close()

    def test_ui_metrics_reject_private_fields_and_do_not_emit_without_consent(self):
        with patch('server.sentry_reporting.capture_usage') as captured:
            self.assertEqual(self.request('POST','/api/usage',json.dumps({'action':'app_opened'}))[0],200)
            captured.assert_not_called()
            self.service.usage_enabled=True
            for event in ({'action':'app_opened','filename':'private.MP4'}, {'action':'private message'}, {}, {'name':'gopro.videos.repaired'}):
                self.assertEqual(self.request('POST','/api/usage',json.dumps(event))[0],400)
            self.request('POST','/api/usage',json.dumps({'action':'app_opened'}))
            captured.assert_called_once_with('gopro.usage', {'action':'app_opened'})
            for _ in range(125): self.request('POST','/api/usage',json.dumps({'action':'app_opened'}))
            self.assertLessEqual(captured.call_count,120)

    def test_worker_crash_reports_follow_live_consent_without_replaying_old_jobs(self):
        ready, release, leaked = (self.directory/name for name in ('ready', 'release', 'worker-report'))
        self.fake.write_text(f'''
import os, runpy, sys, time, types
from pathlib import Path
sys.path.insert(0, {str(ROOT/'src')!r})
state = {{'enabled': False}}
def configure(dsn, enabled, component):
    state['enabled'] = enabled
def capture(error):
    if state['enabled']:
        Path({str(leaked)!r}).write_text('unexpected worker capture')
sys.modules['gopro_video_repair.reporting'] = types.SimpleNamespace(configure=configure, capture_exception=capture)
from gopro_video_repair import recovery as recover_gopro
def fail_after_release(*args, **kwargs):
    Path({str(ready)!r}).write_text('ready')
    while not Path({str(release)!r}).exists():
        time.sleep(0.01)
    raise RuntimeError('private filename and failure details')
recover_gopro.recover = fail_after_release
runpy.run_path({str(ROOT/'tools/worker.py')!r}, run_name='__main__')
''')
        with patch.dict(os.environ, {'GOPRO_SENTRY_BACKEND_DSN':'https://key@example.invalid/1'}), \
                patch.object(self.service, 'backend_reporting_configured', return_value=True), \
                patch('server.sentry_reporting.configure'), \
                patch('server.sentry_reporting.capture_worker_failure', create=True) as captured:
            for index, (initial, changes, expected) in enumerate((
                    (True, (False,), 0), (True, (), 1),
                    (True, (False, True), 1), (False, (True,), 1), (True, (), 2),
                    (True, ('usage',), 3))):
                self.service.set_reporting_enabled(initial)
                ready.unlink(missing_ok=True)
                release.unlink(missing_ok=True)
                identifier, _ = self.submit(request_id=f'live-crash-consent-{index}')
                wait_until(ready.exists)
                for enabled in changes:
                    if enabled == 'usage':
                        self.service.set_reporting_preferences(usage=True)
                    else:
                        self.service.set_reporting_enabled(enabled)
                release.write_text('fail now')
                self.assertEqual(self.settled(identifier)['status'], 'failed')
                self.assertFalse(leaked.exists(), 'Worker reported with its stale startup consent')
                self.assertEqual(captured.call_count, expected)
                self.assertFalse(self.service.active)

    def test_shared_worker_protocol_cases_reject_invalid_outputs(self):
        cases = json.loads((ROOT/'tests/worker-protocol-cases.json').read_text())
        for case in cases:
            with self.subTest(case=case['name']):
                self.fake.write_text('''import json,sys\nfrom pathlib import Path
r=json.load(sys.stdin); output=Path(r['output']); output.write_bytes(b'validated fake result')
base=dict(output=str(output),duration_seconds=2,container_duration_seconds=2,
    skipped_seconds=1,frame_rate='30/1',width=320,height=180,telemetry_included=False)
''' + f'events=json.loads({json.dumps(case["events"])!r})\n' + '''
for event in events:
    if event['event']=='completed': event['result']={**base,**event.get('result',{})}
    print(json.dumps(dict(version=1,job_id=r['job_id'],**event)),flush=True)
print('diagnostic after terminal',file=sys.stderr,flush=True)
''')
                identifier, _ = self.submit(request_id='protocol-'+case['name'])
                result = self.settled(identifier)
                self.assertEqual(result['status'], 'completed' if case['valid'] else 'failed', result)
                output = self.config.directory/'jobs'/identifier/'recovered.MP4'
                self.assertEqual(output.exists(), case['valid'])
                if not case['valid']:
                    self.assertEqual(result['error']['code'], 'worker_protocol')

    def test_reporting_identity_matches_the_spawned_worker(self):
        identity_file = self.directory / 'worker-identity.json'
        self.fake.write_text(
            "import os,json,pathlib\n"
            + f"pathlib.Path({str(identity_file)!r}).write_text(json.dumps({{k:os.environ.get(k) for k in ('GOPRO_APP_ENVIRONMENT','GOPRO_APP_RELEASE')}}))\n"
            + FAKE_WORKER)
        with patch.dict(os.environ, {'GOPRO_APP_ENVIRONMENT': 'beta',
                                     'GOPRO_APP_RELEASE': 'gopro-video-repair@0.1.0-beta.1'}):
            code, _, status = self.request('GET', '/api/reporting')
            self.assertEqual(code, 200)
            self.assertEqual(status['metadata'], {'environment': 'beta',
                'release': 'gopro-video-repair@0.1.0-beta.1'})
            identifier, _ = self.submit(request_id='identity-propagation')
            self.assertEqual(self.settled(identifier)['status'], 'completed')
        child = json.loads(identity_file.read_text())
        self.assertEqual(child['GOPRO_APP_ENVIRONMENT'], status['metadata']['environment'])
        self.assertEqual(child['GOPRO_APP_RELEASE'], status['metadata']['release'])

    def test_http_recovery_events_result_and_durable_snapshot(self):
        identifier, fields = self.submit(request_id='repeatable-request')
        status = self.settled(identifier)
        self.assertEqual(status['status'], 'completed', status)
        self.assertNotIn('output', status['result'])
        self.assertEqual(status['result']['output_name'], 'damaged-fixed.MP4')
        self.assertEqual(self.request('GET', f'/api/jobs/{identifier}/result')[2], b'validated fake result')
        code, _, retry = self.request('POST', '/api/jobs', json.dumps(fields))
        self.assertEqual(code, 202)
        self.assertEqual(retry['job_id'], identifier)
        code, _, _ = self.request('POST', '/api/jobs', json.dumps({**fields,'damaged_id':self.upload('damaged')}))
        self.assertEqual(code, 409)
        events = self.request('GET', f'/api/jobs/{identifier}/events')[2]['events']
        self.assertEqual([e['event'] for e in events], ['started', 'stage', 'completed', 'settled'])
        self.assertEqual([e['sequence'] for e in events], [1, 2, 3, 4])
        self.assertNotIn('/private/developer', json.dumps(events))
        self.stop()
        service = RecoveryService(self.config)
        try:
            self.assertEqual(service.snapshot(identifier)['status'], 'completed')
            self.assertEqual(service.events(identifier)['events'], events)
        finally:
            service.close()

    def test_rejects_paths_roles_and_unknown_identifiers(self):
        for name in ('../movie.MP4', '/tmp/movie.MP4', 'bad\nname.MP4', 'movie.LRV'):
            code, _, _ = self.request('POST', '/api/uploads?' + urlencode({'role': 'damaged', 'name': name}), b'data')
            self.assertEqual(code, 400, name)
        for value in ({'reference': '/tmp/video.MP4'}, {'reference_id': '../file', 'damaged_id': '0'*32},
                      {'reference_id': '0'*32, 'damaged_id': '0'*32},
                      {'reference_id': self.upload('damaged'), 'damaged_id': self.upload('reference')}):
            code, _, _ = self.request('POST', '/api/jobs', json.dumps(value))
            self.assertIn(code, (400, 404), value)
        self.assertEqual(self.request('GET', '/api/jobs/'+'0'*32)[0], 404)
        self.assertEqual(self.request('GET', '/api/jobs/../../state.sqlite3/result')[0], 404)

    def test_host_origin_and_request_limits(self):
        for headers in ({'Host': 'attacker.example'}, {'Origin': 'https://attacker.example'},
                        {'Origin': 'null'}, {'Sec-Fetch-Site': 'cross-site'}):
            self.assertEqual(self.request('GET', '/api/version', headers=headers)[0], 403)
        self.assertEqual(self.request('GET', '/api/version', headers={'Origin':f'http://127.0.0.1:{self.http.server_port}'})[0], 200)
        self.assertEqual(self.request('POST', '/api/jobs', b'x'*8193)[0], 413)
        self.assertEqual(self.request('POST', '/api/jobs', b'{broken')[0], 400)
        self.assertEqual(self.request('POST', '/api/jobs', b'[]')[0], 400)
        self.assertEqual(self.request('GET', '/api/version', headers={'X-Large':'x'*17000})[0], 431)
        self.assertEqual(self.request('GET', 'http://evil.example/api/version')[0], 400)
        with self.assertRaises(ValueError):
            RecoveryHTTPServer(('0.0.0.0', 0), self.service)

    def test_container_bind_requires_an_explicit_loopback_browser_origin(self):
        for origin in ('http://example.com:8080', 'http://0.0.0.0:8080',
                       'https://localhost:8080', 'http://user@localhost:8080',
                       'http://localhost:8080/path', 'http://localhost:8080?',
                       'http://localhost:8080#', 'http://localhost:0', 'http://localhost:65536'):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                RecoveryHTTPServer(('0.0.0.0', 0), self.service, public_origin=origin)
        mapped = RecoveryHTTPServer(('127.0.0.1', 0), self.service,
                                    public_origin='http://127.0.0.1:49876')
        thread = threading.Thread(target=mapped.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()
        try:
            def get(headers):
                connection = http.client.HTTPConnection('127.0.0.1', mapped.server_port, timeout=3)
                try:
                    connection.request('GET', '/api/version', headers=headers)
                    response = connection.getresponse()
                    response.read()
                    return response.status
                finally:
                    connection.close()
            self.assertEqual(get({'Host': '127.0.0.1:49876', 'Origin': 'http://127.0.0.1:49876'}), 200)
            self.assertEqual(get({'Host': 'localhost:49876', 'Origin': 'http://localhost:49876'}), 200)
            self.assertEqual(get({'Host': '127.0.0.1:49876', 'Origin': 'http://localhost:49876'}), 403)
            self.assertEqual(get({'Host': f'127.0.0.1:{mapped.server_port}'}), 403)
        finally:
            mapped.shutdown()
            mapped.server_close()
            thread.join()

    def test_same_origin_ui_serves_real_assets_with_strict_static_headers(self):
        assets = {
            '/': ('index.html', 'text/html'),
            '/index.html': ('index.html', 'text/html'),
            '/app.js': ('app.js', 'text/javascript'),
            '/app.css': ('app.css', 'text/css'),
            '/adapter.mjs': ('adapter.mjs', 'text/javascript'),
            '/local-adapter.js': ('local-adapter.js', 'text/javascript'),
            '/web-adapter.mjs': ('web-adapter.mjs', 'text/javascript'),
            '/diagnostics.mjs': ('diagnostics.mjs', 'text/javascript'),
            '/drop-targets.mjs': ('drop-targets.mjs', 'text/javascript'),
            '/workspace.mjs': ('workspace.mjs', 'text/javascript'),
            '/workspace-model.mjs': ('workspace-model.mjs', 'text/javascript'),
            '/legacy-workspace.mjs': ('legacy-workspace.mjs', 'text/javascript'),
            '/recovery-progress.mjs': ('recovery-progress.mjs', 'text/javascript'),
            '/recovery-messages.mjs': ('recovery-messages.mjs', 'text/javascript'),
            '/upload-progress.mjs': ('upload-progress.mjs', 'text/javascript'),
            '/usage-ui.mjs': ('usage-ui.mjs', 'text/javascript'),
            '/i18n.mjs': ('i18n.mjs', 'text/javascript'),
            '/locales/en.mjs': ('locales/en.mjs', 'text/javascript'),
            '/locales/fr.mjs': ('locales/fr.mjs', 'text/javascript'),
            '/locales/es.mjs': ('locales/es.mjs', 'text/javascript'),
            '/locales/de.mjs': ('locales/de.mjs', 'text/javascript'),
            '/sentry-frontend.mjs': ('sentry-frontend.mjs', 'text/javascript'),
            '/sentry-sdk.js': ('sentry-sdk.js', 'text/javascript'),
        }
        for route, (filename, mime) in assets.items():
            with self.subTest(route=route):
                source = ROOT/'apps/ui'/filename
                code, headers, data = self.request('GET', route)
                if not source.exists():
                    # Adapter files can be added by the parallel browser UI
                    # work without broadening the server's fixed allowlist.
                    self.assertEqual(code, 404)
                    continue
                self.assertEqual(code, 200)
                self.assertEqual(data, source.read_bytes())
                self.assertEqual(headers['Content-Type'], mime + '; charset=utf-8')
                self.assertEqual(int(headers['Content-Length']), len(data))
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
                csp = headers['Content-Security-Policy']
                for directive in ("default-src 'none'", "script-src 'self'", "style-src 'self'",
                                  "connect-src 'self'", "base-uri 'none'", "frame-ancestors 'none'"):
                    self.assertIn(directive, csp)
                self.assertNotIn('unsafe-inline', csp)
                self.assertNotIn('unsafe-eval', csp)

    def test_static_ui_rejects_traversal_unlisted_files_symlinks_and_foreign_origins(self):
        for route in ('/../state.sqlite3', '/%2e%2e/state.sqlite3', '/%252e%252e/state.sqlite3',
                      '/%2f../state.sqlite3', '/app.js/../../state.sqlite3', '/%61pp.js',
                      '/apps/ui/', '/apps/server/server.py', '/state.sqlite3', '/service.lock',
                      '/uploads/'+'0'*32+'.MP4', '/missing.js'):
            with self.subTest(route=route):
                self.assertEqual(self.request('GET', route)[0], 404)
        self.assertEqual(self.request('GET', '/app.css?path=../../state.sqlite3')[0], 400)
        self.assertEqual(self.request('POST', '/', b'ignored')[0], 405)
        for headers in ({'Host': 'attacker.example'}, {'Origin': 'https://attacker.example'},
                        {'Origin': 'null'}, {'Sec-Fetch-Site': 'cross-site'}):
            for method in ('GET', 'HEAD'):
                self.assertEqual(self.request(method, '/app.js', headers=headers)[0], 403)
        directory = self.directory/'ui-symlink-test'
        directory.mkdir()
        (directory/'app.js').symlink_to(self.fake)
        with patch('server.UI_ROOT', directory):
            self.assertEqual(self.request('GET', '/app.js')[0], 404)

    def test_head_static_and_readonly_api_match_get_headers_without_a_body(self):
        for route in ('/', '/index.html', '/app.js', '/app.css', '/acknowledgments.txt', '/api/version'):
            with self.subTest(route=route):
                code, get_headers, _ = self.request('GET', route)
                head_code, head_headers, data = self.request('HEAD', route)
                self.assertEqual((code, head_code, data), (200, 200, b''))
                for name in ('Content-Length', 'Content-Type', 'Cache-Control', 'X-Content-Type-Options'):
                    self.assertEqual(head_headers[name], get_headers[name])
                if route != '/api/version':
                    self.assertEqual(head_headers['Content-Security-Policy'], get_headers['Content-Security-Policy'])
        identifier, _ = self.submit()
        self.assertEqual(self.settled(identifier)['status'], 'completed')
        for action in ('', '/events', '/result'):
            route = f'/api/jobs/{identifier}{action}'
            code, get_headers, _ = self.request('GET', route)
            head_code, head_headers, data = self.request('HEAD', route)
            self.assertEqual((code, head_code, data), (200, 200, b''))
            self.assertEqual(head_headers['Content-Length'], get_headers['Content-Length'])
            self.assertEqual(head_headers['Content-Type'], get_headers['Content-Type'])
        self.assertEqual(self.request('HEAD', '/missing.js')[0::2], (404, b''))
        for route in ('/api/uploads', '/api/jobs', f'/api/jobs/{identifier}/cancel'):
            code, headers, data = self.request('HEAD', route)
            self.assertEqual((code, data), (405, b''))
            self.assertEqual(headers['Allow'], 'POST')

    def test_web_acknowledgments_read_the_current_application_license(self):
        code, headers, data = self.request('GET', '/acknowledgments.txt')
        self.assertEqual(code, 200)
        self.assertEqual(headers['Content-Type'], 'text/plain; charset=utf-8')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertIn((ROOT / 'LICENSE').read_bytes(), data)
        self.assertIn(b'Runtime dependencies', data)
        # A future license change must flow through without changing the web view.
        directory = self.directory / 'application-source'
        directory.mkdir()
        license = directory / 'LICENSE'
        license.write_text('First fixture license: <script>plain text only</script>')
        with patch('server.ROOT', directory):
            self.assertIn(license.read_bytes(), self.request('GET', '/acknowledgments.txt')[2])
            license.write_text('Second fixture license')
            self.assertIn(license.read_bytes(), self.request('GET', '/acknowledgments.txt')[2])
            license.unlink()
            license.symlink_to(self.fake)
            self.assertEqual(self.request('GET', '/acknowledgments.txt')[0], 404)

    def test_web_acknowledgments_reject_paths_writes_and_foreign_origins(self):
        self.assertEqual(self.request('POST', '/acknowledgments.txt', b'ignored')[0], 405)
        self.assertEqual(self.request('GET', '/acknowledgments.txt?path=../../state.sqlite3')[0], 400)
        for route in ('/LICENSE', '/WEB_NOTICES.txt', '/%61cknowledgments.txt',
                      '/acknowledgments.txt/../../state.sqlite3', '/apps/server/WEB_NOTICES.txt'):
            self.assertEqual(self.request('GET', route)[0], 404, route)
        for headers in ({'Host': 'attacker.example'}, {'Origin': 'https://attacker.example'},
                        {'Origin': 'null'}, {'Sec-Fetch-Site': 'cross-site'}):
            for method in ('GET', 'HEAD'):
                self.assertEqual(self.request(method, '/acknowledgments.txt', headers=headers)[0], 403)

    def test_upload_limits_incomplete_body_and_storage_admission(self):
        self.config.max_upload = 5
        code, _, _ = self.request('POST', '/api/uploads?role=damaged&name=x.MP4', b'too long')
        self.assertEqual(code, 413)
        with self.assertRaises(APIError):
            self.service.upload('damaged', 'x.MP4', 5, io.BytesIO(b'ab'))
        self.assertEqual(list((self.config.directory/'uploads').iterdir()), [])
        self.config.max_upload = 2*1024**2
        reference, damaged = self.upload('reference'), self.upload('damaged')
        self.config.max_storage = 1024**2
        self.assertEqual(self.request('POST', '/api/jobs', json.dumps({'reference_id':reference,'damaged_id':damaged}))[0], 507)
        self.config.max_uploads = 2
        self.assertEqual(self.request('POST', '/api/uploads?role=damaged&name=x.MP4', b'ab')[0], 507)

    def test_storage_status_reports_counts_without_names_ids_or_link_targets(self):
        unused = self.upload('damaged', b'unused bytes', 'private-name.MP4')
        identifier, _ = self.submit()
        self.settled(identifier)
        external = self.directory/'external-original.MP4'
        external.write_bytes(b'outside'*1000)
        link = self.config.directory/'uploads'/'unregistered-link.MP4'
        link.symlink_to(external)
        used = self.service._storage_used()
        code, _, status = self.request('GET','/api/storage')
        self.assertEqual(code,200)
        self.assertEqual(status['upload_count'],3)
        self.assertEqual(status['unused_upload_count'],1)
        self.assertEqual(status['unused_upload_bytes'],len(b'unused bytes'))
        self.assertEqual(status['retained_upload_bytes'],
                         self.service.db.execute('SELECT sum(size) FROM uploads').fetchone()[0] - len(b'unused bytes'))
        self.assertEqual(status['max_storage_bytes'],self.config.max_storage)
        self.assertEqual(status['used_bytes'],used)
        self.assertFalse(status['busy'])
        self.assertNotIn(unused,json.dumps(status))
        self.assertNotIn('private-name',json.dumps(status))
        self.assertEqual(self.request('HEAD','/api/storage')[0::2],(200,b''))

    def test_discard_only_unreferenced_copies_preserves_results_inputs_and_originals(self):
        unused = self.upload('damaged',b'unused')
        identifier, inputs = self.submit()
        self.settled(identifier)
        original = self.directory/'original.MP4'
        original.write_bytes(b'original')
        before = {key:self.service._upload_path(self.service._row('uploads',value)).read_bytes()
                  for key,value in inputs.items() if key.endswith('_id')}
        ids = [unused, inputs['reference_id'], inputs['damaged_id'], '0'*32, unused]
        code, _, discarded = self.request('POST','/api/uploads/discard',json.dumps({'ids':ids}))
        self.assertEqual(code,200,discarded)
        self.assertEqual(discarded['discarded_ids'],[unused])
        self.assertEqual(set(discarded['retained_ids']),set(inputs.values()))
        self.assertEqual(discarded['missing_ids'],['0'*32])
        self.assertEqual((discarded['discarded_count'],discarded['discarded_bytes']),(1,6))
        self.assertFalse((self.config.directory/'uploads'/(unused+'.MP4')).exists())
        for key,value in inputs.items():
            self.assertEqual(self.service._upload_path(self.service._row('uploads',value)).read_bytes(),before[key])
        self.assertEqual(self.request('GET',f'/api/jobs/{identifier}/result')[0],200)
        self.assertEqual(original.read_bytes(),b'original')
        repeated = self.service.discard_uploads({'ids':[unused]})
        self.assertEqual(repeated['missing_ids'],[unused])
        self.assertEqual(repeated['discarded_count'],0)

    def test_bulk_clear_reclaims_legacy_unused_uploads_but_keeps_referenced_history(self):
        identifiers = [self.upload('damaged',bytes([index])*7) for index in range(3)]
        identifier, fields = self.submit(mode=b'invalid_result')
        self.assertEqual(self.settled(identifier)['status'],'failed')
        unknown = self.config.directory/'uploads'/('f'*32+'.MP4')
        unknown.write_bytes(b'unregistered copy')
        partial = self.config.directory/'uploads'/'leftover.partial'
        partial.write_bytes(b'unregistered partial')
        response = self.service.discard_uploads(unused=True)
        self.assertEqual((response['discarded_count'],response['discarded_bytes']),(3,21))
        self.assertEqual(response['retained_count'],2)
        self.assertNotIn('discarded_ids',response)
        self.assertTrue(unknown.is_file())
        self.assertTrue(partial.is_file())
        self.assertEqual(self.service.discard_uploads(unused=True)['discarded_count'],0)
        for value in fields.values():
            self.assertTrue((self.config.directory/'uploads'/(value+'.MP4')).is_file())
        self.assertTrue(all(not (self.config.directory/'uploads'/(value+'.MP4')).exists() for value in identifiers))

    def test_discard_refuses_active_work_pending_uploads_and_queued_job_references(self):
        unused = self.upload('damaged')
        identifier, _ = self.submit(mode=b'wait')
        with self.assertRaises(APIError) as active:
            self.service.discard_uploads({'ids':[unused]})
        self.assertEqual(active.exception.status,409)
        self.assertTrue(self.service.storage_snapshot()['busy'])
        self.service.cancel(identifier)
        self.settled(identifier)
        self.service.pending_uploads = 1
        try:
            with self.assertRaises(APIError) as upload:
                self.service.discard_uploads(unused=True)
            self.assertEqual(upload.exception.status,409)
        finally:
            self.service.pending_uploads = 0
        # Every retained job status protects its inputs, not only running jobs.
        with self.service.db:
            self.service.db.execute('UPDATE jobs SET damaged_id=?,status=? WHERE id=?',(unused,'queued',identifier))
        self.assertEqual(self.service.discard_uploads({'ids':[unused]})['retained_ids'],[unused])

    def test_discard_validates_entire_set_and_never_follows_symlinks(self):
        good = self.upload('damaged',b'good')
        linked = self.upload('damaged',b'linked')
        external = self.directory/'outside.MP4'
        external.write_bytes(b'preserve external original')
        linked_path = self.config.directory/'uploads'/(linked+'.MP4')
        linked_path.unlink()
        linked_path.symlink_to(external)
        for ids in ([good,'../outside'],[good,linked]):
            with self.assertRaises(APIError):
                self.service.discard_uploads({'ids':ids})
            self.assertTrue((self.config.directory/'uploads'/(good+'.MP4')).is_file())
            self.assertIsNotNone(self.service._row('uploads',good))
        self.assertTrue(linked_path.is_symlink())
        self.assertEqual(external.read_bytes(),b'preserve external original')

    def test_discard_commit_failure_preserves_copies_and_unlink_failure_is_retryable(self):
        identifier = self.upload('damaged',b'kept until intent commits')
        path = self.config.directory/'uploads'/(identifier+'.MP4')
        self.service.db = CommitFault(self.service.db)
        with self.assertRaises(sqlite3.Error):
            self.service.discard_uploads({'ids':[identifier]})
        self.assertTrue(path.is_file())
        self.assertIsNotNone(self.service._row('uploads',identifier))
        with patch('server.os.unlink',side_effect=PermissionError('simulated refusal')):
            with self.assertRaises(PermissionError):
                self.service.discard_uploads({'ids':[identifier]})
        self.assertTrue(path.is_file())
        self.assertIsNone(self.service.db.execute('SELECT id FROM uploads WHERE id=?',(identifier,)).fetchone())
        self.assertEqual(self.service.storage_snapshot()['unused_upload_count'],1)
        result = self.service.discard_uploads({'ids':[identifier]})
        self.assertEqual(result['discarded_ids'],[identifier])
        self.assertFalse(path.exists())
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM upload_discards').fetchone()[0],0)

    def test_discard_final_commit_failure_and_missing_copy_recover_safely(self):
        identifier = self.upload('damaged')
        with self.service.db:
            self.service.db.execute('''CREATE TRIGGER fail_discard_final BEFORE DELETE ON upload_discards
                BEGIN SELECT RAISE(ABORT, 'simulated final deletion failure'); END''')
        with self.assertRaises(sqlite3.Error):
            self.service.discard_uploads({'ids':[identifier]})
        self.assertFalse((self.config.directory/'uploads'/(identifier+'.MP4')).exists())
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM upload_discards').fetchone()[0],1)
        with self.service.db:
            self.service.db.execute('DROP TRIGGER fail_discard_final')
        retry = self.service.discard_uploads(unused=True)
        self.assertEqual((retry['discarded_count'],retry['discarded_bytes']),(1,0))
        missing = self.upload('lrv')
        (self.config.directory/'uploads'/(missing+'.LRV')).unlink()
        self.assertEqual(self.service.discard_uploads({'ids':[missing]})['discarded_ids'],[missing])

    def test_upload_admission_reserves_only_uploaded_bytes_and_explains_limits(self):
        data = b'x'*100000
        self.config.max_storage = self.service._storage_used() + 200000
        identifier = self.upload('damaged',data)
        self.assertIsNotNone(self.service._row('uploads',identifier))
        self.assertEqual(self.service.reserved,0)
        self.config.max_storage = self.service._storage_used()
        with self.assertRaises(APIError) as quota:
            self.service.upload('damaged','quota.MP4',1,io.BytesIO(b'x'))
        self.assertIn('configured storage quota',quota.exception.message)
        self.assertIn('1 unused uploaded copies',quota.exception.message)
        self.config.max_storage = 128*1024**2
        disk = shutil.disk_usage(self.config.directory)
        with patch('server.shutil.disk_usage',return_value=disk._replace(free=0)):
            with self.assertRaises(APIError) as full_disk:
                self.service.upload('damaged','disk.MP4',1,io.BytesIO(b'x'))
        self.assertIn('disk does not have enough free space',full_disk.exception.message)

    def test_storage_routes_guard_methods_body_and_id_limits(self):
        self.assertEqual(self.request('POST','/api/storage',b'')[0],405)
        self.assertEqual(self.request('GET','/api/storage?extra=1')[0],400)
        for path in ('/api/uploads/discard','/api/uploads/discard-unused'):
            self.assertEqual(self.request('GET',path)[0],405)
            self.assertEqual(self.request('HEAD',path)[0],405)
        self.assertEqual(self.request('POST','/api/uploads/discard-unused',b'{}')[0],413)
        self.assertEqual(self.request('POST','/api/uploads/discard-unused',b'')[0],200)
        for value in ({'ids':['a'*32]*129},{'ids':['../bad']},{'ids':[],'path':'/tmp/footage'},None):
            self.assertEqual(self.request('POST','/api/uploads/discard',json.dumps(value))[0],400)
        self.assertEqual(self.request('POST','/api/uploads/discard',json.dumps({'ids':[]}))[0],200)

    def test_four_large_uploads_reserve_actual_bytes_at_exact_quota_boundary(self):
        size = 4_294_967_295
        self.config.max_upload = size
        self.config.max_storage = size * 4
        disk = shutil.disk_usage(self.config.directory)
        class InspectThenEnd:
            def __init__(stream, expected):
                stream.expected = expected
            def read(stream, length):
                self.assertEqual(self.service.reserved, stream.expected)
                self.assertEqual(self.service.pending_uploads,1)
                return b''  # Refuse EOF; no multi-gigabyte test artifact.
        for uploaded in range(4):
            with patch.object(self.service,'_storage_used',return_value=size*uploaded), \
                 patch('server.shutil.disk_usage',return_value=disk._replace(free=size)):
                with self.assertRaises(APIError) as ended:
                    self.service.upload('damaged','large.MP4',size,InspectThenEnd(size))
            self.assertEqual(ended.exception.status,400,'Admission should succeed until the fake stream ends')
            self.assertEqual(self.service.reserved,0)
        with patch.object(self.service,'_storage_used',return_value=size*3+1):
            with self.assertRaises(APIError) as beyond:
                self.service.upload('damaged','beyond.MP4',size,io.BytesIO())
        self.assertEqual(beyond.exception.status,507)
        self.assertIn('configured storage quota',beyond.exception.message)
        self.assertIn('Requires 4,294,967,295 bytes',beyond.exception.message)

    def test_clear_finished_batch_removes_inputs_results_and_frees_job_slots(self):
        snapshot, request = self.batch((b'normal',b'invalid_result',b'normal'))
        batch = self.batch_settled(snapshot['id'])
        original = self.directory/'my-original.MP4'
        original.write_bytes(b'original never uploaded for deletion')
        status = self.service.storage_snapshot()
        self.assertEqual(status['finished_job_count'],3)
        self.assertEqual(status['finished_result_bytes'],2*len(b'validated fake result'))
        code,_,response = self.request('POST','/api/recoveries/discard',json.dumps({'batch_ids':[batch['id']]}))
        self.assertEqual(code,200,response)
        self.assertEqual(set(response['discarded_job_ids']),{clip['job_id'] for clip in batch['clips']})
        self.assertEqual(response['discarded_batch_ids'],[batch['id']])
        self.assertGreater(response['discarded_bytes'],status['finished_result_bytes'])
        self.assertEqual(response['storage']['finished_job_count'],0)
        self.assertEqual(response['storage']['upload_count'],0)
        self.assertEqual(self.service._live_job_count(),0)
        for clip in batch['clips']:
            self.assertFalse((self.config.directory/'jobs'/clip['job_id']).exists())
            for suffix in ('','/events','/result'):
                self.assertEqual(self.request('GET',f"/api/jobs/{clip['job_id']}"+suffix)[0],410)
        self.assertEqual(self.request('GET',f"/api/batches/{batch['id']}")[0],410)
        self.assertEqual(self.request('POST','/api/batches',json.dumps(request))[0],410)
        again = self.service.discard_recoveries({'batch_ids':[batch['id']]})
        self.assertEqual((again['discarded_count'],again['discarded_bytes']),(0,0))
        self.assertEqual(original.read_bytes(),b'original never uploaded for deletion')
        self.config.max_jobs = 1
        identifier,_ = self.submit(request_id='new-after-clearing')
        self.assertEqual(self.settled(identifier)['status'],'completed')

    def test_clear_recovery_preserves_shared_reference_until_last_job_is_cleared(self):
        reference = self.upload('reference')
        jobs = []
        for index in range(2):
            value = {'request_id':f'shared-{index}','reference_id':reference,'damaged_id':self.upload('damaged')}
            job = self.service.submit(value)['job_id']
            self.settled(job)
            jobs.append((job,value))
        result = self.service.discard_recoveries({'job_ids':[jobs[0][0]]})
        self.assertEqual(result['retained_upload_ids'],[reference])
        self.assertIsNotNone(self.service._row('uploads',reference))
        self.assertEqual(self.request('GET',f'/api/jobs/{jobs[1][0]}/result')[0],200)
        self.assertEqual(self.service.storage_snapshot()['unused_upload_count'],0)
        self.assertEqual(self.request('POST','/api/jobs',json.dumps(jobs[0][1]))[0],410)
        self.service.discard_recoveries({'job_ids':[jobs[1][0]]})
        self.assertFalse((self.config.directory/'uploads'/(reference+'.MP4')).exists())
        self.assertEqual(self.service.storage_snapshot()['upload_count'],0)

    def test_clear_finished_bulk_includes_unused_uploads_and_keeps_unknown_namespace(self):
        identifier,_ = self.submit()
        self.settled(identifier)
        self.upload('lrv',b'unused old copy')
        unknown = self.config.directory/'jobs'/('f'*32)
        unknown.mkdir()
        (unknown/'recovered.MP4').write_bytes(b'not registered in database')
        code,_,response = self.request('POST','/api/recoveries/discard-finished',b'')
        self.assertEqual(code,200,response)
        self.assertEqual(response['discarded_count'],4) # one job, three inputs
        self.assertEqual(response['storage']['finished_job_count'],0)
        self.assertEqual(response['storage']['unused_upload_count'],0)
        self.assertTrue((unknown/'recovered.MP4').is_file())
        self.assertEqual(self.service.discard_recoveries(finished=True)['discarded_count'],0)

    def test_clear_recovery_intent_commit_failure_does_not_remove_any_files(self):
        identifier,inputs = self.submit()
        self.settled(identifier)
        result = self.config.directory/'jobs'/identifier/'recovered.MP4'
        self.service.db = CommitFault(self.service.db)
        with self.assertRaises(sqlite3.Error):
            self.service.discard_recoveries({'job_ids':[identifier]})
        self.assertTrue(result.is_file())
        self.assertEqual(self.service.snapshot(identifier)['status'],'completed')
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM recovery_discards').fetchone()[0],0)
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM uploads').fetchone()[0],2)
        self.service.discard_recoveries({'job_ids':[identifier]})
        self.assertFalse(result.exists())

    def test_clear_recovery_unlink_failure_retries_on_startup_without_reexecution(self):
        identifier,_ = self.submit()
        self.settled(identifier)
        with patch('server.shutil.rmtree',side_effect=PermissionError('simulated unlink refusal')) as remove:
            remove.avoids_symlink_attacks = True
            with self.assertRaises(PermissionError):
                self.service.discard_recoveries({'job_ids':[identifier]})
        self.assertEqual(self.request('GET',f'/api/jobs/{identifier}')[0],410)
        self.assertTrue((self.config.directory/'jobs'/identifier/'recovered.MP4').is_file())
        self.assertEqual(self.service._live_job_count(),0)
        self.stop()
        service = RecoveryService(self.config)
        try:
            self.assertFalse((self.config.directory/'jobs'/identifier).exists())
            self.assertEqual(service.storage_snapshot()['upload_count'],0)
            self.assertEqual(service.storage_snapshot()['finished_job_count'],0)
            self.assertIsNone(service.active)
            with self.assertRaises(APIError) as gone:
                service.snapshot(identifier)
            self.assertEqual(gone.exception.status,410)
        finally:
            service.close()

    def test_clear_recovery_final_commit_failure_reconciles_missing_files_on_retry(self):
        identifier,_ = self.submit()
        self.settled(identifier)
        with self.service.db:
            self.service.db.execute('''CREATE TRIGGER fail_recovery_finalize BEFORE UPDATE OF pending ON recovery_discards
                WHEN NEW.pending=0 BEGIN SELECT RAISE(ABORT,'simulated final commit failure'); END''')
        with self.assertRaises(sqlite3.Error):
            self.service.discard_recoveries({'job_ids':[identifier]})
        self.assertFalse((self.config.directory/'jobs'/identifier).exists())
        self.assertEqual(self.request('GET',f'/api/jobs/{identifier}')[0],410)
        with self.service.db:
            self.service.db.execute('DROP TRIGGER fail_recovery_finalize')
        retry = self.service.discard_recoveries({'job_ids':[identifier]})
        self.assertEqual(retry['discarded_bytes'],0)
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM upload_discards').fetchone()[0],0)
        self.assertEqual(self.service.storage_snapshot()['finished_job_count'],0)

    def test_clear_recovery_validates_all_namespaces_before_deletion_and_guards_links(self):
        first,_ = self.submit()
        self.settled(first)
        second,_ = self.submit()
        self.settled(second)
        directory = self.config.directory/'jobs'/second
        outside = self.directory/'external-video-directory'
        directory.rename(outside)
        directory.symlink_to(outside,target_is_directory=True)
        with self.assertRaises(APIError) as invalid:
            self.service.discard_recoveries({'job_ids':[first,second]})
        self.assertEqual(invalid.exception.status,409)
        self.assertTrue((self.config.directory/'jobs'/first/'recovered.MP4').is_file())
        self.assertTrue((outside/'recovered.MP4').is_file())
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM recovery_discards').fetchone()[0],0)
        directory.unlink()
        outside.rename(directory)
        nested = self.directory/'original-external.MP4'
        nested.write_bytes(b'keep external source')
        (directory/'nested-link').symlink_to(nested)
        self.service.discard_recoveries({'job_ids':[second]})
        self.assertEqual(nested.read_bytes(),b'keep external source')

    def test_clear_recovery_requires_idle_service_and_terminal_jobs(self):
        identifier,_ = self.submit(mode=b'wait')
        with self.assertRaises(APIError) as busy:
            self.service.discard_recoveries({'job_ids':[identifier]})
        self.assertEqual(busy.exception.status,409)
        self.service.cancel(identifier)
        self.settled(identifier)
        self.service.pending_uploads = 1
        try:
            with self.assertRaises(APIError) as busy:
                self.service.discard_recoveries(finished=True)
            self.assertEqual(busy.exception.status,409)
        finally:
            self.service.pending_uploads = 0
        with self.service.db:
            self.service.db.execute("UPDATE jobs SET status='queued' WHERE id=?",(identifier,))
        with self.assertRaises(APIError) as queued:
            self.service.discard_recoveries({'job_ids':[identifier]})
        self.assertEqual(queued.exception.status,409)

    def test_recovery_discard_routes_methods_limits_and_missing_ids(self):
        for path in ('/api/recoveries/discard','/api/recoveries/discard-finished'):
            self.assertEqual(self.request('GET',path)[0],405)
            self.assertEqual(self.request('HEAD',path)[0],405)
        self.assertEqual(self.request('POST','/api/recoveries/discard-finished',b'{}')[0],413)
        for value in (None,{'job_ids':['../bad']},{'batch_ids':['a'*32]*129},{'path':'/tmp/movie'}):
            self.assertEqual(self.request('POST','/api/recoveries/discard',json.dumps(value))[0],400)
        code,_,response = self.request('POST','/api/recoveries/discard',json.dumps({'job_ids':['0'*32],'batch_ids':['1'*32],'upload_ids':['2'*32]}))
        self.assertEqual(code,200,response)
        self.assertEqual(response['missing_job_ids'],['0'*32])
        self.assertEqual(response['missing_batch_ids'],['1'*32])
        self.assertEqual(response['missing_upload_ids'],['2'*32])

    def test_single_settlement_reclaims_stranded_working_directories_immediately(self):
        settle = self.service._settle
        injected = []
        def leave_orphan(identifier,*args):
            settle(identifier,*args)
            orphan = self.config.directory/'jobs'/identifier/'.recover-gopro-stranded'
            orphan.mkdir()
            (orphan/'large-working-copy').write_bytes(b'unpublished bytes')
            injected.append(orphan)
        with patch.object(self.service,'_settle',side_effect=leave_orphan):
            identifier,_ = self.submit()
            self.settled(identifier)
        self.assertEqual(len(injected),1)
        self.assertFalse(injected[0].exists())
        self.assertEqual(self.request('GET',f'/api/jobs/{identifier}/result')[0],200)

    def test_open_download_finishes_if_explicit_cleanup_unlinks_its_server_copy(self):
        identifier,_ = self.submit()
        self.settled(identifier)
        fstat = os.fstat
        cleared = []
        def clear_after_open(descriptor):
            if not cleared:
                cleared.append(True)
                self.service.discard_recoveries({'job_ids':[identifier]})
            return fstat(descriptor)
        with patch('server.os.fstat',side_effect=clear_after_open):
            code,headers,data = self.request('GET',f'/api/jobs/{identifier}/result')
        self.assertEqual(code,200)
        self.assertEqual(data,b'validated fake result')
        self.assertEqual(int(headers['Content-Length']),len(data))
        self.assertEqual(self.request('GET',f'/api/jobs/{identifier}/result')[0],410)

    def test_single_job_cancellation_and_cleanup(self):
        identifier, fields = self.submit(mode=b'wait')
        directory = self.config.directory/'jobs'/identifier
        wait_until(lambda: (directory/'ready').exists())
        self.assertGreater(self.service.reserved, 0)
        self.config.max_storage = self.service._storage_used() + self.service.reserved
        with self.assertRaises(APIError) as admission:
            self.service.upload('damaged', 'extra.MP4', 1, io.BytesIO(b'x'))
        self.assertEqual(admission.exception.status, 507)
        self.assertEqual(self.request('GET', f'/api/jobs/{identifier}/result')[0], 409)
        self.assertEqual(self.request('POST', '/api/jobs', json.dumps({**fields,'request_id':'different'}))[0], 409)
        self.assertEqual(self.request('POST', f'/api/jobs/{identifier}/cancel', b'')[0], 200)
        self.assertEqual(self.settled(identifier)['status'], 'cancelled')
        self.assertFalse(list(directory.glob('.recover-gopro-*')))
        self.assertFalse((directory/'recovered.MP4').exists())
        self.assertIsNone(self.service.active)
        self.assertEqual(self.service.reserved, 0)
        self.assertEqual(self.request('POST', f'/api/jobs/{identifier}/cancel', b'')[2]['status'], 'cancelled')

    def test_next_job_reclaims_only_terminal_workspaces_before_storage_admission(self):
        previous, fields = self.submit()
        previous_snapshot = self.settled(previous)
        self.assertEqual(previous_snapshot['status'], 'completed')
        jobs = self.config.directory/'jobs'
        previous_dir = jobs/previous
        result = (previous_dir/'recovered.MP4').read_bytes()
        retained_inputs = {path: path.read_bytes() for path in (self.config.directory/'uploads').iterdir()}
        originals = self.directory/'originals'
        originals.mkdir()
        original = originals/'original.MP4'
        original.write_bytes(b'external original')
        external_workspace = originals/'.recover-gopro-external'
        external_workspace.mkdir()
        (external_workspace/'keep').write_bytes(b'not service working data')
        orphan = previous_dir/'.recover-gopro-orphan'
        orphan.mkdir()
        (orphan/'large-intermediate').write_bytes(b'x' * 256 * 1024)
        (orphan/'external-link').symlink_to(original)
        link = previous_dir/'.recover-gopro-link'
        link.symlink_to(originals, target_is_directory=True)
        ordinary_file = previous_dir/'.recover-gopro-file'
        ordinary_file.write_bytes(b'not a working directory')
        ordinary_directory = previous_dir/'other-data'
        ordinary_directory.mkdir()
        workspaces = [orphan]
        preserved = [ordinary_directory, external_workspace]
        with self.service.lock, self.service.db:
            for identifier, status in [('d'*32, 'failed'), ('e'*32, 'cancelled'),
                                       ('f'*32, 'interrupted'), ('7'*32, 'running'),
                                       ('8'*32, 'cancelling'), ('6'*32, 'completed')]:
                self.service.db.execute('INSERT INTO jobs (id,status) VALUES (?,?)', (identifier,status))
                directory = jobs/identifier
                if identifier == '6'*32:
                    directory.symlink_to(originals, target_is_directory=True)
                    continue
                directory.mkdir()
                workspace = directory/'.recover-gopro-saved'
                workspace.mkdir()
                (workspace/'keep-or-reclaim').write_bytes(b'intermediate')
                (workspaces if status in ('failed','cancelled','interrupted') else preserved).append(workspace)
            self.service.db.execute('INSERT INTO jobs (id,status) VALUES (?,?)', ('../not-a-job','completed'))
        for directory in (jobs/('9'*32), self.config.directory/'not-a-job'):
            directory.mkdir()
            workspace = directory/'.recover-gopro-unowned'
            workspace.mkdir()
            (workspace/'keep').write_bytes(b'not a known terminal job')
            preserved.append(workspace)
        # Admission would fail until the orphan's intermediate is reclaimed.
        self.config.max_storage = self.service._storage_used() + 16 * 1024**2 - 128 * 1024
        code, _, next_job = self.request('POST', '/api/jobs', json.dumps({**fields,'request_id':'next-after-cleanup'}))
        self.assertEqual(code, 202, next_job)
        self.assertEqual(self.settled(next_job['job_id'])['status'], 'completed')
        self.assertTrue(all(not path.exists() for path in workspaces))
        self.assertTrue(all(path.is_dir() for path in preserved))
        self.assertTrue(link.is_symlink())
        self.assertTrue((jobs/('6'*32)).is_symlink())
        self.assertEqual(ordinary_file.read_bytes(), b'not a working directory')
        self.assertEqual(original.read_bytes(), b'external original')
        self.assertEqual((external_workspace/'keep').read_bytes(), b'not service working data')
        self.assertEqual((previous_dir/'recovered.MP4').read_bytes(), result)
        self.assertEqual(self.service.snapshot(previous), previous_snapshot)
        self.assertEqual(self.request('GET', f'/api/jobs/{previous}/result')[2], result)
        self.assertEqual({path: path.read_bytes() for path in retained_inputs}, retained_inputs)

    def test_next_upload_reclaims_terminal_workspaces_before_storage_admission(self):
        previous, _ = self.submit()
        snapshot = self.settled(previous)
        directory = self.config.directory/'jobs'/previous
        result = (directory/'recovered.MP4').read_bytes()
        retained_inputs = {path: path.read_bytes() for path in (self.config.directory/'uploads').iterdir()}
        orphan = directory/'.recover-gopro-before-upload'
        orphan.mkdir()
        (orphan/'intermediate').write_bytes(b'x' * 8192)
        # Fresh inputs after Next video must reach admission even if an old
        # orphan consumes the remaining upload budget.
        self.config.max_storage = self.service._storage_used() - 4096
        uploaded = self.upload('damaged', b'new input', 'next.MP4')
        self.assertFalse(orphan.exists())
        self.assertEqual((self.config.directory/'uploads'/f'{uploaded}.MP4').read_bytes(), b'new input')
        self.assertEqual((directory/'recovered.MP4').read_bytes(), result)
        self.assertEqual(self.service.snapshot(previous), snapshot)
        self.assertEqual({path: path.read_bytes() for path in retained_inputs}, retained_inputs)

    def test_active_job_refuses_next_submission_and_skips_upload_cleanup(self):
        identifier, fields = self.submit(mode=b'wait')
        directory = self.config.directory/'jobs'/identifier
        wait_until(lambda: (directory/'ready').exists())
        running = list(directory.glob('.recover-gopro-*'))
        previous = self.config.directory/'jobs'/('d'*32)
        previous.mkdir()
        orphan = previous/'.recover-gopro-orphan'
        orphan.mkdir()
        (orphan/'keep-while-busy').write_bytes(b'intermediate')
        with self.service.lock, self.service.db:
            self.service.db.execute('INSERT INTO jobs (id,status) VALUES (?,?)', ('d'*32,'interrupted'))
        code, _, _ = self.request('POST', '/api/jobs', json.dumps({**fields,'request_id':'busy-next'}))
        self.assertEqual(code, 409)
        self.assertTrue(orphan.is_dir())
        self.assertTrue(running and all(path.is_dir() for path in running))
        extra = self.upload('damaged', b'extra input', 'queued-selection.MP4')
        self.assertEqual((self.config.directory/'uploads'/f'{extra}.MP4').read_bytes(), b'extra input')
        self.assertTrue(orphan.is_dir(), 'upload admission must not clean while a worker is active')
        self.assertTrue(all(path.is_dir() for path in running))
        self.assertEqual(self.request('POST', f'/api/jobs/{identifier}/cancel', b'')[0], 200)
        self.assertEqual(self.settled(identifier)['status'], 'cancelled')

    def test_failed_workspace_cleanup_does_not_admit_job_or_remove_inputs_results(self):
        previous, fields = self.submit()
        snapshot = self.settled(previous)
        directory = self.config.directory/'jobs'/previous
        result = (directory/'recovered.MP4').read_bytes()
        inputs = {path: path.read_bytes() for path in (self.config.directory/'uploads').iterdir()}
        orphan = directory/'.recover-gopro-locked'
        orphan.mkdir()
        marker = orphan/'keep'
        marker.write_bytes(b'locked intermediate')
        request = json.dumps({**fields,'request_id':'retry-workspace-cleanup'})
        with patch('server.shutil.rmtree', side_effect=PermissionError('simulated cleanup failure')):
            code, _, value = self.request('POST', '/api/jobs', request)
        self.assertEqual(code, 507, value)
        self.assertIn('temporary working files', value['error'])
        self.assertIn('permissions', value['error'])
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
        self.assertIsNone(self.service.active)
        self.assertEqual(self.service.reserved, 0)
        self.assertEqual(marker.read_bytes(), b'locked intermediate')
        self.assertEqual((directory/'recovered.MP4').read_bytes(), result)
        self.assertEqual(self.service.snapshot(previous), snapshot)
        self.assertEqual({path: path.read_bytes() for path in inputs}, inputs)
        code, _, value = self.request('POST', '/api/jobs', request)
        self.assertEqual(code, 202, value)
        self.assertEqual(self.settled(value['job_id'])['status'], 'completed')
        self.assertFalse(orphan.exists())

    def test_restart_interrupted_workspace_is_reclaimed_on_next_recovery(self):
        previous, fields = self.submit()
        self.settled(previous)
        directory = self.config.directory/'jobs'/previous
        retained_result = (directory/'recovered.MP4').read_bytes()
        orphan = directory/'.recover-gopro-abrupt-stop'
        orphan.mkdir()
        (orphan/'intermediate').write_bytes(b'unpublished intermediate')
        self.stop()
        with sqlite3.connect(self.config.directory/'state.sqlite3') as db:
            db.execute('UPDATE jobs SET status=?,result=NULL WHERE id=?', ('running',previous))
        service = RecoveryService(self.config)
        try:
            self.assertEqual(service.snapshot(previous)['status'], 'interrupted')
            self.assertFalse(orphan.exists(), 'startup reclaims terminal workspaces immediately')
            next_job = service.submit({**fields,'request_id':'after-restart'})
            wait_until(lambda: service.snapshot(next_job['job_id'])['status'] in ('completed','failed'))
            self.assertEqual(service.snapshot(next_job['job_id'])['status'], 'completed')
            self.assertFalse(orphan.exists())
            self.assertEqual((directory/'recovered.MP4').read_bytes(), retained_result)
        finally:
            service.close()

    def test_false_completion_and_protocol_failure_do_not_publish(self):
        for mode in (b'false_success', b'malformed', b'invalid_result'):
            identifier, _ = self.submit(mode=mode)
            status = self.settled(identifier)
            self.assertEqual(status['status'], 'failed', status)
            self.assertEqual(self.request('GET', f'/api/jobs/{identifier}/result')[0], 409)
            self.assertFalse((self.config.directory/'jobs'/identifier/'recovered.MP4').exists())

    def test_diagnostics_are_bounded_unicode_and_paginated(self):
        identifier, _ = self.submit(mode=b'flood')
        self.assertEqual(self.settled(identifier)['status'], 'completed')
        events = self.service.events(identifier)
        self.assertTrue(events['gap'])
        all_events = []
        after = 0
        while True:
            batch = self.service.events(identifier, after)['events']
            if not batch:
                break
            self.assertLessEqual(len(batch), 64)
            all_events.extend(batch)
            after = batch[-1]['sequence']
        self.assertLessEqual(len(all_events), self.config.max_events)
        self.assertLessEqual(sum(len(json.dumps(e).encode()) for e in all_events), self.config.max_event_bytes)
        text = ''.join(e.get('text','') for e in all_events)
        self.assertIn('café📷', text)
        self.assertNotIn('\ufffd', text)
        self.assertEqual([e['event'] for e in all_events[-2:]], ['completed','settled'])

    def test_crashed_worker_descendant_is_stopped(self):
        identifier, _ = self.submit(mode=b'crash')
        self.assertEqual(self.settled(identifier)['status'], 'failed')
        marker = self.config.directory/'jobs'/identifier/'child.pid'
        pid = int(marker.read_text())
        def gone():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            # Linux minimal containers may not reap orphan zombies promptly;
            # a zombie is terminated and cannot hold pipes or execute work.
            status = Path(f'/proc/{pid}/stat')
            return status.exists() and status.read_text().split()[2] == 'Z'
        wait_until(gone)

    def test_event_storage_failure_cancels_and_does_not_deadlock_pipes(self):
        original = self.service._event
        def fail_diagnostics(identifier, event):
            if event['event'] == 'diagnostic':
                raise sqlite3.OperationalError('simulated full disk')
            return original(identifier, event)
        self.service._event = fail_diagnostics
        identifier, _ = self.submit(mode=b'flood')
        snapshot = self.settled(identifier)
        self.assertEqual(snapshot['status'], 'failed')
        self.assertEqual(snapshot['error']['code'], 'storage_failed')
        self.assertIsNone(self.service.active)
        self.assertEqual(self.service.reserved, 0)
        self.assertEqual(self.request('GET', f'/api/jobs/{identifier}/result')[0], 409)
        self.assertEqual(self.request('POST', '/api/uploads?role=damaged&name=x.MP4', b'x')[0], 503)

    def test_final_state_and_both_terminal_events_commit_atomically(self):
        with self.service.db:
            self.service.db.execute('''CREATE TRIGGER fail_settled BEFORE INSERT ON events
                WHEN NEW.payload LIKE '%"event": "settled"%'
                BEGIN SELECT RAISE(ABORT, 'simulated second final event failure'); END''')
        identifier, _ = self.submit()
        snapshot = self.settled(identifier)
        self.assertEqual(snapshot['status'], 'failed')
        self.assertEqual(snapshot['error']['code'], 'storage_failed')
        row = self.service.db.execute('SELECT status,result FROM jobs WHERE id=?', (identifier,)).fetchone()
        self.assertEqual(row['status'], 'running')
        self.assertIsNone(row['result'])
        self.assertNotIn('completed', [e['event'] for e in self.service.events(identifier)['events']])
        self.assertFalse((self.config.directory/'jobs'/identifier/'recovered.MP4').exists())
        with self.service.db:
            self.service.db.execute('DROP TRIGGER fail_settled')
        self.stop()
        service = RecoveryService(self.config)
        try:
            self.assertEqual(service.snapshot(identifier)['status'], 'interrupted')
            self.assertIsNone(service.snapshot(identifier)['result'])
            self.assertNotIn('completed', [e['event'] for e in service.events(identifier)['events']])
            with self.assertRaises(APIError):
                service.result(identifier)
        finally:
            service.close()

    def test_upload_commit_failure_rolls_back_metadata_and_file(self):
        self.service.db = CommitFault(self.service.db)
        code, _, _ = self.request('POST', '/api/uploads?role=damaged&name=failed.MP4', b'broken')
        self.assertEqual(code, 500)
        self.assertFalse(self.service.db.in_transaction)
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM uploads').fetchone()[0], 0)
        self.assertFalse(list((self.config.directory/'uploads').iterdir()))
        self.assertEqual((self.service.pending_uploads,self.service.reserved),(0,0))
        kept = self.upload('damaged', b'normal', 'kept.MP4')
        self.stop()
        service = RecoveryService(self.config)
        try:
            rows = service.db.execute('SELECT id,name FROM uploads').fetchall()
            self.assertEqual([(r['id'],r['name']) for r in rows], [(kept,'kept.MP4')])
        finally:
            service.close()

    def test_job_admission_commit_failure_rolls_back_and_removes_directory(self):
        fields = {'reference_id':self.upload('reference'),'damaged_id':self.upload('damaged'),
                  'request_id':'retry-failed-admission'}
        self.service.db = CommitFault(self.service.db)
        code, _, _ = self.request('POST', '/api/jobs', json.dumps(fields))
        self.assertEqual(code, 500)
        self.assertFalse(self.service.db.in_transaction)
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM jobs').fetchone()[0], 0)
        self.assertFalse(list((self.config.directory/'jobs').iterdir()))
        self.assertIsNone(self.service.active)
        self.assertEqual(self.service.reserved, 0)
        code, _, value = self.request('POST', '/api/jobs', json.dumps(fields))
        self.assertEqual(code, 202, value)
        self.assertEqual(self.settled(value['job_id'])['status'], 'completed')
        self.stop()
        service = RecoveryService(self.config)
        try:
            self.assertEqual(service.db.execute('SELECT count(*) FROM jobs').fetchone()[0], 1)
            self.assertEqual(service.snapshot(value['job_id'])['status'], 'completed')
        finally:
            service.close()

    def test_restart_marks_unsettled_job_interrupted(self):
        identifier, _ = self.submit()
        self.settled(identifier)
        self.stop()
        db = sqlite3.connect(self.config.directory/'state.sqlite3')
        db.execute('UPDATE jobs SET status=?,result=NULL WHERE id=?', ('running',identifier))
        db.commit()
        db.close()
        service = RecoveryService(self.config)
        try:
            self.assertEqual(service.snapshot(identifier)['status'], 'interrupted')
            self.assertEqual(service.events(identifier)['events'][-1]['event'], 'settled')
            with self.assertRaises(APIError):
                service.result(identifier)
        finally:
            service.close()

    def test_shutdown_cancels_job_and_releases_lock_after_reaping(self):
        identifier, _ = self.submit(mode=b'wait')
        directory = self.config.directory/'jobs'/identifier
        wait_until(lambda: (directory/'ready').exists())
        with self.assertRaises(ValueError):
            RecoveryService(self.config)
        self.stop()
        service = RecoveryService(self.config)
        try:
            self.assertEqual(service.snapshot(identifier)['status'], 'cancelled')
            self.assertFalse(list(directory.glob('.recover-gopro-*')))
        finally:
            service.close()

    def test_shutdown_interrupts_incomplete_http_upload(self):
        connection = socket.create_connection(('127.0.0.1',self.http.server_port),timeout=5)
        try:
            connection.sendall((f'POST /api/uploads?role=damaged&name=x.MP4 HTTP/1.1\r\n'
                f'Host: 127.0.0.1:{self.http.server_port}\r\nContent-Length: 1024\r\n\r\nx').encode())
            wait_until(lambda: list((self.config.directory/'uploads').glob('*.partial')))
            started = time.monotonic()
            self.stop()
            self.assertLess(time.monotonic()-started, 3)
            self.assertFalse(list((self.config.directory/'uploads').iterdir()))
        finally:
            connection.close()

    def test_abrupt_service_death_guardian_holds_lock_until_child_cleanup(self):
        directory = self.directory/'abrupt-state'
        program = '''
import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from server import Config,RecoveryHTTPServer,RecoveryService
service=RecoveryService(Config(Path(sys.argv[2]),sys.argv[4],sys.argv[5],worker=Path(sys.argv[3])))
http=RecoveryHTTPServer(('127.0.0.1',0),service)
print(http.server_port,flush=True)
http.serve_forever()
'''
        process = subprocess.Popen([sys.executable,'-B','-c',program,str(ROOT/'apps/server'),
            str(directory),str(self.fake),self.config.ffmpeg,self.config.ffprobe],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            port = int(process.stdout.readline())
            def request(path, value):
                conn = http.client.HTTPConnection('127.0.0.1',port,timeout=10)
                try:
                    conn.request('POST',path,body=value)
                    response = conn.getresponse()
                    result = json.loads(response.read())
                    self.assertIn(response.status,(201,202),result)
                    return result
                finally:
                    conn.close()
            reference = request('/api/uploads?role=reference&name=x.MP4',b'normal')['id']
            damaged = request('/api/uploads?role=damaged&name=y.MP4',b'stubborn')['id']
            identifier = request('/api/jobs',json.dumps({'reference_id':reference,'damaged_id':damaged}))['job_id']
            wait_until(lambda:(directory/'jobs'/identifier/'ready').exists())
            process.kill()
            process.wait(timeout=5)
            config = Config(directory,self.config.ffmpeg,self.config.ffprobe,worker=self.fake)
            with self.assertRaises(ValueError):
                RecoveryService(config)
            def restart():
                try:
                    return RecoveryService(config)
                except ValueError:
                    return None
            service = wait_until(restart,timeout=10)
            try:
                self.assertEqual(service.snapshot(identifier)['status'],'interrupted')
                self.assertFalse(list((directory/'jobs'/identifier).glob('.recover-gopro-*')))
                self.assertFalse((directory/'jobs'/identifier/'recovered.MP4').exists())
            finally:
                service.close()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def batch(self, modes=(b'normal', b'normal'), request_id='test-batch'):
        reference = self.upload('reference')
        proxy = self.upload('lrv')
        clips = [{'client_id': f'clip-{index}', 'reference_id': reference,
                  'damaged_id': self.upload('damaged', mode, f'GX{index:06}.MP4'),
                  'lrv_id': proxy if index % 2 else None}
                 for index, mode in enumerate(modes)]
        value = {'request_id': request_id, 'clips': clips}
        code, _, snapshot = self.request('POST', '/api/batches', json.dumps(value))
        self.assertEqual(code, 202, snapshot)
        return snapshot, value

    def batch_settled(self, identifier):
        return wait_until(lambda: (s if (s := self.service.batch_snapshot(identifier))['status'] in
                                  ('completed', 'cancelled', 'interrupted') else None))

    def test_batch_sequential_mixed_proxy_failures_and_idempotency(self):
        snapshot, value = self.batch((b'normal', b'invalid_result', b'normal'))
        identifier = snapshot['id']
        settled = self.batch_settled(identifier)
        self.assertEqual([c['status'] for c in settled['clips']], ['completed', 'failed', 'completed'])
        self.assertFalse(settled['clips'][0]['result']['telemetry_included'])
        # Failed proxy clip is isolated; the later clip still produces a result.
        for clip in (settled['clips'][0], settled['clips'][2]):
            self.assertEqual(self.request('GET', clip['result']['download_url'])[0], 200)
        jobs = [c['job_id'] for c in settled['clips']]
        self.assertEqual(len(set(jobs)), 3)
        # Every next clip starts after the preceding worker was reaped/settled.
        self.assertLessEqual(settled['clips'][0]['updated'], settled['clips'][1]['updated'])
        self.assertLessEqual(settled['clips'][1]['updated'], settled['clips'][2]['updated'])
        code, _, retry = self.request('POST', '/api/batches', json.dumps(value))
        self.assertEqual(code, 202)
        self.assertEqual(retry['id'], identifier)
        self.assertEqual([c['job_id'] for c in retry['clips']], jobs)
        changed = {**value, 'clips': list(reversed(value['clips']))}
        self.assertEqual(self.request('POST', '/api/batches', json.dumps(changed))[0], 409)
        self.stop()
        service = RecoveryService(self.config)
        try:
            self.assertEqual(service.batch_snapshot(identifier)['clips'], settled['clips'])
        finally:
            service.close()

    def test_batch_cancel_current_is_targeted_and_continues(self):
        snapshot, _ = self.batch((b'wait', b'wait', b'normal'))
        identifier = snapshot['id']
        first = snapshot['clips'][0]['job_id']
        second = snapshot['clips'][1]['job_id']
        wait_until(lambda: (self.config.directory/'jobs'/first/'ready').exists())
        code, _, _ = self.request('POST', f'/api/batches/{identifier}/cancel-current', json.dumps({'job_id': first}))
        self.assertEqual(code, 200)
        wait_until(lambda: (self.config.directory/'jobs'/second/'ready').exists())
        # A delayed retry for clip one must never cancel clip two.
        self.assertEqual(self.request('POST', f'/api/batches/{identifier}/cancel-current', json.dumps({'job_id': first}))[0], 200)
        self.assertEqual(self.service.snapshot(second)['status'], 'running')
        self.request('POST', f'/api/batches/{identifier}/cancel-current', json.dumps({'job_id': second}))
        settled = self.batch_settled(identifier)
        self.assertEqual([c['status'] for c in settled['clips']], ['cancelled', 'cancelled', 'completed'])

    def test_batch_stop_prevents_later_starts_and_preserves_success(self):
        snapshot, _ = self.batch((b'normal', b'wait', b'normal'))
        identifier = snapshot['id']
        second = snapshot['clips'][1]['job_id']
        third = snapshot['clips'][2]['job_id']
        wait_until(lambda: (self.config.directory/'jobs'/second/'ready').exists())
        code, _, stopping = self.request('POST', f'/api/batches/{identifier}/stop', b'')
        self.assertEqual(code, 200)
        self.assertIn(stopping['status'], ('stopping', 'cancelled'))
        settled = self.batch_settled(identifier)
        self.assertEqual([c['status'] for c in settled['clips']], ['completed', 'cancelled', 'cancelled'])
        self.assertFalse((self.config.directory/'jobs'/third).exists())
        self.assertEqual(self.request('GET', settled['clips'][0]['result']['download_url'])[0], 200)
        self.assertEqual(self.request('POST', f'/api/batches/{identifier}/stop', b'')[2]['status'], 'cancelled')

    def test_batch_bounds_roles_duplicate_ids_and_single_job_exclusion(self):
        reference = self.upload('reference')
        damaged = self.upload('damaged', b'wait')
        clip = {'client_id': 'clip', 'reference_id': reference, 'damaged_id': damaged}
        for clips in ([], [clip]*33, [clip,clip], [{**clip, 'client_id':'../bad'}],
                      [{**clip,'damaged_id':reference}], [{**clip,'path':'/tmp/personal.MP4'}],
                      [clip, {**clip, 'client_id':'other'}]):
            self.assertEqual(self.request('POST','/api/batches',json.dumps({'request_id':'bad','clips':clips}))[0],400)
        snapshot = self.service.submit_batch({'request_id':'valid','clips':[clip]})
        with self.assertRaises(APIError) as blocked:
            self.service.submit({'reference_id':reference,'damaged_id':damaged})
        self.assertEqual(blocked.exception.status,409)
        with self.assertRaises(APIError) as blocked:
            self.service.submit_batch({'request_id':'other-batch','clips':[clip]})
        self.assertEqual(blocked.exception.status,409)
        self.service.cancel_batch(snapshot['id'], stop=True)
        self.batch_settled(snapshot['id'])

    def test_batch_admission_commit_failure_rolls_back_all_rows(self):
        reference = self.upload('reference')
        damaged = self.upload('damaged')
        value = {'request_id':'commit-fault','clips':[{'client_id':'one','reference_id':reference,'damaged_id':damaged}]}
        self.service.db = CommitFault(self.service.db)
        # Cleanup uses no transaction before the atomic batch INSERT.
        with self.assertRaises(sqlite3.OperationalError):
            self.service.submit_batch(value)
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM batches').fetchone()[0],0)
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM jobs').fetchone()[0],0)
        self.assertIsNone(self.service.active)
        snapshot = self.service.submit_batch(value)
        self.assertEqual(self.batch_settled(snapshot['id'])['status'],'completed')

    def test_batch_worker_start_failure_continues_and_storage_refusal_is_atomic(self):
        reference = self.upload('reference')
        clips = [{'client_id':str(i),'reference_id':reference,'damaged_id':self.upload('damaged')} for i in range(2)]
        value = {'request_id':'start-failure','clips':clips}
        self.config.max_jobs = 1
        with self.assertRaises(APIError) as blocked:
            self.service.submit_batch(value)
        self.assertEqual(blocked.exception.status,507)
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM batches').fetchone()[0],0)
        self.config.max_jobs = 128
        with patch('server.subprocess.Popen', side_effect=OSError('start refused')):
            snapshot = self.service.submit_batch(value)
        self.assertEqual(snapshot['status'],'completed')
        self.assertEqual([c['status'] for c in snapshot['clips']],['failed','failed'])

    def test_batch_restart_interrupts_pending_without_automatic_resume(self):
        snapshot, _ = self.batch((b'wait', b'normal'))
        identifier = snapshot['id']
        first, pending = [c['job_id'] for c in snapshot['clips']]
        wait_until(lambda: (self.config.directory/'jobs'/first/'ready').exists())
        # Graceful shutdown reaps current work but deliberately leaves queue
        # intent for startup interruption, never silently starting pending work.
        self.stop()
        service = RecoveryService(self.config)
        try:
            state = service.batch_snapshot(identifier)
            self.assertEqual(state['status'],'interrupted')
            self.assertEqual(state['clips'][1]['status'],'interrupted')
            self.assertFalse((self.config.directory/'jobs'/pending).exists())
            self.assertIsNone(service.active)
        finally:
            service.close()

    def test_batch_storage_failure_halts_queue_and_reports_interruption(self):
        with self.service.db:
            self.service.db.execute('''CREATE TRIGGER fail_batch_settlement BEFORE INSERT ON events
                WHEN NEW.payload LIKE '%"event": "settled"%'
                BEGIN SELECT RAISE(ABORT, 'simulated batch storage failure'); END''')
        snapshot, _ = self.batch()
        identifier = snapshot['id']
        interrupted = wait_until(lambda: (s if (s := self.service.batch_snapshot(identifier))['status']=='interrupted' else None))
        self.assertEqual(interrupted['error']['code'],'storage_failed')
        self.assertEqual(interrupted['clips'][0]['status'],'failed')
        self.assertEqual(interrupted['clips'][1]['status'],'interrupted')
        self.assertFalse((self.config.directory/'jobs'/snapshot['clips'][1]['job_id']).exists())
        with self.service.db:
            self.service.db.execute('DROP TRIGGER fail_batch_settlement')

    def test_batch_routes_methods_and_targeted_cancel_validation(self):
        snapshot, _ = self.batch((b'wait',))
        identifier = snapshot['id']
        base = f'/api/batches/{identifier}'
        self.assertEqual(self.request('GET',base)[0],200)
        self.assertEqual(self.request('HEAD',base)[0],200)
        self.assertEqual(self.request('GET','/api/batches')[0],405)
        self.assertEqual(self.request('POST',base,b'')[0],405)
        self.assertEqual(self.request('GET',base+'/stop')[0],405)
        self.assertEqual(self.request('POST',base+'/stop',b'nonempty')[0],413)
        self.assertEqual(self.request('POST',base+'/cancel-current',b'')[0],400)
        self.assertEqual(self.request('POST',base+'/cancel-current',json.dumps({'job_id':'0'*32}))[0],400)
        self.assertEqual(self.request('GET',base+'?ignored=1')[0],400)
        self.service.cancel_batch(identifier,stop=True)
        self.batch_settled(identifier)

    def test_batch_stop_before_first_worker_launch_cancels_every_clip(self):
        reference = self.upload('reference')
        value = {'request_id':'stop-before-launch','clips':[
            {'client_id':str(i),'reference_id':reference,'damaged_id':self.upload('damaged')}
            for i in range(2)]}
        with patch.object(self.service, '_advance_batch'):
            snapshot = self.service.submit_batch(value)
        self.assertEqual([c['status'] for c in snapshot['clips']],['queued','queued'])
        stopped = self.service.cancel_batch(snapshot['id'],stop=True)
        self.assertEqual(stopped['status'],'cancelled')
        self.assertEqual([c['status'] for c in stopped['clips']],['cancelled','cancelled'])
        self.assertFalse(list((self.config.directory/'jobs').iterdir()))

    def test_batch_reclaims_terminal_workspace_before_next_clip(self):
        settle = self.service._settle
        injected = []
        def leave_orphan(identifier, *args):
            settle(identifier, *args)
            if not injected:
                orphan = self.config.directory/'jobs'/identifier/'.recover-gopro-stranded'
                orphan.mkdir()
                (orphan/'intermediate').write_bytes(b'orphan working bytes')
                injected.append(orphan)
        with patch.object(self.service, '_settle', side_effect=leave_orphan):
            snapshot, _ = self.batch((b'normal', b'wait'))
            second = snapshot['clips'][1]['job_id']
            wait_until(lambda: (self.config.directory/'jobs'/second/'ready').exists())
            self.assertEqual(len(injected),1)
            self.assertFalse(injected[0].exists())
            first = self.service.batch_snapshot(snapshot['id'])['clips'][0]
            self.assertEqual(first['status'],'completed')
            self.assertEqual(self.request('GET',first['result']['download_url'])[0],200)
            self.service.cancel_batch(snapshot['id'],stop=True)
            self.batch_settled(snapshot['id'])

    def test_batch_persisted_stop_signals_worker_even_if_pending_event_write_fails(self):
        snapshot, _ = self.batch((b'wait', b'normal'))
        first = snapshot['clips'][0]['job_id']
        wait_until(lambda: (self.config.directory/'jobs'/first/'ready').exists())
        with self.service.lock:
            with self.service.db:
                self.service.db.execute('''CREATE TRIGGER fail_pending_cancel BEFORE INSERT ON events
                    WHEN NEW.payload LIKE '%"event": "cancelled"%'
                    BEGIN SELECT RAISE(ABORT, 'simulated pending cancellation failure'); END''')
            with patch.object(self.service, '_signal', wraps=self.service._signal) as signal_worker:
                with self.assertRaises(sqlite3.Error):
                    self.service.cancel_batch(snapshot['id'],stop=True)
                signal_worker.assert_called()
                self.assertTrue(self.service.active['cancelled'])
            with self.service.db:
                self.service.db.execute('DROP TRIGGER fail_pending_cancel')
        settled = self.batch_settled(snapshot['id'])
        self.assertEqual([c['status'] for c in settled['clips']],['cancelled','cancelled'])
        self.assertFalse((self.config.directory/'jobs'/snapshot['clips'][1]['job_id']).exists())

    def test_batch_cancel_current_signals_even_if_cancelling_status_write_fails(self):
        snapshot, _ = self.batch((b'wait', b'normal'))
        first = snapshot['clips'][0]['job_id']
        wait_until(lambda: (self.config.directory/'jobs'/first/'ready').exists())
        with self.service.lock:
            with self.service.db:
                self.service.db.execute('''CREATE TRIGGER fail_cancelling BEFORE UPDATE OF status ON jobs
                    WHEN NEW.status = 'cancelling'
                    BEGIN SELECT RAISE(ABORT, 'simulated cancellation state failure'); END''')
            with patch.object(self.service, '_signal', wraps=self.service._signal) as signal_worker:
                with self.assertRaises(sqlite3.Error):
                    self.service.cancel_batch(snapshot['id'],job_id=first)
                signal_worker.assert_called()
            self.assertFalse(self.service.db.in_transaction)
            with self.service.db:
                self.service.db.execute('DROP TRIGGER fail_cancelling')
        settled = self.batch_settled(snapshot['id'])
        self.assertEqual([c['status'] for c in settled['clips']],['cancelled','completed'])

    def test_real_recovery_with_and_without_telemetry(self):
        # CI tests the source checkout without installing it. The supervisor
        # correctly clears PYTHONPATH, so bootstrap this trusted test source.
        self.fake.write_text(f'''
import runpy, sys
sys.path.insert(0, {str(ROOT/'src')!r})
runpy.run_path({str(ROOT/'tools/worker.py')!r}, run_name='__main__')
''')
        reference = self.upload('reference', (self.source/'good.MP4').read_bytes())
        damaged = self.upload('damaged', (self.source/'GX000001.MP4').read_bytes(), 'clip café.MP4')
        proxy = self.upload('lrv', (self.source/'GL000001.LRV').read_bytes())
        for lrv in (None, proxy):
            body = json.dumps({'reference_id':reference, 'damaged_id':damaged, 'lrv_id':lrv})
            code, _, value = self.request('POST', '/api/jobs', body)
            self.assertEqual(code, 202, value)
            identifier = value['job_id']
            status = self.settled(identifier)
            self.assertEqual(status['status'], 'completed', status)
            self.assertEqual(status['result']['telemetry_included'], lrv is not None)
            self.assertEqual(status['result']['duration_seconds'], 2)
            self.assertEqual(status['result']['output_name'], 'clip café-fixed.MP4')
            code, headers, video = self.request('GET', f'/api/jobs/{identifier}/result')
            self.assertEqual(code, 200)
            self.assertIn('caf%C3%A9', headers['Content-Disposition'])
            output = self.directory/f'{identifier}.MP4'
            output.write_bytes(video)
            report = json.loads(subprocess.check_output([self.config.ffprobe,'-v','error','-show_streams','-of','json',str(output)]))
            v = next(s for s in report['streams'] if s['codec_type']=='video')
            a = next(s for s in report['streams'] if s['codec_type']=='audio')
            self.assertEqual((v['codec_name'],v['codec_tag_string'],v['r_frame_rate'],int(v['nb_frames'])),('hevc','hvc1','30/1',self.frames))
            self.assertEqual((a['codec_name'],a['sample_rate'],a['channels']),('aac','48000',2))
            decoded = subprocess.run([self.config.ffmpeg,'-v','error','-xerror','-i',str(output),'-f','null','-'],capture_output=True)
            self.assertEqual((decoded.returncode,decoded.stderr),(0,b''))
        self.assertEqual((self.source/'GX000001.MP4').read_bytes(), (self.config.directory/'uploads'/f'{damaged}.MP4').read_bytes())


if __name__ == '__main__':
    raise SystemExit(run_tests(ServerTests))
