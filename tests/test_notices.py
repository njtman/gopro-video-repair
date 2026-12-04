"""Small packaging checks; no runtime downloads or license policy database."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from reporting import run_tests

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('notices', ROOT / 'apps/desktop/scripts/notices.py')
notices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notices)


class NoticeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bundle = Path(self.directory.name)
        self.sources = self.bundle / 'notices/sources'
        self.sources.mkdir(parents=True)
        self.document = self.bundle / 'notices/ACKNOWLEDGMENTS.txt'
        self.document.write_text('GoPro Video Repair — Licenses & acknowledgments\n' + 'fixture text\n' * 100)
        (self.sources / 'fixture.crate').write_bytes(b'fixture')
        self.manifest = {'notices_inputs': notices.inputs(), 'notices_sources': ['fixture.crate']}
        self.save_manifest()

    def save_manifest(self):
        (self.bundle / 'manifest.json').write_text(json.dumps(self.manifest))

    def verify(self, gpl=False):
        def output(args, **kwargs):
            if args[-1] == '-buildconf':
                return '--enable-shared --disable-static' + (' --enable-gpl' if gpl else '')
            return 'version 2.1 of the License, or (at your option) any later version.'
        with patch.object(notices.subprocess, 'check_output', side_effect=output):
            notices.verify(self.bundle)

    def test_valid_bundle_and_missing_document(self):
        self.verify()
        self.document.unlink()
        with self.assertRaises(FileNotFoundError):
            self.verify()

    def test_changed_dependencies_require_regeneration(self):
        self.manifest['notices_inputs']['cargo_lock'] = 'stale'
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, 'Dependency inputs changed'):
            self.verify()

    def test_gpl_configuration_and_missing_source_are_detected(self):
        with self.assertRaisesRegex(ValueError, 'configuration'):
            self.verify(gpl=True)
        (self.sources / 'fixture.crate').unlink()
        with self.assertRaisesRegex(ValueError, 'sources are missing'):
            self.verify()

    def test_cargo_about_license_text_and_author_attribution_are_preserved(self):
        report = {'licenses': [{'name': 'MIT', 'text': 'Original license and copyright',
                  'used_by': [{'crate': {'name': 'example', 'version': '1.2', 'authors': ['Original Author']}}]}]}
        heading, text = list(notices.rust_sections(report))[0]
        self.assertIn('example 1.2', heading)
        self.assertIn('Original Author', heading)
        self.assertEqual(text, 'Original license and copyright')


if __name__ == '__main__':
    run_tests(NoticeTests)
