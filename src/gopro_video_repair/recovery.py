#!/usr/bin/env python3
"""Recover a truncated GoPro HERO11-style HEVC/AAC MP4.

Usage:
    python3 -m gopro_video_repair good.MP4 corrupt.MP4 final.mp4
    python3 -m gopro_video_repair good.MP4 corrupt.MP4 final.mp4 --lrv matching.LRV

The damaged file is scanned for GoPro's 16-byte GP descriptors.  The healthy
file supplies only the HEVC VPS/SPS/PPS decoder configuration; all recovered
picture and sound data comes from the damaged file.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from fractions import Fraction
import json
import mmap
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import BinaryIO, Callable, Sequence
from gopro_video_repair.media_metadata import hilights, recording_format, trim_hilights, write_hilights


VIDEO_PREFIX = b"GP\x00"
VIDEO_TYPES = {1, 2, 3}
AUDIO_MAGIC = b"GP\x04\x00"
ZERO4 = b"\x00\x00\x00\x00"
START_CODE = b"\x00\x00\x00\x01"

AAC_SAMPLE_RATE = 48_000
AAC_SAMPLES_PER_FRAME = 1_024

# ADTS values for the format established from the healthy GoPro recording.
AAC_PROFILE = 1          # ADTS profile 1 == AAC-LC (object type 2)
AAC_FREQUENCY_INDEX = 3  # 48 kHz
AAC_CHANNEL_CONFIG = 2   # stereo

MIN_VIDEO_PAYLOAD = 50
MAX_VIDEO_PAYLOAD = 5_000_000
MIN_VIDEO_TICKS = 1
MAX_VIDEO_TICKS = 5_000
MIN_AUDIO_PAYLOAD = 100
MAX_AUDIO_PAYLOAD = 2_000


class RecoveryError(RuntimeError):
    """A safe, user-facing recovery failure."""


@dataclass(frozen=True)
class RecoveryRequest:
    good_mp4: Path
    corrupt_mp4: Path
    output_mp4: Path
    lrv: Path | None = None


@dataclass
class VideoStats:
    samples: int
    payload_bytes: int
    duration_ticks: int
    skipped_ticks: int
    skipped_descriptors: int
    initial_frame_ticks: int
    rejected: int
    counts: dict[int, int]
    tick_counts: dict[int, int]


@dataclass(frozen=True)
class VideoFormat:
    rate: Fraction
    time_base: Fraction
    first_frame_ticks: int
    width: int
    height: int

    @property
    def rate_text(self) -> str:
        return f"{self.rate.numerator}/{self.rate.denominator}"

    @property
    def time_base_text(self) -> str:
        return f"{self.time_base.numerator}/{self.time_base.denominator}"

    @property
    def expected_frame_ticks(self) -> Fraction:
        return Fraction(1, 1) / (self.rate * self.time_base)


@dataclass
class AudioStats:
    found_packets: int
    written_packets: int
    payload_bytes: int
    rejected: int


@dataclass
class TelemetryInfo:
    path: Path
    stream_index: int
    codec_name: str
    start_time: float
    duration: float
    handler_name: str
    keys: list[str]
    creation_time: str | None


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def run_command(
    command: Sequence[str],
    *,
    capture_stdout: bool = False,
    label: str,
) -> subprocess.CompletedProcess[bytes]:
    """Run a child process and turn failures into concise recovery errors."""
    try:
        result = subprocess.run(
            list(command),
            stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise RecoveryError(f"Could not run {command[0]} while {label}: {exc}") from exc

    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        if detail:
            detail = "\n".join(detail.splitlines()[-20:])
            raise RecoveryError(f"{label} failed:\n{detail}")
        raise RecoveryError(f"{label} failed with exit status {result.returncode}.")
    return result


def require_tools() -> tuple[str, str]:
    missing = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    if missing:
        joined = ", ".join(missing)
        raise RecoveryError(
            f"Required program(s) not found: {joined}. Install FFmpeg and make "
            "sure both ffmpeg and ffprobe are on PATH."
        )
    return shutil.which("ffmpeg") or "ffmpeg", shutil.which("ffprobe") or "ffprobe"


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Recover descriptor-backed HEVC and AAC from a truncated GoPro MP4 "
            "using a healthy recording made with the same camera settings."
        )
    )
    parser.add_argument("good_mp4", type=Path, help="healthy reference MP4")
    parser.add_argument("corrupt_mp4", type=Path, help="damaged/truncated MP4")
    parser.add_argument("output_mp4", type=Path, help="new recovered MP4")
    parser.add_argument(
        "--lrv",
        type=Path,
        metavar="MATCHING.LRV",
        help=(
            "matching intact GoPro LRV proxy; its time-aligned gpmd telemetry "
            "track will be copied into the recovered MP4"
        ),
    )
    return parser.parse_args()


def validate_paths(
    good: Path,
    corrupt: Path,
    output: Path,
    lrv: Path | None,
) -> tuple[Path, Path, Path, Path | None]:
    good = good.expanduser().resolve()
    corrupt = corrupt.expanduser().resolve()
    output = output.expanduser().resolve()
    lrv = lrv.expanduser().resolve() if lrv is not None else None

    for label, path in (("Healthy reference", good), ("Damaged input", corrupt)):
        if not path.is_file():
            raise RecoveryError(f"{label} is not a readable file: {path}")
        if path.stat().st_size < 1_024:
            raise RecoveryError(f"{label} is implausibly small: {path}")

    if output.suffix.lower() != ".mp4":
        raise RecoveryError("The output filename must end in .mp4.")
    if lrv is not None:
        if not lrv.is_file():
            raise RecoveryError(f"Matching LRV is not a readable file: {lrv}")
        if lrv.stat().st_size < 1_024:
            raise RecoveryError(f"Matching LRV is implausibly small: {lrv}")

    protected_inputs = (good, corrupt) if lrv is None else (good, corrupt, lrv)
    if output in protected_inputs:
        raise RecoveryError("The output must not overwrite an input file.")
    if output.exists():
        raise RecoveryError(f"Output already exists; refusing to overwrite it: {output}")
    if not output.parent.is_dir():
        raise RecoveryError(f"Output directory does not exist: {output.parent}")
    if not os.access(output.parent, os.W_OK):
        raise RecoveryError(f"Output directory is not writable: {output.parent}")
    return good, corrupt, output, lrv


def split_annex_b(data: bytes) -> list[bytes]:
    return [part for part in re.split(b"\x00\x00\x00\x01|\x00\x00\x01", data) if part]


def nal_type(nal: bytes) -> int | None:
    if len(nal) < 2 or (nal[0] & 0x80) or (nal[1] & 0x07) == 0:
        return None
    return (nal[0] >> 1) & 0x3F


def inspect_reference(ffprobe: str, reference: Path) -> VideoFormat:
    result = run_command(
        [
            ffprobe,
            "-v", "error",
            "-select_streams", "v:0",
            "-read_intervals", "%+#1",
            "-show_packets",
            "-show_entries",
            "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,time_base:packet=duration",
            "-of", "json",
            str(reference),
        ],
        capture_stdout=True,
        label="inspecting the healthy reference",
    )
    try:
        report = json.loads(result.stdout)
        stream = report["streams"][0]
        codec = stream["codec_name"]
        rate = Fraction(stream["r_frame_rate"])
        if rate <= 0:
            rate = Fraction(stream["avg_frame_rate"])
        time_base = Fraction(stream["time_base"])
        width = int(stream["width"])
        height = int(stream["height"])
        expected_ticks = Fraction(1, 1) / (rate * time_base)
        packet_duration = report.get("packets", [{}])[0].get("duration")
        first_frame_ticks = (
            int(packet_duration)
            if packet_duration is not None
            else int(expected_ticks + Fraction(1, 2))
        )
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError, json.JSONDecodeError) as exc:
        raise RecoveryError("The healthy reference has no readable video stream.") from exc
    if codec != "hevc":
        raise RecoveryError(
            f"The healthy reference video is {codec!r}, not HEVC. Use a healthy "
            "GoPro recording made with matching HEVC settings."
        )
    if rate <= 0 or time_base <= 0 or width <= 0 or height <= 0 or first_frame_ticks <= 0:
        raise RecoveryError("The healthy reference has invalid video timing or dimensions.")

    # A normal constant-rate reference packet should be within one time-base
    # tick of the rational frame duration. A larger discrepancy makes automatic
    # descriptor timing unsafe.
    if abs(Fraction(first_frame_ticks, 1) - expected_ticks) > 1:
        raise RecoveryError(
            "The healthy reference's first-frame duration is inconsistent with "
            f"its frame rate ({rate}) and time base ({time_base})."
        )
    return VideoFormat(rate, time_base, first_frame_ticks, width, height)


def inspect_lrv_telemetry(ffprobe: str, ffmpeg: str, lrv: Path) -> TelemetryInfo:
    """Find and inspect the actual gpmd track in a matching GoPro LRV."""
    result = run_command(
        [
            ffprobe,
            "-v", "error",
            "-show_entries",
            "stream=index,codec_name,codec_type,codec_tag_string,start_time,duration:stream_tags=handler_name,creation_time:format_tags=creation_time",
            "-of", "json",
            str(lrv),
        ],
        capture_stdout=True,
        label="inspecting telemetry in the matching LRV",
    )
    try:
        report = json.loads(result.stdout)
        streams = report["streams"]
        stream = next(
            item
            for item in streams
            if str(item.get("codec_tag_string", "")).lower() == "gpmd"
        )
        stream_index = int(stream["index"])
        codec_name = str(stream.get("codec_name", "unknown"))
        start_time = float(stream.get("start_time", 0.0))
        duration = float(stream["duration"])
        handler_name = str(stream.get("tags", {}).get("handler_name", "GoPro MET"))
        creation_time = report.get("format", {}).get("tags", {}).get("creation_time")
        if creation_time is None:
            creation_time = stream.get("tags", {}).get("creation_time")
        if creation_time is None:
            creation_time = next(
                (
                    item.get("tags", {}).get("creation_time")
                    for item in streams
                    if item.get("tags", {}).get("creation_time")
                ),
                None,
            )
    except (KeyError, StopIteration, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RecoveryError(
            "The supplied LRV does not contain a readable data stream tagged gpmd. "
            "Confirm that it is the intact proxy matching the damaged recording."
        ) from exc

    if duration <= 0:
        raise RecoveryError("The LRV gpmd telemetry track has an invalid duration.")

    # Read the raw GPMF payload once so the summary can say what classes of
    # sensor data are actually present. Absence of GPS keys is not an error:
    # GPS may have been disabled or never obtained a fix.
    payload = run_command(
        [
            ffmpeg,
            "-v", "error",
            "-i", str(lrv),
            "-map", f"0:{stream_index}",
            "-c", "copy",
            "-f", "data",
            "pipe:1",
        ],
        capture_stdout=True,
        label="reading GPMF telemetry from the matching LRV",
    ).stdout
    known_keys = (b"GPS5", b"GPS9", b"GPSU", b"GPSF", b"GPSP", b"ACCL", b"GYRO", b"GRAV", b"CORI")
    keys = [key.decode("ascii") for key in known_keys if key in payload]
    if not payload:
        raise RecoveryError("The LRV gpmd track is present but contains no telemetry packets.")

    return TelemetryInfo(
        path=lrv,
        stream_index=stream_index,
        codec_name=codec_name,
        start_time=start_time,
        duration=duration,
        handler_name=handler_name,
        keys=keys,
        creation_time=str(creation_time) if creation_time is not None else None,
    )


def extract_parameter_sets(ffmpeg: str, reference: Path) -> tuple[bytes, bytes, bytes]:
    result = run_command(
        [
            ffmpeg,
            "-v", "error",
            "-i", str(reference),
            "-map", "0:v:0",
            "-frames:v", "1",
            "-c:v", "copy",
            "-bsf:v", "hevc_mp4toannexb",
            "-f", "hevc",
            "pipe:1",
        ],
        capture_stdout=True,
        label="extracting HEVC parameter sets from the healthy reference",
    )
    found: dict[int, bytes] = {}
    for nal in split_annex_b(result.stdout):
        kind = nal_type(nal)
        if kind in (32, 33, 34) and kind not in found:
            found[kind] = nal
    missing = [kind for kind in (32, 33, 34) if kind not in found]
    if missing:
        raise RecoveryError(
            "Could not extract complete HEVC VPS/SPS/PPS data from the healthy "
            f"reference (missing NAL type(s): {missing})."
        )
    return found[32], found[33], found[34]


def validate_mp4_hevc_sample(mm: mmap.mmap, start: int, size: int) -> tuple[list[tuple[int, int]], list[int]] | None:
    """Validate an MP4 length-prefixed HEVC sample without copying its payload."""
    end = start + size
    cursor = start
    ranges: list[tuple[int, int]] = []
    types: list[int] = []

    while cursor < end:
        if cursor + 4 > end:
            return None
        nal_size = struct.unpack_from(">I", mm, cursor)[0]
        cursor += 4
        if nal_size < 2 or cursor + nal_size > end:
            return None
        header = mm[cursor:cursor + 2]
        kind = nal_type(header)
        if kind is None:
            return None
        ranges.append((cursor, nal_size))
        types.append(kind)
        cursor += nal_size

    # Every video sample must contain at least one VCL NAL (types 0-31).
    if cursor != end or not types or not any(kind <= 31 for kind in types):
        return None
    return ranges, types


def write_sample_as_annex_b(mm: mmap.mmap, ranges: list[tuple[int, int]], out: BinaryIO) -> None:
    for start, size in ranges:
        out.write(START_CODE)
        out.write(mm[start:start + size])


def recover_video(
    corrupt: Path,
    destination: Path,
    parameter_sets: tuple[bytes, bytes, bytes],
    *,
    initial_frame_ticks: int,
) -> VideoStats:
    counts = {1: 0, 2: 0, 3: 0}
    tick_counts: Counter[int] = Counter()
    rejected = 0
    samples = 0
    payload_bytes = 0
    duration_ticks = 0
    skipped_descriptors = 0
    pre_key_ticks = 0
    started = False

    with corrupt.open("rb") as source, destination.open("wb") as out:
        mm = mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            for item in parameter_sets:
                out.write(START_CODE)
                out.write(item)

            position = 0
            limit = len(mm)
            while position <= limit - 16:
                candidate = mm.find(VIDEO_PREFIX, position)
                if candidate < 0 or candidate + 16 > limit:
                    break

                descriptor_type = mm[candidate + 3]
                if descriptor_type not in VIDEO_TYPES:
                    position = candidate + 1
                    continue

                payload_size, frame_ticks = struct.unpack_from(">II", mm, candidate + 4)
                reserved = mm[candidate + 12:candidate + 16]
                payload_start = candidate + 16
                payload_end = payload_start + payload_size

                if (
                    reserved != ZERO4
                    or not MIN_VIDEO_PAYLOAD <= payload_size <= MAX_VIDEO_PAYLOAD
                    or not MIN_VIDEO_TICKS <= frame_ticks <= MAX_VIDEO_TICKS
                    or payload_end > limit
                ):
                    rejected += 1
                    position = candidate + 1
                    continue

                parsed = validate_mp4_hevc_sample(mm, payload_start, payload_size)
                if parsed is None:
                    rejected += 1
                    position = candidate + 1
                    continue
                ranges, types = parsed

                # GP 00 01 was proven to be the normal random-access descriptor.
                if descriptor_type == 1 and not any(16 <= kind <= 23 for kind in types):
                    rejected += 1
                    position = candidate + 1
                    continue

                tick_counts[frame_ticks] += 1

                if not started:
                    if descriptor_type != 1:
                        skipped_descriptors += 1
                        pre_key_ticks += frame_ticks
                        position = payload_end
                        continue
                    started = True

                write_sample_as_annex_b(mm, ranges, out)
                samples += 1
                counts[descriptor_type] += 1
                payload_bytes += payload_size
                duration_ticks += frame_ticks
                position = payload_end
        finally:
            mm.close()

    if not tick_counts:
        raise RecoveryError("No structurally valid GP 00 01/02/03 video descriptors were found.")
    if not started or samples == 0 or counts[1] == 0:
        raise RecoveryError("No valid GP 00 01 random-access frame was found; video cannot start safely.")
    if destination.stat().st_size < 1_024:
        raise RecoveryError("Recovered raw HEVC output is implausibly small.")

    return VideoStats(
        samples=samples,
        payload_bytes=payload_bytes,
        duration_ticks=duration_ticks,
        skipped_ticks=initial_frame_ticks + pre_key_ticks,
        skipped_descriptors=skipped_descriptors,
        initial_frame_ticks=initial_frame_ticks,
        rejected=rejected,
        counts=counts,
        tick_counts=dict(tick_counts),
    )


def validate_descriptor_timing(stats: VideoStats, video_format: VideoFormat) -> None:
    """Reject a damaged file whose GP frame cadence mismatches the reference."""
    expected = video_format.expected_frame_ticks
    lower = expected.numerator // expected.denominator
    upper = -(-expected.numerator // expected.denominator)
    allowed_min = max(MIN_VIDEO_TICKS, lower)
    allowed_max = min(MAX_VIDEO_TICKS, upper)

    total = sum(stats.tick_counts.values())
    outliers = sum(
        count
        for ticks, count in stats.tick_counts.items()
        if not allowed_min <= ticks <= allowed_max
    )
    # A few unusual descriptors can be false positives or discontinuities, but
    # a different recording mode will cause essentially every frame to disagree.
    tolerance = max(2, total // 1_000)
    if outliers > tolerance:
        common = ", ".join(
            f"{ticks} ticks x {count:,}"
            for ticks, count in sorted(
                stats.tick_counts.items(),
                key=lambda item: (-item[1], item[0]),
            )[:4]
        )
        raise RecoveryError(
            "Damaged video descriptor timing does not match good.MP4. "
            f"Expected about {float(expected):.6f} ticks/frame for "
            f"{video_format.rate_text} fps, but observed {common}. Use a healthy "
            "reference recorded in the same mode."
        )


def make_adts_header(payload_size: int) -> bytes:
    frame_length = payload_size + 7
    if frame_length > 0x1FFF:
        raise RecoveryError(f"AAC packet is too large for ADTS: {payload_size} bytes")
    return bytes(
        [
            0xFF,
            0xF1,
            (AAC_PROFILE << 6) | (AAC_FREQUENCY_INDEX << 2) | (AAC_CHANNEL_CONFIG >> 2),
            ((AAC_CHANNEL_CONFIG & 3) << 6) | (frame_length >> 11),
            (frame_length >> 3) & 0xFF,
            ((frame_length & 7) << 5) | 0x1F,
            0xFC,
        ]
    )


def recover_trimmed_audio(corrupt: Path, destination: Path, trim_packets: int) -> AudioStats:
    found = 0
    written = 0
    payload_bytes = 0
    rejected = 0

    with corrupt.open("rb") as source, destination.open("wb") as out:
        mm = mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            position = 0
            limit = len(mm)
            while position <= limit - 16:
                candidate = mm.find(AUDIO_MAGIC, position)
                if candidate < 0 or candidate + 16 > limit:
                    break
                payload_size, sample_count = struct.unpack_from(">II", mm, candidate + 4)
                reserved = mm[candidate + 12:candidate + 16]
                payload_start = candidate + 16
                payload_end = payload_start + payload_size
                if (
                    reserved != ZERO4
                    or sample_count != AAC_SAMPLES_PER_FRAME
                    or not MIN_AUDIO_PAYLOAD <= payload_size <= MAX_AUDIO_PAYLOAD
                    or payload_end > limit
                ):
                    rejected += 1
                    position = candidate + 1
                    continue

                found += 1
                if found > trim_packets:
                    out.write(make_adts_header(payload_size))
                    out.write(mm[payload_start:payload_end])
                    written += 1
                    payload_bytes += payload_size
                position = payload_end
        finally:
            mm.close()

    if found == 0:
        raise RecoveryError("No structurally valid GP 04 00 AAC descriptors were found.")
    if found <= trim_packets or written == 0:
        raise RecoveryError(
            f"Audio contains only {found} valid AAC packets, but synchronization "
            f"requires removing {trim_packets}."
        )
    if destination.stat().st_size < 100:
        raise RecoveryError("Recovered AAC output is implausibly small.")
    return AudioStats(found, written, payload_bytes, rejected)


def validate_aac(ffprobe: str, audio: Path) -> None:
    result = run_command(
        [
            ffprobe,
            "-v", "error",
            "-show_entries", "stream=codec_name,sample_rate,channels",
            "-of", "json",
            str(audio),
        ],
        capture_stdout=True,
        label="validating recovered AAC",
    )
    try:
        stream = json.loads(result.stdout)["streams"][0]
        codec = stream["codec_name"]
        rate = int(stream["sample_rate"])
        channels = int(stream["channels"])
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RecoveryError("ffprobe could not identify the recovered AAC stream.") from exc
    if (codec, rate, channels) != ("aac", AAC_SAMPLE_RATE, 2):
        raise RecoveryError(
            "Recovered audio format is unexpected: "
            f"codec={codec}, sample_rate={rate}, channels={channels}."
        )


def decode_validate_hevc(ffmpeg: str, raw_hevc: Path) -> None:
    result = subprocess.run(
        [
            ffmpeg,
            "-v", "error",
            "-i", str(raw_hevc),
            "-map", "0:v:0",
            "-f", "null",
            "-",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,
    )
    errors = result.stderr.decode("utf-8", "replace").strip()
    if result.returncode != 0 or errors:
        excerpt = "\n".join(errors.splitlines()[:20]) or "FFmpeg returned a nonzero status."
        raise RecoveryError(
            "Recovered HEVC failed the full decode validation. The final MP4 was "
            f"not created. First errors:\n{excerpt}"
        )


def wrap_video(
    ffmpeg: str,
    raw_hevc: Path,
    video_mp4: Path,
    video_format: VideoFormat,
) -> None:
    run_command(
        [
            ffmpeg,
            "-v", "error",
            "-f", "hevc",
            "-framerate", video_format.rate_text,
            "-i", str(raw_hevc),
            "-map", "0:v:0",
            "-c:v", "copy",
            # Raw HEVC timestamps can accumulate a rounded microsecond frame
            # duration. Generate the constant-rate clock directly from packet
            # index instead. setts expressions use the input time base (TB);
            # the MP4 track uses an exact rational frame-duration timescale.
            "-bsf:v", (
                f"setts=ts=N*{video_format.rate.denominator}"
                f"/({video_format.rate.numerator}*TB)"
                f":duration={video_format.rate.denominator}"
                f"/({video_format.rate.numerator}*TB)"
            ),
            "-video_track_timescale", str(video_format.rate.numerator),
            "-tag:v", "hvc1",
            "-movflags", "+faststart",
            str(video_mp4),
        ],
        label="wrapping recovered HEVC in MP4",
    )


def probe_video_duration(ffprobe: str, video_mp4: Path) -> float:
    result = run_command(
        [
            ffprobe,
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=duration",
            "-of", "json",
            str(video_mp4),
        ],
        capture_stdout=True,
        label="reading the recovered video duration",
    )
    try:
        duration = float(json.loads(result.stdout)["streams"][0]["duration"])
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RecoveryError("Could not determine the recovered video duration.") from exc
    if duration <= 0:
        raise RecoveryError("Recovered video duration is invalid.")
    return duration


def parse_creation_time(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def creation_time_from_mtime(path: Path) -> str:
    captured = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    return captured.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def mux_final(
    ffmpeg: str,
    video_mp4: Path,
    audio_aac: Path,
    destination: Path,
    *,
    telemetry: TelemetryInfo | None = None,
    telemetry_start: float = 0.0,
    output_duration: float | None = None,
    creation_time: str | None = None,
) -> None:
    command = [
        ffmpeg,
        "-v", "error",
        "-i", str(video_mp4),
        "-i", str(audio_aac),
    ]
    if telemetry is not None:
        # The recovered video starts telemetry_start seconds into the original
        # recording. Input seeking rebases the selected LRV telemetry to output
        # time zero while retaining its original per-packet timing.
        command += [
            "-ss", f"{telemetry_start:.9f}",
            "-i", str(telemetry.path),
        ]

    command += [
        "-map", "0:v:0",
        "-map", "1:a:0",
        # HMMT is rebuilt below. Do not auto-import proxy chapters as a
        # separate QuickTime text track with its untrimmed source timeline.
        "-map_chapters", "-1",
    ]
    if telemetry is not None:
        command += ["-map", f"2:{telemetry.stream_index}"]

    command += [
        "-c:v", "copy",
        "-c:a", "copy",
        "-bsf:a", "aac_adtstoasc",
        "-tag:v", "hvc1",
    ]
    if telemetry is not None:
        command += [
            "-c:d", "copy",
            "-copy_unknown",
            "-tag:d:0", "gpmd",
            "-metadata:s:d:0", "handler_name=GoPro MET",
        ]

    if creation_time is not None:
        command += [
            "-metadata", f"creation_time={creation_time}",
            "-metadata:s:v:0", f"creation_time={creation_time}",
            "-metadata:s:a:0", f"creation_time={creation_time}",
        ]
        if telemetry is not None:
            command += ["-metadata:s:d:0", f"creation_time={creation_time}"]

    command += ["-movflags", "+faststart"]
    if telemetry is not None and output_duration is not None:
        # Bound the output to recovered video duration rather than using
        # -shortest, which can stop early on sparse one-packet-per-second data.
        command += ["-t", f"{output_duration:.9f}"]
    else:
        command += ["-shortest"]
    command.append(str(destination))

    run_command(command, label="muxing recovered video, audio, and telemetry")


def validate_final(
    ffprobe: str,
    final_mp4: Path,
    *,
    expected_video_format: VideoFormat,
    expect_telemetry: bool = False,
    expected_creation_time: str | None = None,
) -> dict[str, object]:
    result = run_command(
        [
            ffprobe,
            "-v", "error",
            "-count_packets",
            "-show_entries",
            "stream=index,codec_name,codec_type,codec_tag_string,width,height,r_frame_rate,sample_rate,channels,nb_read_packets:stream_tags=handler_name,creation_time",
            "-show_entries", "format=duration,size:format_tags=creation_time",
            "-of", "json",
            str(final_mp4),
        ],
        capture_stdout=True,
        label="validating the final MP4",
    )
    try:
        report = json.loads(result.stdout)
        streams = report["streams"]
        video = next(item for item in streams if item.get("codec_type") == "video")
        audio = next(item for item in streams if item.get("codec_type") == "audio")
        telemetry = next(
            (
                item
                for item in streams
                if str(item.get("codec_tag_string", "")).lower() == "gpmd"
            ),
            None,
        )
        duration = float(report["format"]["duration"])
        size = int(report["format"]["size"])
        creation_time = report.get("format", {}).get("tags", {}).get("creation_time")
    except (KeyError, StopIteration, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RecoveryError("The final MP4 does not contain readable video and audio streams.") from exc

    if video.get("codec_name") != "hevc" or video.get("codec_tag_string") != "hvc1":
        raise RecoveryError("Final video is not HEVC tagged as hvc1.")
    try:
        actual_rate = Fraction(str(video.get("r_frame_rate", "0/1")))
    except (ValueError, ZeroDivisionError) as exc:
        raise RecoveryError("Final video frame rate is unreadable.") from exc
    if actual_rate != expected_video_format.rate:
        raise RecoveryError(
            f"Final video frame rate is {actual_rate}, expected "
            f"{expected_video_format.rate_text}."
        )
    if (
        int(video.get("width", 0)) != expected_video_format.width
        or int(video.get("height", 0)) != expected_video_format.height
    ):
        raise RecoveryError(
            "Final video dimensions do not match the healthy reference: "
            f"got {video.get('width')}x{video.get('height')}, expected "
            f"{expected_video_format.width}x{expected_video_format.height}."
        )
    if audio.get("codec_name") != "aac" or int(audio.get("sample_rate", 0)) != AAC_SAMPLE_RATE:
        raise RecoveryError("Final audio is not 48 kHz AAC.")
    if expect_telemetry:
        if telemetry is None:
            raise RecoveryError("Final MP4 is missing the requested gpmd telemetry track.")
        try:
            telemetry_packets = int(telemetry.get("nb_read_packets", 0))
        except (TypeError, ValueError) as exc:
            raise RecoveryError("Final gpmd telemetry packet count is invalid.") from exc
        if telemetry_packets <= 0:
            raise RecoveryError("Final gpmd telemetry track contains no packets.")
    if expected_creation_time is not None:
        if creation_time is None:
            raise RecoveryError("Final MP4 is missing the requested creation timestamp.")
        try:
            expected_dt = parse_creation_time(expected_creation_time)
            actual_dt = parse_creation_time(str(creation_time))
        except ValueError as exc:
            raise RecoveryError("Final MP4 creation timestamp is unreadable.") from exc
        if abs((actual_dt - expected_dt).total_seconds()) > 1.0:
            raise RecoveryError(
                "Final MP4 creation timestamp does not match its source: "
                f"got {creation_time}, expected {expected_creation_time}."
            )
    if duration <= 0 or size < 1_024:
        raise RecoveryError("Final MP4 duration or size is invalid.")
    return {
        "video": video,
        "audio": audio,
        "telemetry": telemetry,
        "creation_time": creation_time,
        "duration": duration,
        "size": size,
    }


def human_bytes(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if amount < 1024 or unit == "GiB":
            return f"{amount:.2f} {unit}"
        amount /= 1024
    return f"{value} B"


def recover(
    args: RecoveryRequest,
    *,
    tools: tuple[str, str] | None = None,
    on_stage: Callable[[int, str], None] | None = None,
    on_result: Callable[[dict], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> int:
    """Run one job; callbacks carry data separately from the CLI's human logs."""
    def stage(index: int, name: str) -> None:
        if on_stage is not None:
            on_stage(index, name)

    published = False
    try:
        ffmpeg, ffprobe = tools if tools is not None else require_tools()
        good, corrupt, output, lrv = validate_paths(
            args.good_mp4,
            args.corrupt_mp4,
            args.output_mp4,
            args.lrv,
        )
        telemetry = inspect_lrv_telemetry(ffprobe, ffmpeg, lrv) if lrv is not None else None
        if telemetry is not None and telemetry.creation_time is not None:
            creation_time = telemetry.creation_time
            creation_time_source = "matching LRV MP4 metadata"
        else:
            creation_time = creation_time_from_mtime(corrupt)
            creation_time_source = "damaged file modification time"
        try:
            parse_creation_time(creation_time)
        except ValueError as exc:
            raise RecoveryError(
                f"Source creation timestamp is invalid: {creation_time!r}"
            ) from exc
        corrupt_mtime_ns = corrupt.stat().st_mtime_ns

        print("GoPro recovery")
        print("==============")
        print(f"Healthy reference : {good}")
        print(f"Damaged input     : {corrupt}")
        print(f"Telemetry LRV     : {lrv if lrv is not None else 'not supplied'}")
        print(f"Capture timestamp : {creation_time} ({creation_time_source})")
        print(f"Final output      : {output}")
        print()

        stage(1, "reading_reference")
        print("[1/7] Reading HEVC configuration from the healthy reference...")
        video_format = inspect_reference(ffprobe, good)
        original_format = recording_format(corrupt)
        if original_format is not None:
            if (original_format.dimensions is not None and
                    original_format.dimensions != (video_format.width, video_format.height) or
                    original_format.rate is not None and original_format.rate != video_format.rate):
                raise RecoveryError(
                    "Damaged recording metadata does not match the healthy reference. "
                    "Choose a reference with the same resolution and frame rate as the original recording."
                )
            print("      Recording metadata: reference resolution/frame rate agree where available")
        else:
            print("      Recording metadata: unavailable; reference dimensions cannot be independently verified")
        parameter_sets = extract_parameter_sets(ffmpeg, good)
        print(
            f"      Video format  : {video_format.width}x{video_format.height}, "
            f"{video_format.rate_text} fps"
        )
        print(
            f"      Video time base: {video_format.time_base_text}; "
            f"first frame {video_format.first_frame_ticks} ticks"
        )
        print(
            "      VPS/SPS/PPS: "
            + "/".join(str(len(item)) for item in parameter_sets)
            + " bytes"
        )
        if telemetry is not None:
            key_summary = ", ".join(telemetry.keys) if telemetry.keys else "no common sensor keys detected"
            print(
                f"      GPMF telemetry: stream {telemetry.stream_index}, "
                f"{telemetry.duration:.3f} sec"
            )
            print(f"      Sensor keys    : {key_summary}")

        with tempfile.TemporaryDirectory(prefix=".recover-gopro-", dir=output.parent) as temp_name:
            temp = Path(temp_name)
            raw_hevc = temp / "recovered.hevc"
            trimmed_aac = temp / "recovered-trimmed.aac"
            video_mp4 = temp / "recovered-video.mp4"
            staged_final = temp / "recovered-final.mp4"

            stage(2, "recovering_video")
            print("[2/7] Recovering descriptor-backed HEVC...")
            video_stats = recover_video(
                corrupt,
                raw_hevc,
                parameter_sets,
                initial_frame_ticks=video_format.first_frame_ticks,
            )
            validate_descriptor_timing(video_stats, video_format)
            video_offset = float(video_stats.skipped_ticks * video_format.time_base)
            cadence = ", ".join(
                f"{ticks} ticks x {count:,}"
                for ticks, count in sorted(
                    video_stats.tick_counts.items(),
                    key=lambda item: (-item[1], item[0]),
                )[:3]
            )
            print(f"      Recovered samples : {video_stats.samples:,}")
            print(
                "      GP 00 01/02/03  : "
                f"{video_stats.counts[1]:,}/{video_stats.counts[2]:,}/{video_stats.counts[3]:,}"
            )
            print(f"      Rejected candidates: {video_stats.rejected:,}")
            print(f"      Descriptor cadence: {cadence}")
            print(f"      HEVC payload      : {human_bytes(video_stats.payload_bytes)}")
            print(
                f"      Skipped at start  : {video_stats.skipped_ticks:,} ticks "
                f"({video_offset:.6f} sec)"
            )
            print(
                "      Skip basis        : 1 undescribed initial frame + "
                f"{video_stats.skipped_descriptors:,} dependent descriptor frame(s)"
            )

            # Choose the closest whole AAC access-unit boundary. This avoids the
            # ambiguity of applying a non-frame-aligned -ss while stream-copying.
            exact_audio_frames = video_offset * AAC_SAMPLE_RATE / AAC_SAMPLES_PER_FRAME
            trim_packets = int(exact_audio_frames + 0.5)
            audio_trim = trim_packets * AAC_SAMPLES_PER_FRAME / AAC_SAMPLE_RATE
            residual = audio_trim - video_offset

            stage(3, "recovering_audio")
            print("[3/7] Recovering AAC and applying automatic sync trim...")
            audio_stats = recover_trimmed_audio(corrupt, trimmed_aac, trim_packets)
            validate_aac(ffprobe, trimmed_aac)
            print(f"      AAC packets found : {audio_stats.found_packets:,}")
            print(f"      AAC packets kept  : {audio_stats.written_packets:,}")
            print(f"      Rejected candidates: {audio_stats.rejected:,}")
            print(
                f"      Removed at start  : {trim_packets:,} packets "
                f"({audio_trim:.6f} sec)"
            )
            print(f"      Residual sync error: {residual * 1000:+.3f} ms")

            stage(4, "checking_video")
            print("[4/7] Fully decoding recovered raw HEVC to check for errors...")
            print("      This is the slow validation step; no decode errors are accepted.")
            decode_validate_hevc(ffmpeg, raw_hevc)
            print("      Decode errors     : 0")

            stage(5, "wrapping_video")
            print(
                f"[5/7] Wrapping HEVC at {video_format.rate_text} fps "
                "(stream copy)..."
            )
            wrap_video(ffmpeg, raw_hevc, video_mp4, video_format)
            video_duration = probe_video_duration(ffprobe, video_mp4)

            if telemetry is not None:
                telemetry_end = telemetry.start_time + telemetry.duration
                required_end = video_offset + video_duration
                if video_offset < telemetry.start_time - 0.100:
                    raise RecoveryError(
                        "The LRV gpmd track begins after the recovered video's original start."
                    )
                # GPMF packets are typically about one second long, so allow one
                # packet of end-boundary tolerance while still rejecting a proxy
                # that is clearly too short or unrelated.
                if required_end > telemetry_end + 1.100:
                    raise RecoveryError(
                        "The LRV gpmd track is too short for the recovered video "
                        f"(needs original time through {required_end:.3f} sec; "
                        f"telemetry ends at {telemetry_end:.3f} sec)."
                    )

            stage(6, "muxing_output")
            if telemetry is None:
                print("[6/7] Muxing HEVC + AAC without re-encoding...")
            else:
                print("[6/7] Muxing HEVC + AAC + time-aligned gpmd telemetry...")
            mux_final(
                ffmpeg,
                video_mp4,
                trimmed_aac,
                staged_final,
                telemetry=telemetry,
                telemetry_start=video_offset,
                output_duration=video_duration,
                creation_time=creation_time,
            )

            # HMMT is separate from timed gpmd. Never borrow reference tags.
            source_tags = hilights(corrupt)
            tag_source = 'damaged MP4'
            if source_tags is None and lrv is not None:
                source_tags = hilights(lrv)
                tag_source = 'matching LRV'
            if source_tags is not None:
                kept_tags = trim_hilights(source_tags,
                    video_stats.skipped_ticks * video_format.time_base, Fraction(str(video_duration)))
                try:
                    write_hilights(staged_final, kept_tags)
                except ValueError as exc:
                    raise RecoveryError(str(exc)) from exc
                print(f"      HiLight tags: {len(kept_tags)} retained from {tag_source}")
            else:
                print('      HiLight tags: no supported source metadata available')

            stage(7, "validating_output")
            print("[7/7] Validating video, audio, telemetry, and container...")
            report = validate_final(
                ffprobe,
                staged_final,
                expected_video_format=video_format,
                expect_telemetry=telemetry is not None,
                expected_creation_time=creation_time,
            )

            # Prepare all metadata before making the validated file visible.
            output_stat = staged_final.stat()
            os.utime(staged_final, ns=(output_stat.st_atime_ns, corrupt_mtime_ns))
            result = {
                "output": str(output),
                "duration_seconds": video_duration,
                "container_duration_seconds": float(report["duration"]),
                "size_bytes": int(report["size"]),
                "skipped_seconds": video_offset,
                "frame_rate": video_format.rate_text,
                "width": video_format.width,
                "height": video_format.height,
                "telemetry_included": report["telemetry"] is not None,
            }
            # link() atomically refuses existing files, including late symlinks.
            # The private staging directory is on the output filesystem. Do not
            # fall back to copying or replacing on filesystems without links.
            # Defer cancellation across the syscall + commit flag so a pending
            # signal cannot misclassify an already-published result as absent.
            previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
            try:
                try:
                    os.link(staged_final, output)
                except FileExistsError as exc:
                    raise RecoveryError(f"Output already exists; refusing to overwrite it: {output}") from exc
                published = True
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)

        video = report["video"]
        audio = report["audio"]
        print()
        print("Recovery complete")
        print("=================")
        print(f"Output          : {output}")
        print(
            f"Video           : HEVC/hvc1, {video.get('width')}x{video.get('height')}, "
            f"{video.get('r_frame_rate')} fps"
        )
        print(
            f"Audio           : AAC, {audio.get('sample_rate')} Hz, "
            f"{audio.get('channels')} channels"
        )
        print(f"Duration        : {report['duration']:.3f} sec")
        print(f"File size       : {human_bytes(int(report['size']))}")
        print(f"Creation time   : {report['creation_time']}")
        print("File modified   : preserved from damaged input")
        print("Encoding        : none (video and audio were stream-copied)")
        if report["telemetry"] is None:
            print("Telemetry       : not requested")
        else:
            packet_count = report["telemetry"].get("nb_read_packets", "unknown")
            key_summary = ", ".join(telemetry.keys) if telemetry is not None and telemetry.keys else "GPMF"
            print(f"Telemetry       : gpmd, {packet_count} packets ({key_summary})")
        print("Apple flags     : hvc1 + faststart")
    except (RecoveryError, OSError, KeyboardInterrupt) as exc:
        if not published:
            if isinstance(exc, KeyboardInterrupt):
                eprint("\nRecovery cancelled. No final output was published.")
                return 130
            if on_error is not None:
                on_error(str(exc))
            eprint()
            eprint(f"ERROR: {exc}")
            eprint("No final output was published.")
            return 1
        eprint(f"\nValidated output was published and retained: {output}")
        eprint(f"Warning after publication: {str(exc) or 'interrupted'}")

    if on_result is not None:
        on_result(result)
    return 0


def main() -> int:
    args = parse_arguments()
    return recover(RecoveryRequest(args.good_mp4, args.corrupt_mp4, args.output_mp4, args.lrv))


if __name__ == "__main__":
    raise SystemExit(main())
