"""Release signing must preserve source apps and reject unsafe bundle contents."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from reporting import run_tests

spec = importlib.util.spec_from_file_location('release_macos', Path(__file__).resolve().parents[1] / 'apps/desktop/scripts/release_macos.py')
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class SigningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.app = self.root / 'Original.app'
        self.binary = self.app / 'Contents/Resources/python/bin/python3.15'
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b'\xcf\xfa\xed\xfe' + b'synthetic code')

    def test_aliases_are_preserved_and_external_or_broken_links_are_rejected(self):
        alias = self.binary.with_name('python3')
        alias.symlink_to('python3.15')
        self.assertEqual(release.code_files(self.app), [self.binary])
        alias.unlink()
        for target in ('missing', str(self.binary), '../../../../../../outside'):
            alias.symlink_to(target)
            with self.assertRaises((ValueError, FileNotFoundError)):
                release.code_files(self.app)
            alias.unlink()

    def test_missing_identity_or_existing_destination_never_changes_original(self):
        output = self.root / 'Signed.app'
        before = self.binary.read_bytes()
        with patch.object(release, 'run', return_value=subprocess.CompletedProcess([], 0, '0 valid identities', '')):
            with self.assertRaises(ValueError):
                release.sign(self.app, output, '-')
        self.assertFalse(output.exists())
        output.mkdir()
        sentinel = output / 'keep'
        sentinel.write_text('existing app')
        identity = 'Developer ID Application: Example (ABCDEFGHIJ)'
        identities = '1) ' + 'A' * 40 + ' "' + identity + '"'
        with patch.object(release, 'run', return_value=subprocess.CompletedProcess([], 0, identities, '')):
            with self.assertRaises(FileExistsError):
                release.sign(self.app, output, identity)
        self.assertEqual(sentinel.read_text(), 'existing app')
        self.assertEqual(self.binary.read_bytes(), before)

    def test_rejects_output_inside_source_or_signed_app(self):
        with self.assertRaises(ValueError):
            release.sign(self.app, self.app / 'nested.app', '-')
        with self.assertRaises(ValueError):
            release.notarize(self.app, 'unused', self.app / 'notary')
        self.assertFalse((self.app / 'notary').exists())

    def test_development_adhoc_and_incomplete_signatures_are_not_distribution_signatures(self):
        valid = ('Authority=Developer ID Application: Example (ABCDEFGHIJ)\n'
                 'TeamIdentifier=ABCDEFGHIJ\nTimestamp=Dec 3, 2026\n'
                 'CodeDirectory v=20500 size=123 flags=0x10000(runtime) hashes=1\n')
        self.assertEqual(release.signature_team(valid), 'ABCDEFGHIJ')
        for invalid in (valid.replace('Developer ID Application', 'Apple Development'),
                        valid.replace('Timestamp=', 'Signed Time='),
                        valid.replace('(runtime)', '(adhoc)'),
                        'Signature=adhoc\nTeamIdentifier=not set\n'):
            with self.assertRaises(ValueError):
                release.signature_team(invalid)


if __name__ == '__main__':
    raise SystemExit(run_tests(SigningTests))
