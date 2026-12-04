# Local HTTP API v1

For developers integrating with the [local web service](web-service.md).
Browser recovery uses batches for both one and many clips; the single-job routes
remain for compatibility. The shared worker protocol is in [architecture](application-architecture.md#worker-protocol-v1).

## Transport

Use the exact loopback host/port. Browser requests require the same origin;
foreign/null origins, cross-site fetches and arbitrary filesystem paths are rejected.
There is no CORS or authentication. Bodies require Content-Length; chunked uploads
are unsupported. Errors are JSON `{"error":"message"}` with an appropriate 4xx/5xx.
A disconnected request does not cancel admitted recovery.

Source runs bind to 127.0.0.1 by default. Containers explicitly use
`--listen 0.0.0.0 --public-origin http://127.0.0.1:HOST_PORT`; the public origin
sets the permitted browser port independently of the container's listening port.
Compose publishes that port only on the host loopback interface. This is not
support for remote access or proxy deployment.

Read-only routes support HEAD unless noted. Static assets are allowlisted,
GET/HEAD-only, with no queries or directory browsing. UI and API share an origin.

| Route | Request / result |
| --- | --- |
| `GET /api/version` | Protocol version, upload limit and concurrency |
| `POST /api/uploads?role=damaged&name=GX000001.MP4` | Raw bytes → 201 with opaque upload ID, role, display name and size |
| `POST /api/jobs` | Upload IDs and optional request key → 202 job snapshot |
| `GET /api/jobs/{id}` | Status, stage, result/error, timestamps and last event sequence |
| `GET /api/jobs/{id}/events?after=0` | Up to 64 ordered events, sequence bounds and gap flag |
| `POST /api/jobs/{id}/cancel` | Empty body → snapshot; repeat-safe |
| `GET /api/jobs/{id}/result` | Validated MP4 download; 409 before success |
| `POST /api/batches` | Required request key and 1–32 clips → 202 batch snapshot |
| `GET /api/batches/{id}` | Batch state and ordered clip/job snapshots |
| `POST /api/batches/{id}/cancel-current` | `{"job_id":"<current job>"}` cancels that clip only |
| `POST /api/batches/{id}/stop` | Empty body cancels current and pending clips |
| `GET /api/storage` | Budget, usage/reservations, disk free, cleanup totals and busy flag |
| `POST /api/uploads/discard` | `{"ids":["<upload id>"]}` discards unused selected copies |
| `POST /api/uploads/discard-unused` | Empty body discards all known unused uploads |
| `POST /api/recoveries/discard` | Optional `batch_ids`, `job_ids`, `upload_ids` arrays select cleanup |
| `POST /api/recoveries/discard-finished` | Empty body clears finished recoveries and unused uploads |
| `GET /api/reporting` | Availability, preferences, consent status and app metadata |
| `POST /api/reporting` | Exactly one boolean field: `enabled` (crashes), `usage_enabled`, or `consent` (both) |
| `POST /api/usage` | Allowlisted UI action attributes; recording still requires consent |
| `GET /acknowledgments.txt` | Fixed application license and web notices; no query/path selector |

## Upload and submit

Roles are `damaged`, `reference`, or `lrv`. Filenames need matching MP4/LRV
extensions and no directories/control characters. Names are display metadata;
stored paths are generated. Interrupted uploads are removed when the request
unwinds, and only complete, committed uploads become selectable.

```sh
curl --data-binary @good.MP4 \
  'http://127.0.0.1:8080/api/uploads?role=reference&name=good.MP4'
curl --data-binary @GX000001.MP4 \
  'http://127.0.0.1:8080/api/uploads?role=damaged&name=GX000001.MP4'
```

Use the returned IDs in `POST /api/batches`:

```json
{
  "request_id": "client-retry-key",
  "clips": [{"client_id":"clip-1","reference_id":"<reference id>","damaged_id":"<damaged id>","lrv_id":null}]
}
```

`request_id` and `client_id` accept 1–64 letters, digits, underscores or hyphens.
Client IDs are unique within a batch. Damaged uploads cannot repeat; references
can be shared. The same request key and ordered inputs return the original batch;
a changed order/input returns 409. Use the original key after a lost response,
not a fresh key that could create duplicate work.

For legacy `POST /api/jobs`, send `reference_id`, `damaged_id`, optional `lrv_id`
and optional `request_id`. Without a key, every admission creates a new job.
Single jobs and batches cannot overlap or overtake an active queue.

A batch snapshot contains `version`, `id`, `status`, timestamps, `error` and
`clips`. Clip entries include `client_id`, `job_id`, status, stage, result/error
and `last_sequence`. Batch states are `running`, `stopping`, `completed`,
`cancelled` or `interrupted`; completed means every clip settled, not that all
succeeded. Cancel-current targets an explicit job to avoid cancelling its successor
on retry. Stop persists intent, waits for active cleanup, then settles. Successful
publication can win a late cancel. Retry unfinished clips under a new batch key.

## Events and publication

Job states are `queued`, `running`, `cancelling`, `completed`, `failed`,
`cancelled` and `interrupted`. Poll with the last consumed sequence. Responses
include `first_sequence`, `last_sequence`, `gap` and `events`; keep paging until
caught up. Each job retains at most 256 events / 64 KiB of serialized JSON.
A gap means older diagnostics expired; reconcile with the snapshot. Latest stage
and terminal result persist separately from logs.

Diagnostics are bounded text, not progress signals. Web events omit executable
paths and replace output paths with names/download URLs; local technical logs
may still contain operational details. They are not remote analytics.

Completion is withheld until successful worker/supervisor exit and result
validation. Snapshot, terminal event and `settled` commit together. Failed
publication/metadata persistence does not expose a successful download. Storage
failure cancels/reaps work, disables new admission and requires operator repair
and restart. Unsettled work becomes interrupted after restart; no automatic rerun.
The supervisor holds the store lock through child cleanup even if HTTP dies.

## Storage and deletion contracts

See [operator limits](web-service.md#storage-and-cleanup). Upload admission reserves
incoming bytes; job admission separately estimates outputs/intermediates. Batches
reserve retained outputs and the largest workspace, then recheck space per clip.
This is an admission estimate, not a disk quota or expansion guarantee.

Ordinary JSON is limited to 8 KiB, batch creation to 32 KiB, recovery selection
cleanup to 16 KiB, and reporting/usage to 1 KiB. Headers, targets and worker lines
are bounded. Uploaded footage is streamed, never buffered as one body.

Cleanup requires no workers, active batches, queued jobs or pending uploads.
Selection arrays accept at most 128 IDs each. Unknown IDs are idempotent no-ops;
inputs referenced by unselected, uncleared jobs stay retained. Paths/symlinked
roots/uploads are rejected; nested links removed inside owned job trees are
unlinked without following their targets.

Deletion intent commits before files are removed. Clear marks and tombstones
make partial failures retryable, including after restart. Cleared snapshots/results
return 410; their old request keys cannot recreate work. Minimal identity metadata
remains, while events and retained-job slots are released. Clearing one clip also
invalidates its batch snapshot; unselected job results remain directly available.
Already-open downloads can finish after unlink; later requests return 410.

Recovery cleanup responses include discarded/retained/missing IDs, count/bytes
removed and updated storage. Counts cover jobs and uploads, not batch metadata.
Automatic orphan cleanup only removes `.recover-gopro-*` workspaces in known
terminal jobs while idle. It does not expire uploads/results by age or scan
arbitrary files for deletion. Originals and client downloads are outside its scope.
