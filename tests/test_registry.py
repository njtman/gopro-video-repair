"""Publication policy tests: no network calls, credentials, or image pushes."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from reporting import run_tests

spec = importlib.util.spec_from_file_location('registry', Path(__file__).resolve().parents[1] / 'docker/registry.py')
registry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(registry)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='gopro-registry-policy-')
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.event = {'repository': {'owner': {'type': 'User'}},
                      'release': {'tag_name': 'v0.2', 'prerelease': False}}
        self.event_path = self.directory / 'event.json'
        self.output = self.directory / 'output'

    def prepare(self, kind='workflow_dispatch', state='private', ref='refs/heads/main'):
        self.event_path.write_text(json.dumps(self.event))
        with patch.dict(os.environ, {'GITHUB_EVENT_PATH': str(self.event_path),
                                    'GITHUB_REPOSITORY': 'example/gopro-video-repair',
                                    'GITHUB_EVENT_NAME': kind, 'GITHUB_REF': ref,
                                    'GITHUB_OUTPUT': str(self.output)}), \
             patch.object(registry, 'visibility', return_value=state), \
             patch.object(registry.sys, 'argv', ['registry.py', 'prepare']), \
             patch.object(registry.subprocess, 'check_output', return_value='abcdef0123456789\n'):
            registry.main()
        return self.output.read_text()

    def test_manual_publishes_only_sha(self):
        output = self.prepare()
        self.assertIn(':sha-abcdef012345', output)
        self.assertNotIn(':latest', output)
        self.assertNotIn(':v0.2', output)

    def test_new_package_can_use_private_default(self):
        self.assertIn(':sha-abcdef012345', self.prepare(state=None))

    def test_public_package_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'not private'):
            self.prepare(state='public')
        self.assertFalse(self.output.exists())

    def test_manual_feature_branch_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'only from main'):
            self.prepare(ref='refs/heads/feature')

    def test_release_and_prerelease_tags(self):
        self.assertIn(':latest', self.prepare(kind='release'))
        self.output.unlink()
        self.event['release'] = {'tag_name': 'v0.2-rc1', 'prerelease': True}
        output = self.prepare(kind='release')
        self.assertIn(':v0.2-rc1', output)
        self.assertNotIn(':latest', output)

    def test_invalid_release_tag_is_rejected(self):
        self.event['release']['tag_name'] = 'invalid\ninjected=value'
        with self.assertRaisesRegex(RuntimeError, 'Release image tags'):
            self.prepare(kind='release')
        self.assertFalse(self.output.exists())



if __name__ == '__main__':
    raise SystemExit(run_tests(RegistryTests))
