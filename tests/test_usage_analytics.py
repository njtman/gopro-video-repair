"""Consent independence, schema redaction, and bounded metric transport policy."""
import sys
import types
import unittest
from unittest.mock import patch
from gopro_video_repair import reporting
from gopro_video_repair.usage import permitted, duration_bucket
from reporting import run_tests


class UsageAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.options = []
        self.sent = []
        outer = self
        class HttpTransport:
            def capture_envelope(self, envelope): outer.sent.append(envelope)
        self.sdk = types.SimpleNamespace(init=lambda **options: self.options.append(options),
            metrics=types.SimpleNamespace(count=lambda *args, **kwargs: None),
            get_client=lambda: types.SimpleNamespace(close=lambda **kwargs: None),
            capture_exception=lambda error: None)
        for name, value in (('_configuration', None), ('_client_ready', False), ('_sdk', None), ('_generation', 0)):
            context = patch.object(reporting, name, value); context.start(); self.addCleanup(context.stop)
        context = patch.dict(sys.modules, {'sentry_sdk': self.sdk,
            'sentry_sdk.transport': types.SimpleNamespace(HttpTransport=HttpTransport)})
        context.start(); self.addCleanup(context.stop)
        reporting._enabled.clear(); reporting._usage_enabled.clear()
        self.addCleanup(reporting._enabled.clear); self.addCleanup(reporting._usage_enabled.clear)

    def configure(self, crash, usage):
        return reporting.configure('https://public@example.com/1', crash, 'web-server', usage)

    def envelope(self, *kinds):
        return types.SimpleNamespace(items=[types.SimpleNamespace(headers={'type': kind}) for kind in kinds])

    def test_opt_out_does_not_initialize_or_transmit(self):
        self.assertFalse(self.configure(False, False))
        reporting.capture_usage('gopro.videos.repaired', {'mode':'single', 'telemetry':False})
        self.assertEqual(self.options, [])

    def test_crash_and_usage_are_independent_at_filter_and_transport(self):
        for crash, usage in ((False, True), (True, False), (True, True)):
            with self.subTest(crash=crash, usage=usage):
                self.configure(crash, usage)
                event = reporting._sanitize({'exception':{}}, 'web-server')
                self.assertEqual(event is not None, crash)
                transport = self.options[-1]['transport']()
                envelope = self.envelope('event','trace_metric','log','session','attachment')
                transport.capture_envelope(envelope)
                self.assertEqual([i.headers['type'] for i in envelope.items],
                                 (['event'] if crash else []) + (['trace_metric'] if usage else []))

    def test_revoked_batches_cannot_reappear_after_reenable(self):
        self.configure(False, True)
        stale = self.options[-1]['transport']()
        self.configure(False, False)
        stale.capture_envelope(self.envelope('trace_metric'))
        self.configure(False, True)
        stale.capture_envelope(self.envelope('trace_metric'))
        self.assertEqual(self.sent, [])

    def test_worker_summary_is_fixed_and_uses_current_crash_consent(self):
        events = []
        self.sdk.capture_event = events.append
        self.configure(True, False)
        reporting.capture_worker_failure()
        self.assertEqual(events, [{'message':'Recovery worker exited unexpectedly', 'level':'error'}])
        safe = self.options[-1]['before_send'](events[0], {})
        self.assertEqual(safe['tags'], {'component':'python-worker'})
        self.assertEqual(safe['exception'], {})
        stale = self.options[-1]['transport']()
        self.configure(False, True)
        reporting.capture_worker_failure()
        self.assertEqual(len(events), 1)
        self.configure(True, True)
        stale.capture_envelope(self.envelope('event'))
        self.assertEqual(self.sent, [])
        reporting.capture_worker_failure()
        self.assertEqual(len(events), 2)

    def test_metric_attributes_are_reconstructed_without_private_context(self):
        self.configure(False, True)
        metric={'name':'gopro.videos.repaired','type':'counter','value':1,
            'trace_id':'private-session', 'span_id':'private-span', 'attributes':{
                'mode':'batch','telemetry':True,
                'user.name':'PRIVATE_MARKER','filename':'PRIVATE_MARKER.MP4'}}
        safe=reporting._sanitize_metric(metric, 'web-server')
        self.assertNotIn('PRIVATE_MARKER', str(safe))
        self.assertEqual(len(safe['trace_id']),32); self.assertNotEqual(safe['trace_id'],'private-session'); self.assertIsNone(safe['span_id'])
        self.assertEqual(safe['attributes']['platform'], 'web')
        self.assertEqual(safe['attributes']['schema_version'], 1)
        self.assertIn('environment', safe['attributes']); self.assertIn('release', safe['attributes'])

    def test_unknown_and_incomplete_payloads_are_rejected(self):
        for name, attributes in [('private.filename',{}),('gopro.videos.repaired',{}),
                ('gopro.usage',{'action':'anything /private/video.MP4'}),
                ('gopro.usage',{'action':'app_opened','filename':'private.MP4'})]:
            self.assertFalse(permitted(name, attributes))
        self.assertTrue(permitted('gopro.usage', {'action':'app_opened'}))
        self.assertEqual([duration_bucket(n) for n in (0,60,300,900,3600)],
                         ['under_1m','1_to_5m','5_to_15m','15_to_60m','over_60m'])


if __name__ == '__main__': run_tests(UsageAnalyticsTests)
