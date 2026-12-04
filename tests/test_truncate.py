"""Prefix-copy safety checks use small byte fixtures, not personal footage."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from reporting import run_tests

spec = importlib.util.spec_from_file_location('truncate_gopro', Path(__file__).resolve().parents[1] / 'tools/truncate_gopro.py')
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


class TruncateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gopro-truncate-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'GX000001.MP4'
        self.source.write_bytes(b'0123456789abcdef')
        self.destination = self.root / 'truncated.MP4'
        self.limit = patch.object(tool, 'TRUNCATED_BYTES', 10)
        self.limit.start()
        self.addCleanup(self.limit.stop)

    def test_exact_prefix_preserves_source_and_refuses_overwrite_or_source_alias(self):
        before = self.source.stat().st_mtime_ns
        with patch.object(tool, 'BUFFER_BYTES', 3):
            tool.truncate_copy(self.source, self.destination)
        self.assertEqual(self.destination.read_bytes(), b'0123456789')
        self.assertEqual(self.source.read_bytes(), b'0123456789abcdef')
        self.assertEqual(self.source.stat().st_mtime_ns, before)
        for destination in (self.destination, self.source):
            with self.assertRaises(FileExistsError):
                tool.truncate_copy(self.source, destination)
        self.assertEqual(self.destination.read_bytes(), b'0123456789')

    def test_short_and_equal_inputs_are_rejected_without_padding(self):
        for size in (0, 9, 10):
            self.source.write_bytes(b'x' * size)
            with self.assertRaises(ValueError):
                tool.truncate_copy(self.source, self.destination)
            self.assertFalse(self.destination.exists())

    def test_output_directory_retains_matching_names_and_duplicate_names_are_rejected(self):
        output = self.root / 'copies'
        self.assertEqual(tool.main(['--output-dir', str(output), str(self.source)]), 0)
        self.assertEqual((output / self.source.name).read_bytes(), b'0123456789')
        other = self.root / 'other'
        self.assertEqual(tool.main(['--output-dir', str(other), str(self.source), str(self.source)]), 1)
        self.assertFalse(other.exists())

    def test_default_name_and_broken_symlink_are_safe(self):
        self.assertEqual(tool.main([str(self.source)]), 0)
        self.assertEqual(self.source.with_name('GX000001-truncated.MP4').read_bytes(), b'0123456789')
        self.destination.symlink_to(self.root / 'missing.MP4')
        with self.assertRaises(FileExistsError):
            tool.truncate_copy(self.source, self.destination)
        self.assertTrue(self.destination.is_symlink())

    def test_partial_copy_is_removed_on_write_failure(self):
        original = Path.open
        class BrokenTarget:
            def __enter__(self):
                self.file = original(self.path, 'xb')
                return self
            def write(self, chunk):
                self.file.write(chunk[:2])
                raise OSError('synthetic disk full')
            def __exit__(self, *args):
                self.file.close()
        def open_path(path, *args, **kwargs):
            if path == self.destination:
                target = BrokenTarget(); target.path = path
                return target
            return original(path, *args, **kwargs)
        with patch.object(Path, 'open', open_path):
            with self.assertRaisesRegex(OSError, 'disk full'):
                tool.truncate_copy(self.source, self.destination)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.source.read_bytes(), b'0123456789abcdef')


if __name__ == '__main__':
    run_tests(TruncateTests)
