"""Publication safety using real synthetic recovery and focused fault injection."""
import contextlib
from fractions import Fraction
import io
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from fixtures import make_fixture
from reporting import run_tests
from smoke import run

from gopro_video_repair import recovery as engine


class PublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = tempfile.TemporaryDirectory(prefix='gopro-publication-fixture-')
        cls.addClassCleanup(fixture.cleanup)
        cls.source = Path(fixture.name)
        make_fixture(cls.source, Fraction(30), run)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='gopro-publication-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.output = self.directory/'recovered.MP4'
        self.results, self.errors = [], []
        self.logs = io.StringIO()

    def recover(self):
        with contextlib.redirect_stdout(self.logs), contextlib.redirect_stderr(self.logs):
            code = engine.recover(engine.RecoveryRequest(self.source/'good.MP4',
                self.source/'GX000001.MP4', self.output, None),
                on_result=self.results.append, on_error=self.errors.append)
        self.assertFalse(list(self.directory.glob('.recover-gopro-*')))
        return code

    def test_destination_created_during_validation_is_never_replaced(self):
        validate = engine.validate_final
        sentinel = b'unrelated file created after preflight'
        def competing_destination(*args, **kwargs):
            report = validate(*args, **kwargs)
            self.output.write_bytes(sentinel)
            return report
        with patch.object(engine, 'validate_final', side_effect=competing_destination):
            self.assertEqual(self.recover(), 1)
        self.assertEqual(self.output.read_bytes(), sentinel)
        self.assertEqual(self.results, [])
        self.assertIn('refusing to overwrite', self.errors[0])

    def test_late_symlink_is_preserved_without_touching_its_target(self):
        validate = engine.validate_final
        target = self.directory/'unrelated.MP4'
        target.write_bytes(b'keep original')
        def competing_destination(*args, **kwargs):
            report = validate(*args, **kwargs)
            self.output.symlink_to(target)
            return report
        with patch.object(engine, 'validate_final', side_effect=competing_destination):
            self.assertEqual(self.recover(), 1)
        self.assertTrue(self.output.is_symlink())
        self.assertEqual(target.read_bytes(), b'keep original')

    def test_timestamp_failure_happens_before_publication(self):
        with patch.object(engine.os, 'utime', side_effect=OSError('injected timestamp failure')):
            self.assertEqual(self.recover(), 1)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.results, [])
        self.assertIn('No final output was published', self.logs.getvalue())

    def test_interrupt_at_publication_retains_a_successful_result(self):
        link = os.link
        def link_then_interrupt(*args, **kwargs):
            link(*args, **kwargs)
            os.kill(os.getpid(), signal.SIGINT)
        with patch.object(engine.os, 'link', side_effect=link_then_interrupt):
            self.assertEqual(self.recover(), 0)
        self.assertEqual(len(self.results), 1)
        self.assertEqual(self.output.stat().st_mtime_ns, (self.source/'GX000001.MP4').stat().st_mtime_ns)
        self.assertNotIn('No final output was published', self.logs.getvalue())
        self.assertFalse(self.errors)

    def test_link_failure_does_not_publish_a_partial_copy(self):
        with patch.object(engine.os, 'link', side_effect=OSError('hard links unsupported')):
            self.assertEqual(self.recover(), 1)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.results, [])
        self.assertIn('hard links unsupported', self.errors[0])

    def test_logging_failure_after_publication_keeps_success(self):
        original = print
        def fail_completion(*args, **kwargs):
            if args == ('Recovery complete',):
                raise OSError('injected completion log failure')
            original(*args, **kwargs)
        with patch('builtins.print', side_effect=fail_completion):
            self.assertEqual(self.recover(), 0)
        self.assertEqual(len(self.results), 1)
        self.assertTrue(self.output.is_file())
        self.assertNotIn('No final output was published', self.logs.getvalue())


if __name__ == '__main__':
    raise SystemExit(run_tests(PublicationTests))
