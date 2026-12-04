# Working in this repository

## Boundaries

- `src/gopro_video_repair/` owns recovery, media metadata and reporting support.
  Its `worker.py` exposes the versioned JSON request/event protocol.
- `apps/ui/` is shared by web and macOS. Keep platform access in the adapters;
  do not add separate single-video and batch recovery implementations.
- `apps/server/` owns web uploads, job execution and storage cleanup. The Tauri
  host in `apps/desktop/src-tauri/` owns native file grants and worker supervision.
- Docker serves the web UI and backend together. Desktop packaging bundles
  Python and FFmpeg. See [architecture](docs/application-architecture.md).

## Checks

Use Python 3.15 and Node 22.13+. `make setup` installs the editable Python package
and dev tools into `.venv`; Make uses that interpreter by default.
Run `make check` for lint and fast UI/adapter
tests, and `make test` for Python and Chromium integration. Fixture tests need
FFmpeg/ffprobe with libx265. Setup, platform checks and packaging commands are
authoritative in [CONTRIBUTING.md](.github/CONTRIBUTING.md), `make help` and
[development](docs/development.md).

Run the checks relevant to the changed boundary. Add tests for demonstrated
failures and file-safety risks; avoid tests that merely restate implementation.
Chromium's simulated Tauri bridge does not validate the packaged macOS WebView.
Current desktop support is Apple Silicon/macOS 27+. Do not enable paused GitHub
workflows as a side effect of a change.

## File safety and changes

- Never edit original footage or overwrite an existing recovery destination.
  Preserve timing, full decode validation, cancellation cleanup and atomic output
  publication. Modify only private staged output before publication.
- Keep footage, LRVs, GPS, diagnostic dumps and credentials outside the checkout
  and out of issues/PRs. Use synthetic fixtures. Reporting stays consent-controlled.
- Use a focused branch; for concurrent work use
  `git worktree add ../NAME -b BRANCH origin/main`.
  Each worktree needs its own desktop build directory.
  Inspect the current diff and preserve unrelated work.
- Keep runtime pins, lockfiles, required notices and third-party source materials.
  `apps/ui/sentry-sdk.js` is generated runtime input, not disposable build output.
  Keep broad formatting changes separate from behavior fixes.
- Track plans and validation in GitHub issues/PRs, not extra audit diaries. Keep
  human-facing guidance concise. Follow [contribution permissions](docs/commercial-licensing.md).
