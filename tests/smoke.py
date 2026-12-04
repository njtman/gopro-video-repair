"""Generate a descriptor-backed synthetic fixture and exercise real recovery."""
import hashlib
import json
from fractions import Fraction
from pathlib import Path
import subprocess
import tempfile
import unittest

from reporting import run_tests
from fixtures import make_fixture

ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'{args[0]} failed:\n{result.stdout}\n{result.stderr}')
    return result


def run_case(rate):
    with tempfile.TemporaryDirectory(prefix='gopro smoke ') as name:
        directory = Path(name)
        expected_frames = make_fixture(directory, rate, run)
        command = ['bash', str(ROOT / 'tools/recover_gopro_batch.sh'), str(directory), 'GX000001.MP4']
        recovered = run(*command)
        assert 'without telemetry' in recovered.stdout
        output = directory / 'GX000001-fixed.MP4'
        streams = json.loads(run('ffprobe', '-v', 'error', '-show_streams',
                                 '-of', 'json', str(output)).stdout)['streams']
        video = next(s for s in streams if s['codec_type'] == 'video')
        audio = next(s for s in streams if s['codec_type'] == 'audio')
        assert (video['codec_name'], video['codec_tag_string']) == ('hevc', 'hvc1')
        assert Fraction(video['r_frame_rate']) == rate
        assert (audio['codec_name'], int(audio['sample_rate']), audio['channels']) == ('aac', 48000, 2)
        assert len(streams) == 2
        # Check actual packet timing: r_frame_rate alone still reports the
        # expected rate when rounded frame durations accumulate clock drift.
        packets = json.loads(run('ffprobe', '-v', 'error', '-select_streams', 'v:0',
                                 '-show_packets', '-show_entries',
                                 'packet=pts,dts,duration', '-of', 'json',
                                 str(output)).stdout)['packets']
        time_base = Fraction(video['time_base'])
        assert len(packets) == expected_frames, 'Recovered frames were dropped'
        for i, packet in enumerate(packets):
            for field in ('pts', 'dts'):
                actual = int(packet[field]) * time_base
                assert actual == i / rate, (rate, i, field, actual, i / rate)
            assert int(packet['duration']) * time_base == 1 / rate, (
                rate, i, 'duration', packet['duration'], time_base)
        assert int(video['duration_ts']) * time_base == len(packets) / rate
        decoded = run('ffmpeg', '-v', 'error', '-i', str(output), '-f', 'null', '-')
        assert not decoded.stderr.strip(), decoded.stderr
        digest = hashlib.sha256(output.read_bytes()).digest()
        refused = subprocess.run(command, capture_output=True, text=True)
        assert refused.returncode != 0 and 'Output already exists' in refused.stderr
        assert hashlib.sha256(output.read_bytes()).digest() == digest
        assert not list(directory.glob('.recover-gopro-*'))
    print(f'PASS ({rate} fps): synthetic recovery, exact packet timing, decode, overwrite refusal, cleanup')


class SmokeTests(unittest.TestCase):
    def test_30_fps(self):
        run_case(Fraction(30))

    def test_30000_1001_fps(self):
        run_case(Fraction(30000, 1001))

    def test_60000_1001_fps(self):
        run_case(Fraction(60000, 1001))

    def test_24000_1001_fps(self):
        run_case(Fraction(24000, 1001))


if __name__ == '__main__':
    raise SystemExit(run_tests(SmokeTests))
