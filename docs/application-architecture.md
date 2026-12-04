# Application architecture

The CLI, macOS app and local web app share the Python recovery engine. Tauri
provides the native shell without bundling a browser; Python runs out of process
so recovery and FFmpeg work do not block the interface.

```text
Shared HTML/JS UI (apps/ui)
  ├─ Native adapter → Tauri host → bundled Python worker ─┐
  └─ Web adapter → local Python server → Python worker ──┤
                                                        ↓
CLI ───────────────────────────────────────────→ gopro_video_repair.recovery
                                                        ↓
                                                 FFmpeg / ffprobe
```

The desktop app has no HTTP server or upload step. The web app uploads copies
to its loopback server, which owns the queue and download storage.

## Code map

| Area | Entry points / responsibility |
| --- | --- |
| Engine | `src/gopro_video_repair/recovery.py`: scanning, timing, validation and CLI |
| Worker | `src/gopro_video_repair/worker.py`: one structured request, progress events, cancellation |
| Shared UI | `apps/ui/app.js` initializes; `workspace.mjs` controls one/many clips; `workspace-model.mjs` validates selection/pairing |
| Platform adapters | `adapter.mjs`, `local-adapter.js`, `web-adapter.mjs`, `batch-web.mjs` |
| Desktop host | `apps/desktop/src-tauri/src/`: native file access, queue and process supervision |
| Web service | `apps/server/server.py`, `supervise.py`: HTTP/storage and worker supervision |
| Reporting | Python package `reporting.py`/`usage.py`, native reporting/analytics modules; shared catalogs in package `resources/` |

One workspace handles one or multiple clips. `recovery-progress.mjs` renders the
same seven stages in both cases; logs are not parsed into progress. Errors have
short summaries and separate technical details. `legacy-workspace.mjs` imports
older saved single-job identities without resubmitting under a new ID.

## Worker protocol v1

One worker reads one UTF-8 JSON request from stdin, ending at EOF:

```json
{"version":1,"job_id":"example","reference":"/selected/good.MP4","damaged":"/selected/GX000001.MP4","output":"/selected/result.MP4","lrv":null}
```

Requests reject unknown fields, unsupported versions and bodies over 64 KiB.
Only the trusted host supplies paths. FFmpeg/ffprobe are explicit worker CLI
arguments, not request fields. Stdout contains JSON Lines; stderr is human diagnostics.

| Event | Meaning |
| --- | --- |
| `started` | Worker/tool paths for local diagnostics; web responses omit paths |
| `stage` | Known stage code, index and total (7) |
| `completed` | Output, video/container durations, bytes, skipped start, frame rate, dimensions and telemetry status |
| `failed` | Coarse code and actionable message |
| `cancelled` | Cancellation observed |

Every event includes `version`, `job_id` and `event`. Exit codes are 0 for success,
1 for recovery/internal failure, 2 for invalid request/configuration and 130 for
cancellation. Missing terminal output is not success. Hosts add bounded
`diagnostic` events and a `settled` event after exit, cleanup and slot release.
Video duration differs from container duration when whole telemetry packets extend
past the picture interval; the UI displays video duration.

## Host invariants

- Inputs are read only. Results publish only after validation and successful
  worker exit; publication refuses an existing destination. Native work uses a
  private directory on the output filesystem.
- One worker runs per app/server instance. Queues have at most 32 clips; ordinary
  clip failures continue, while cleanup/storage failures can halt progression.
- Worker and FFmpeg children share a process group. Cancellation sends SIGINT;
  supervisors enforce a five-second deadline, then kill/reap unresponsive work.
  Quit waits for cleanup. Forced termination/power loss can leave temporary files.
- Native dialogs and actual drop grants authorize role-bound opaque handles.
  The UI cannot invent filesystem access or executable paths. Native drop coordinates
  are normalized to CSS coordinates; inputs lock during recovery.
- Native queue history lasts for the app session. Web state persists in SQLite;
  browser disconnects do not stop work. Restart interrupts unfinished jobs rather
  than resuming them. See [API state/cleanup contracts](api.md).
- Browser recovery uses same-origin opaque upload/job IDs, never arbitrary server
  paths. Requests are saved before admission and retried with the original key
  after an uncertain response. Native reset keeps outputs; web reset confirms
  deletion of server copies before clearing the workspace.

## Packaging and settings

The Apple Silicon/macOS 27+ app includes pinned Python and a native shared LGPL
FFmpeg/ffprobe build. No x265 encoder ships in the runtime. Relative aliases are
preserved before signing to avoid duplicate executables/libraries. Lockfiles and
build manifests record dependencies and engine/worker hashes. See
[build/package checks](development.md#macos-app) and [distribution notices](release-licensing.md).

Language and appearance are local preferences, separate from recovery state.
Appearance restores before paint and follows live system changes in System mode.
Settings also contains licenses, independent reporting toggles and web storage
cleanup. Optional [reporting](sentry.md) is isolated from recovery outcomes.

Development builds use ad hoc signing. Distribution builds use Developer ID
signing and Apple notarization. Validation covers Apple Silicon on macOS 27+.
See [development and distribution checks](development.md#macos-app).

GitHub issues hold the roadmap and PRs hold test evidence; this document describes
current interfaces, not development history.
