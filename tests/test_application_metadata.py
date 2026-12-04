"""Application identity is consistent for hosts, workers, and reporting."""
import json
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from gopro_video_repair.application import application_metadata, worker_environment
from gopro_video_repair import reporting as sentry_reporting
from reporting import run_tests


class ApplicationMetadataTests(unittest.TestCase):
    def test_local_builds_never_implicitly_become_production(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(application_metadata()['environment'], 'development')
        with patch.dict(os.environ, {'GOPRO_APP_ENVIRONMENT': 'prodution'}):
            self.assertEqual(application_metadata()['environment'], 'development')

    def test_host_identity_roundtrips_through_worker_environment(self):
        for environment in ('development', 'beta', 'production'):
            with self.subTest(environment=environment), patch.dict(os.environ, {
                    'GOPRO_APP_ENVIRONMENT': environment,
                    'GOPRO_APP_RELEASE': 'gopro-video-repair@0.1.0-beta.1'}):
                host = application_metadata()
                child = worker_environment()
            with patch.dict(os.environ, child, clear=True):
                self.assertEqual(application_metadata(), host)

    def test_invalid_release_uses_the_shared_default(self):
        defaults = json.loads(Path(__file__).resolve().parents[1].joinpath('src/gopro_video_repair/resources/application-metadata.json').read_text())
        for release in ('', 'x' * 201, 'bad\nvalue'):
            with self.subTest(release=release), patch.dict(os.environ, {'GOPRO_APP_RELEASE': release}):
                self.assertEqual(application_metadata()['release'], defaults['release'])

    def test_python_sdk_receives_application_identity(self):
        calls = []
        sdk = types.SimpleNamespace(init=lambda **options: calls.append(options))
        with patch.dict(sys.modules, {'sentry_sdk': sdk, 'sentry_sdk.transport': types.SimpleNamespace(HttpTransport=object)}), patch.object(sentry_reporting, '_client_ready', False), \
                patch.object(sentry_reporting, '_sdk', None), patch.dict(os.environ, {
                    'GOPRO_APP_ENVIRONMENT': 'beta', 'GOPRO_APP_RELEASE': 'gopro-video-repair@0.1.0-beta.1'}):
            try:
                self.assertTrue(sentry_reporting.configure('https://public@example.com/1', True, 'python-worker'))
                self.assertEqual(calls[0]['environment'], 'beta')
                self.assertEqual(calls[0]['release'], 'gopro-video-repair@0.1.0-beta.1')
            finally:
                sentry_reporting._enabled.clear()


if __name__ == '__main__':
    run_tests(ApplicationMetadataTests)
