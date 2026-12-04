# GoPro Video Repair

## BLUF

Repair an unplayable GoPro MP4 by rebuilding its index and timing, preserving
the original quality of surviving footage. You need a healthy reference recorded
with matching settings. Missing footage cannot be recreated.

**Web app (Docker)** — with Docker installed, run from this checkout:

```sh
docker compose up --build -d
```

Open **http://127.0.0.1:8080/** and select your files.

**Command line** — with Python 3.15 and FFmpeg/ffprobe installed:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -m gopro_video_repair good.MP4 damaged.MP4 repaired.MP4
```

`good.MP4` is the healthy reference. Add `--lrv matching.LRV` to the recovery
command to include available GPS/motion metadata. See [CLI setup](docs/recovery.md)
for batch recovery and installation details.

## Who is this for?

You have a corrupt GoPro video after:

- **An unexpected shutdown while recording.** The camera stopped before it could
  finish writing the MP4's index, leaving the file unplayable. The accompanying
  `.LRV` (low-resolution video preview) may still work, but has much lower quality.
- **An incomplete import or transfer.** Your copy contains only the beginning of
  the recording. Users have reported [macOS Image Capture imports cutting files
  off around 4.29 GB](https://www.reddit.com/r/gopro/comments/15sxqes/hero_11_usb_transfer_to_mac_can_it_be_done/).
  File-system limits can also prevent a complete copy: [FAT32's single-file
  limit is about 4.29 GB](https://learn.microsoft.com/en-us/windows/win32/fileio/filesystem-functionality-comparison/).

Available **HiLight tags** are preserved from the damaged MP4 or matching LRV.
An intact matching LRV is optional for video repair and can restore **GPS and
motion metadata** when present.

## What you need—and what cannot be recovered

<a id="supported-inputs-and-limits"></a>

- **A healthy reference clip is required.** It must use the same recording
  settings as the damaged video, including resolution, frame rate, codec and bit
  depth. The tool uses it to reconstruct the missing configuration and index.
- **Missing video data cannot be recreated.** If an 8 GB recording was truncated
  to 4.29 GB, the discarded portion is lost from that copy. Usable footage in the
  retained portion can be repaired at full resolution. If the original is still
  intact on the card, copy it again with a card reader first.
- **The recording layout must be supported.** This tool handles a specific GoPro
  HEVC/AAC layout; it does not repair every corrupt MP4. See
  [supported inputs](docs/recovery.md#supported-inputs).

> **Use at your own risk.** This software is provided “as is,” without warranty,
> express or implied. To the extent permitted by law, the maintainers accept no
> liability for damages arising from its use, including damage to files or
> systems or loss of data. Keep backups and check recovered footage before
> deleting anything. See the [license’s No Liability clause](LICENSE).

## Choose how to use it

| Option | What you need | Guide |
| --- | --- | --- |
| macOS app | Apple Silicon, macOS 27 or newer; Python and FFmpeg/ffprobe are bundled | [GitHub Releases](https://github.com/njtman/gopro-video-repair/releases) · [Build from source](docs/development.md#macos-app) |
| Web app (Docker) | Docker with Compose; use the app in your browser | [Start the web app](docs/web-service.md) |
| Command line | Python 3.15 and FFmpeg/ffprobe, or Docker | [Python CLI](docs/recovery.md) · [Docker CLI](docs/docker.md) |

The macOS release workflow produces a signed and notarized ZIP.
The Docker options include Python and FFmpeg/ffprobe.

Allow roughly three times the damaged file size in additional working space;
actual needs vary.

## How it works

The Python engine reads surviving GoPro packet descriptors, extracts HEVC video
and AAC audio, and uses FFmpeg to write a new MP4. Recovery starts at the first
usable keyframe, so some footage at the beginning may be skipped. Existing output
files are refused and original inputs are read only.

The macOS and web apps share one HTML/JavaScript interface and Python worker.
The macOS app uses Tauri with a bundled runtime. The web app packages the UI,
Python server and worker in one Docker container. Both support one or multiple
videos, progress, cancellation and per-video results. The CLI calls the same
recovery engine.

Your footage stays on your machine. Optional crash reports and aggregate usage
counts go to Sentry only when configured and enabled; these exclude footage,
filenames, paths and recovery logs. Change either choice in **Settings**.
See [reporting and privacy](docs/sentry.md).

## License

Application code and original assets use [PolyForm Noncommercial 1.0.0](LICENSE).
Personal noncommercial use is free; the license also permits its listed
institutional uses. Commercial use outside those permissions, or building a
commercial product from this code, requires separate written permission. See
[commercial licensing](docs/commercial-licensing.md).

Third-party components retain their own licenses. Selected build-support files
use [MIT terms](BUILD-LICENSE). **Settings → Licenses & acknowledgments** shows
the application and dependency notices.

## For contributors

- [Contributor setup and local checks](.github/CONTRIBUTING.md)
- [Builds, tests and CI](docs/development.md)
- [Architecture and worker protocol](docs/application-architecture.md)
- [Local HTTP API](docs/api.md)
- [Translations](docs/localization.md)
- [Distribution notices and source materials](docs/release-licensing.md)

Track work in [GitHub issues](https://github.com/njtman/gopro-video-repair/issues).
