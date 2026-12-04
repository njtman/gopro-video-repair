# Run the web app with Docker

Use a browser on the same machine as the server. This is a single-operator,
loopback-only app for macOS/Linux, without authentication or remote access.
The UI and API run together in one service.

## Start with Docker Compose

Install Docker with Compose (Docker Desktop on macOS), then run from the checkout:

```sh
docker compose up --build -d
```

Open **http://127.0.0.1:8080/**. Python, FFmpeg and the UI are included; nothing
else needs installing on the host. Linux amd64 and arm64 are supported.
The container runs as a non-root user and publishes only on localhost.

For a different port or storage budget, copy `compose.env.example` to `.env`,
edit it and rerun the command. Optional reporting configuration lives there too;
reporting still requires consent in the app. No DSNs are embedded in the image.

```sh
docker compose logs -f web       # inspect server output
docker compose down              # stop; retain data
docker compose up --build -d     # rebuild after updating the checkout
```

The named `recovery-data` volume retains uploads, results and settings across
container replacement. **`docker compose down --volumes` permanently deletes
that data.** Download wanted results first. Docker Desktop's available disk space
can be smaller than the host's; the storage budget does not enlarge its disk.

## Run from source (development)

Install [Python 3.15 and FFmpeg/ffprobe](recovery.md), then run from the repository
root. No third-party Python packages are needed unless you configure reporting.

Install the application package in the virtual environment described in the
[CLI setup](recovery.md#one-video), then run:

```sh
python3 -B apps/server/server.py --data-dir "$HOME/GoProVideoRepair-data"
```

The server finds FFmpeg/ffprobe on PATH. To select installed executables explicitly:

```sh
python3 -B apps/server/server.py --data-dir "$HOME/GoProVideoRepair-data" \
  --ffmpeg /absolute/path/to/ffmpeg --ffprobe /absolute/path/to/ffprobe
```

Open **http://127.0.0.1:8080/**. Use `--port 8081` if that port is occupied.
The server creates the data directory with private permissions (0700); an
existing directory must already have those permissions. Use a dedicated folder
outside the checkout. A second server cannot use the same folder concurrently.

Do not open the HTML file directly or expose the service through a proxy, LAN
binding or port forward. Keep the checkout intact: UI, engine, worker, license
and notices are loaded from it. Other local processes can access the service;
loopback and origin checks are not user authentication.

## Recover and download

1. Choose or drop one or more damaged MP4s, a compatible working reference and
   optional matching LRVs. Review each clip's pairing; see [input limits](recovery.md#supported-inputs).
2. Wait for uploads, then choose **Recover video** or **Recover N videos**.
3. Download each successful result before clearing the recovery.

Clips run serially, up to 32 per batch. A failed clip does not stop later clips.
**Cancel current** skips one; **Stop batch** cancels current and pending work.
**Retry unfinished** prepares failed/cancelled/interrupted clips for another
explicit start. A reference can be shared across compatible clips.

There is no browser output-folder picker: results are downloaded. Files upload
to your local server, never to a third-party repair service. Uploads are not
resumable; unfinished files must be selected again after a refresh. Completed
uploads and the current recovery reconnect when you return to the same origin.
Closing the page does not stop server recovery.

**Settings** contains language, appearance, crash reports, usage sharing, storage
and licenses. **Advanced** contains technical errors and bounded recovery logs.
Reporting is off by default and requires both configuration and consent;
see [reporting and privacy](sentry.md).

## Storage and cleanup

| Default | Limit |
| --- | --- |
| Each upload | 20 GiB |
| Storage admission budget | 100 GiB in Compose; 50 GiB from source |
| Retained uploads / jobs | 128 each |
| Active recovery workers | 1 |

The budget is application configuration. Admission also checks actual disk space
and estimates recovery workspace needs. Uploaded files, results and working space all consume the budget; an
upload fitting does not guarantee enough room to recover it.

For Compose, set `GOPRO_MAX_STORAGE_BYTES` in `.env` and recreate the service.
From source, set a larger budget at startup if needed, for example 100 GiB:

```sh
python3 -B apps/server/server.py --data-dir "$HOME/GoProVideoRepair-data" \
  --max-storage-bytes 107374182400
```

`--max-upload-bytes` changes the per-file limit. Neither option reserves physical
disk space. Preserve headroom; unusual expansion or other disk activity can still
cause a job to fail.

- **New recovery** confirms that wanted results are downloaded, then removes
  that recovery's server copies, including earlier retries, and clears the screen.
- **Settings → Clear finished recoveries** removes older finished jobs/results
  and unused uploads. **Clear unused uploads** only removes abandoned copies
  never referenced by an uncleared job.
- Cleanup requires an idle service. Shared inputs needed by another uncleared
  job are retained. Downloaded files and original sources remain untouched.

Temporary recovery work cleans automatically; inputs/results do not expire by
age. Failed cleanup keeps selections/results available for retry. Do not delete
individual files or edit SQLite while the service is running.

## Stop, update or reset

Use `docker compose down`, or **Ctrl+C** in the source server terminal.
It cancels and reaps active recovery;
unfinished work is marked interrupted after restart, not silently resumed.
Restart with the same directory and port to retain settings and reconnect.

To update, stop the server, update the checkout to the intended reviewed revision
and start it again with the same arguments. Save wanted downloads first; preserve
a backup of the stopped data directory when updating an important installation.

To reset all local state, stop the server, save wanted results, and start with a
new dedicated directory. Remove the old directory only after confirming nothing
in it is needed. It contains uploaded copies, results, settings and job history.

## Troubleshooting

- **Storage refused:** inspect Settings for the configured budget and disk free
  space. Clear unwanted finished work or increase the budget; refresh alone frees nothing.
- **Data directory in use:** stop its other server and wait for worker cleanup.
- **Reference/decode error:** verify recording mode and [supported inputs](recovery.md#supported-inputs).
- **Interrupted after restart:** retry explicitly; completed results remain available.

Chromium-family browsers have automated coverage. Other browsers have not had
the same acceptance pass. See [browser tests](../tests/browser/README.md),
[API reference](api.md) and [architecture](application-architecture.md) for development details.
