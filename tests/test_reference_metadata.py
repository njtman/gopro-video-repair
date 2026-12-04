"""Independent reference matching where bounded original metadata survives."""
import contextlib
from fractions import Fraction
import io
from pathlib import Path
import struct
import tempfile
import unittest

from fixtures import make_fixture
from reporting import run_tests
from smoke import run

from gopro_video_repair.media_metadata import RecordingFormat, recording_format
from gopro_video_repair.recovery import RecoveryRequest, recover


def box(kind, payload, extended=False):
    return (struct.pack('>I4sQ', 1, kind, len(payload)+16) if extended else
            struct.pack('>I4s', len(payload)+8, kind)) + payload


def format_data(width=320, height=180, rate=(30, 1)):
    fields = b'VRESL\x04\x00\x02'+struct.pack('>II', width, height)
    fields += b'VFPSL\x04\x00\x02'+struct.pack('>II', *rate)
    return b'DEVC\x00\x01'+struct.pack('>H', len(fields))+fields


def container(metadata, damaged=b'', extended=False):
    return (box(b'ftyp', b'isom\x00\x00\x00\x00') +
            box(b'moov', box(b'udta', box(b'GPMF', metadata, extended)), extended) +
            box(b'mdat', damaged))


class ReferenceMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix='gopro-reference-fixtures-')
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        for label, rate, size in [('matching', 30, '320x180'),
                                   ('dimensions', 30, '128x72'), ('rate', 60, '320x180')]:
            directory = cls.root/label
            directory.mkdir()
            make_fixture(directory, Fraction(rate), run, size=size)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gopro-reference-check-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_retained_metadata_rejects_resolution_and_rate_mismatches(self):
        damaged = self.directory/'damaged.MP4'
        damaged.write_bytes(container(format_data(), (self.root/'matching/GX000001.MP4').read_bytes()))
        for mismatch in ('dimensions', 'rate'):
            with self.subTest(mismatch=mismatch), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                output = self.directory/(mismatch+'.MP4')
                errors = []
                code = recover(RecoveryRequest(self.root/mismatch/'good.MP4', damaged, output, None), on_error=errors.append)
                self.assertEqual(code, 1)
                self.assertFalse(output.exists())
                self.assertIn('recording metadata does not match', errors[0])
        self.assertFalse(list(self.directory.glob('.recover-gopro-*')))

    def test_matching_metadata_recovers_without_changing_the_source(self):
        damaged = self.directory/'damaged.MP4'
        original = container(format_data(), (self.root/'matching/GX000001.MP4').read_bytes())
        damaged.write_bytes(original)
        output = self.directory/'recovered.MP4'
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(recover(RecoveryRequest(self.root/'matching/good.MP4', damaged, output, None)), 0)
        self.assertEqual(damaged.read_bytes(), original)
        self.assertEqual(run('ffmpeg', '-v', 'error', '-i', str(output), '-f', 'null', '-').stderr.strip(), '')

    def test_metadata_reader_ignores_missing_malformed_and_conflicting_evidence(self):
        path = self.directory/'input.MP4'
        cases = [(self.root/'matching/GX000001.MP4').read_bytes(),
                 box(b'ftyp', b'isom\x00\x00\x00\x00')+box(b'mdat', format_data()),
                 container(format_data())[:-12],
                 container(b'VERS' + b'\x00'*8),
                 container(format_data()+format_data(128, 72)),
                 container(b'X'*(1024**2+4))]
        for value in cases:
            path.write_bytes(value)
            self.assertIsNone(recording_format(path))
            self.assertEqual(path.read_bytes(), value)

    def test_metadata_reader_supports_extended_boxes_and_exact_fractional_rate(self):
        path = self.directory/'input.MP4'
        path.write_bytes(container(format_data(rate=(30000, 1001))+b'\x00'*20, extended=True))
        self.assertEqual(recording_format(path), RecordingFormat((320, 180), Fraction(30000, 1001)))


if __name__ == '__main__':
    raise SystemExit(run_tests(ReferenceMetadataTests))
