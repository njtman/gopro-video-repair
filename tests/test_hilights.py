"""HiLight timing and media preservation with synthetic recording/proxy pairs."""
import contextlib
from fractions import Fraction
import hashlib
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from fixtures import make_fixture, make_telemetry_proxy
from reporting import run_tests
from smoke import run

from gopro_video_repair.media_metadata import hilights, trim_hilights, write_hilights
from gopro_video_repair.recovery import RecoveryRequest, recover


def box(kind, payload):
    return struct.pack('>I4s', len(payload)+8, kind)+payload


def tag_box(values):
    return box(b'HMMT', struct.pack('>I', len(values))+struct.pack(f'>{len(values)}I', *values))


def wrapped(metadata, media=b''):
    return box(b'ftyp', b'isom\x00\x00\x00\x00')+box(b'moov', box(b'udta', metadata))+box(b'mdat', media)


def independent_tags(path):
    """Small separate reader: inspect only real moov/udta child boxes."""
    data = path.read_bytes()
    def children(data):
        cursor = 0
        while cursor < len(data):
            size, kind = struct.unpack_from('>I4s', data, cursor)
            width = 8
            if size == 1:
                size, width = struct.unpack_from('>Q', data, cursor+8)[0], 16
            elif size == 0:
                size = len(data)-cursor
            yield kind, data[cursor+width:cursor+size]
            cursor += size
    for kind, movie in children(data):
        if kind == b'moov':
            for kind, user in children(movie):
                if kind == b'udta':
                    for kind, payload in children(user):
                        if kind == b'HMMT':
                            count = struct.unpack_from('>I', payload)[0]
                            return struct.unpack_from(f'>{count}I', payload, 4)
    return None


def packets(path):
    return json.loads(run('ffprobe', '-v', 'error', '-show_packets', '-show_data_hash',
                         'sha256', '-of', 'json', str(path)).stdout)['packets']


class HiLightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix='gopro-hilight-fixtures-')
        cls.addClassCleanup(temporary.cleanup)
        cls.fixture = Path(temporary.name)
        make_fixture(cls.fixture, Fraction(30), run)
        # Reference tags belong to a different recording and must never leak.
        write_hilights(cls.fixture/'good.MP4', (1200,))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gopro-hilight-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.damaged = self.root/'damaged.MP4'
        self.damaged.write_bytes((self.fixture/'GX000001.MP4').read_bytes())
        self.proxy = self.root/'matching.LRV'
        make_telemetry_proxy(self.proxy)

    def recovery(self, name, proxy=True):
        output = self.root/name
        errors = []
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = recover(RecoveryRequest(self.fixture/'good.MP4', self.damaged, output,
                                           self.proxy if proxy else None), on_error=errors.append)
        self.assertEqual(code, 0, errors)
        self.assertFalse(list(self.root.glob('.recover-gopro-*')))
        self.assertEqual(run('ffmpeg', '-v', 'error', '-i', str(output), '-f', 'null', '-').stderr.strip(), '')
        self.assertLess(output.read_bytes().index(b'moov'), output.read_bytes().index(b'mdat'))
        return output

    def test_original_tags_take_precedence_and_media_telemetry_remain_identical(self):
        baseline = self.recovery('baseline.MP4')
        self.assertIsNone(independent_tags(baseline))
        original = wrapped(tag_box((0, 999, 1000, 1500, 2999, 3000)), self.damaged.read_bytes())
        self.damaged.write_bytes(original)
        write_hilights(self.proxy, (967, 1467, 2967))
        proxy_before = self.proxy.read_bytes()
        output = self.recovery('tagged.MP4')
        self.assertEqual(independent_tags(output), (0, 500, 1999))
        # Compare each compressed packet, its stream and timestamps, not just playability.
        signature = lambda path: [(p['stream_index'], p['pts'], p.get('dts'), p['data_hash']) for p in packets(path)]
        self.assertEqual(signature(output), signature(baseline))
        self.assertEqual(self.damaged.read_bytes(), original)
        self.assertEqual(self.proxy.read_bytes(), proxy_before)

    def test_proxy_fallback_retains_its_recorded_clock_and_empty_original_is_authoritative(self):
        write_hilights(self.proxy, (0, 967, 1467, 2967, 4000))
        output = self.recovery('proxy-tags.MP4')
        self.assertEqual(independent_tags(output), (467, 1967))
        self.damaged.write_bytes(wrapped(tag_box(()), self.damaged.read_bytes()))
        output = self.recovery('empty.MP4')
        self.assertIsNone(independent_tags(output))

    def test_malformed_missing_and_conflicting_metadata_never_supply_tags(self):
        cases = [b'not a container'+tag_box((1200,)),
                 wrapped(tag_box((1200,)))[:-12],
                 wrapped(box(b'HMMT', struct.pack('>I', 101))),
                 wrapped(box(b'HMMT', struct.pack('>I', 0)+b'nonzero padding')),
                 wrapped(tag_box((1400, 1200))),
                 wrapped(tag_box((1200,))+tag_box((1300,))),
                 box(b'ftyp', b'isom\x00\x00\x00\x00')+box(b'mdat', tag_box((1200,)))]
        for value in cases:
            self.damaged.write_bytes(value)
            self.assertIsNone(hilights(self.damaged))
            self.assertEqual(self.damaged.read_bytes(), value)
        media = (self.fixture/'GX000001.MP4').read_bytes()
        self.damaged.write_bytes(wrapped(box(b'HMMT', b'bad'), media))
        self.assertIsNone(independent_tags(self.recovery('malformed.MP4', proxy=False)))
        reserved = struct.pack('>II', 1, 1234)+bytes(396)
        self.damaged.write_bytes(wrapped(box(b'HMMT', reserved)))
        self.assertEqual(hilights(self.damaged), (1234,))

    def test_rounding_and_interval_boundaries_use_exact_fractional_time(self):
        self.assertEqual(trim_hilights((1000, 1001, 1500, 2000, 2001),
                         Fraction(1001, 1000), Fraction(1)), (0, 499, 999))
        self.assertEqual(trim_hilights((1001,), Fraction(1000, 1001), Fraction(1)), (2,))
        self.assertEqual(trim_hilights((0,), Fraction(0), Fraction(1, 10000)), (0,))

    def test_chunk_offset_promotion_and_backwards_copy_preserve_media(self):
        payload = bytes(range(256))*8193
        offsets = box(b'stco', bytes(4)+struct.pack('>II', 1, 0xfffffff0))
        offsets += box(b'co64', bytes(4)+struct.pack('>IQ', 1, 0x100000010))
        movie = box(b'moov', box(b'trak', box(b'mdia', box(b'minf', box(b'stbl', offsets)))))
        before = box(b'ftyp', b'isom\x00\x00\x00\x00')+movie+box(b'mdat', payload)
        self.damaged.write_bytes(before)
        write_hilights(self.damaged, (1000, 1500))
        after = self.damaged.read_bytes()
        delta = len(after)-len(before)
        self.assertEqual(independent_tags(self.damaged), (1000, 1500))
        self.assertEqual(hashlib.sha256(after[after.index(b'mdat')+4:]).digest(), hashlib.sha256(payload).digest())
        self.assertNotIn(b'stco', after)
        at = after.index(b'co64')
        self.assertEqual(struct.unpack_from('>Q', after, at+12)[0], 0xfffffff0+delta)
        at = after.index(b'co64', at+4)
        self.assertEqual(struct.unpack_from('>Q', after, at+12)[0], 0x100000010+delta)

    def test_metadata_write_failure_never_publishes_a_partial_result(self):
        self.damaged.write_bytes(wrapped(tag_box((1500,)), self.damaged.read_bytes()))
        output = self.root/'failed.MP4'
        def failed_write(path, values):
            path.write_bytes(b'incomplete staged metadata')
            raise OSError('injected metadata write failure')
        with patch('gopro_video_repair.recovery.write_hilights', side_effect=failed_write), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = recover(RecoveryRequest(self.fixture/'good.MP4', self.damaged, output, None))
        self.assertEqual(code, 1)
        self.assertFalse(output.exists())
        self.assertFalse(list(self.root.glob('.recover-gopro-*')))


if __name__ == '__main__':
    raise SystemExit(run_tests(HiLightTests))
