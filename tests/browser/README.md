# Browser tests

These tests launch isolated Chromium contexts and temporary local servers using
synthetic footage. They do not use personal browser profiles or media.

Requires Node 22+, Python 3.15, and FFmpeg/ffprobe with libx265 for fixtures:

```sh
cd tests/browser
npm ci
npx playwright install --with-deps chromium
npm test
```

Or use installed Chrome: `GOPRO_BROWSER_CHANNEL=chrome npm test`.
`npm test` runs Node's test runner serially with the pinned Playwright dependency.

| Variable | Override |
| --- | --- |
| `GOPRO_BROWSER_ROOT` | Application checkout; defaults to this repository |
| `GOPRO_TEST_PYTHON` | Python executable; defaults to `python3` |
| `GOPRO_TEST_FFMPEG`, `GOPRO_TEST_FFPROBE` | Fixture tool paths/commands |
| `GOPRO_BROWSER_CHANNEL` | Installed browser channel |

Coverage includes real upload/recovery/download with optional LRV, exact media
validation, one/many clip transitions, chooser/drop routing, failure/cancel/retry,
refresh/reconnect/restart, cleanup/storage, consent/settings and localization.
Test names are the detailed inventory; avoid duplicating it here.

`server_runner.py` can select `controlled_worker.py` for deterministic lifecycle
checks. It never publishes media and is not selectable through the production
API/CLI. Real-recovery cases use the actual engine. A synthetic Tauri bridge tests
native-mode rendering without uploads; it does not replace Rust, WKWebView or
packaged-app checks. See [development](../../docs/development.md).
