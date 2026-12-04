# Command-line recovery

Use Python 3.15 (the tested version) and FFmpeg 8 with ffprobe and the `setts`
bitstream filter. The recovery engine uses Python's standard library. Tests additionally
need FFmpeg's `libx265` encoder and `lavfi` inputs.

On macOS with Homebrew, install the versioned tools and put them on PATH:

```sh
brew install python@3.15 ffmpeg@8
export PATH="$(brew --prefix python@3.15)/libexec/bin:$(brew --prefix ffmpeg@8)/bin:$PATH"
```

On Linux, check your distribution's Python and FFmpeg versions before using
them, or use the [Docker CLI](docker.md) for the pinned runtime.

```sh
python3 --version
ffmpeg -version
ffprobe -version
ffmpeg -hide_banner -bsfs
```

Run the examples from the repository root. Work on copies and retain originals.
Choose a healthy reference from the same camera and recording mode: resolution,
frame rate, codec and bit depth must match. Its decoder configuration and timing
are used; its pictures are not inserted into the result.

When intact GoPro recording metadata survives in the damaged file, its resolution
and frame rate are checked independently against the reference. Truncation often
removes that metadata. In that case, packet timing and full decode checks still
run, but a decodable result does not prove the reference has matching resolution,
bit depth or other encoding settings. Matching frame rate alone is insufficient.

## One video

From a source checkout, install once in a virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
source .venv/bin/activate
```

```sh
python3 -m gopro_video_repair good.MP4 GX000001.MP4 GX000001-fixed.MP4
```

Add `--lrv GL000001.LRV` to include telemetry from that exact recording. The
single-file command does not search for LRVs. An invalid supplied LRV fails the
recovery; omitting it recovers picture and sound only. Existing outputs are never
replaced. Read the summary and check playback, sound and synchronization.

## Batch

Put the reference at `VIDEO_DIRECTORY/good.MP4`, then pass explicit damaged names:

```sh
bash tools/recover_gopro_batch.sh /path/to/footage GX000001.MP4 GX000002.MP4
```

Names must be case-sensitive `GX` plus six digits and `.MP4`. Outputs are named
`GX000001-fixed.MP4` beside the inputs. To use an existing writable output folder:

```sh
bash tools/recover_gopro_batch.sh --output-dir /path/to/recovered /path/to/footage GX000001.MP4
```

Each clip independently uses its matching `GL000001.LRV` if present. Missing LRVs
are allowed, including in mixed batches. All clips must match the reference mode.
Missing/unreadable inputs, unreadable proxies, duplicate/invalid names and existing
outputs fail preflight. Once running, individual recovery failures do not stop
later clips. Failure or interruption returns a nonzero exit status.

## Supported inputs

The current engine supports descriptor-backed, constant-frame-rate HEVC with
AAC-LC, 48 kHz stereo audio. It is not an H.264 repair tool or a guarantee for
every GoPro model/mode. Truncating an ordinary MP4 does not create this layout.

| Scanner constraint | Supported value |
| --- | --- |
| Packet descriptors | Valid 16-byte GP descriptors and intact payloads |
| HEVC packet types | `GP 00 01/02/03`; payloads 50–5,000,000 bytes |
| Video frame duration | 1–5,000 reference time-base ticks, consistent with reference frame rate |
| AAC packets | `GP 04 00`; payloads 100–2,000 bytes, 1,024 samples per packet |
| Recovery start | First usable `GP 00 01` random-access frame |

The layout assumes one initial video frame without a descriptor. Its duration
is included in the printed start offset, along with skipped dependent frames.
Audio is trimmed to the nearest whole AAC packet; the summary reports residual
rounding. Invalid recovered HEVC fails the full decode check before publication.
Missing or overwritten payloads cannot be reconstructed.

Telemetry comes from the matching LRV, not from scanning the damaged MP4. The
utility checks the telemetry track but cannot prove you chose the correct proxy.
Whole-packet telemetry trimming can make container duration exceed video duration.
GPS may be absent even when other telemetry is present.

HiLight tags are preserved from supported `HMMT` container metadata in the damaged
MP4, falling back to the matching LRV. Tags before or after the recovered interval
are removed; retained times are rebased and rounded to milliseconds. Reference
tags are never copied. LRV tags use the proxy's recorded timeline, which can differ
slightly from the original MP4 (33 ms in the verified pair). Missing metadata cannot
be reconstructed, and other tag layouts are not supported. Quik may display tags
differently across platforms.

Creation time comes from the LRV when available, otherwise the damaged file's
modification time. Output modification time follows the damaged input; copied
file timestamps are not necessarily capture times.

## Disk space and cleanup

Allow roughly three times the damaged clip size in additional free space on the
output filesystem, with margin. Raw streams, an intermediate MP4 and the staged
result coexist. This is an estimate, not a reservation or upper bound.

Publication atomically refuses existing destinations, including files created
while recovery runs. The output filesystem must support hard links (for example,
APFS or ext4); unsupported filesystems fail without publishing. Use a compatible
output disk, then copy the completed MP4 elsewhere if needed. Once published,
the validated output is retained even if completion logging or cancellation occurs
afterward; recovery reports success. Timestamp preparation happens before publication.

Normal success/failure removes temporary work. Abrupt termination can leave
`.recover-gopro-*` directories; remove them only after confirming no recovery
uses them. Read the [warranty disclaimer](../README.md) before use.

## Make truncated test copies

```sh
python3 tools/truncate_gopro.py --output-dir /path/to/truncated /path/to/GoPro/GX*.MP4
```

This copies exactly the first **4,294,967,295 bytes** into new files, retaining
names in the output directory. Sources must be larger; existing destinations
are refused and originals stay unchanged. Without `--output-dir`, copies are
named `GX000001-truncated.MP4` beside the originals. Budget about 4 GiB per copy.
Truncation simulates a cut-off transfer, but does not guarantee a repairable file.
