# Reporting and privacy

Crash reports and aggregate usage sharing are optional, off by default and
independent in **Settings → Privacy & diagnostics**. The first-run Yes/No prompt
sets both; later changes can enable either separately. Consent is versioned for
changes to what is requested, not for every app upgrade. Declining does not affect
recovery. Web preferences live in the service database; macOS preferences stay local.

Configured crash reporting covers the host, interface and unexpected worker failures. Usage
metrics come from hosts, not workers. Reporting failures must not change recovery
outcomes. Disabling stops future captures and invalidates old buffers; data already
handed to network transport cannot be recalled.

Workers have no reporting client or DSN. Their host sends a fixed failure summary
to the backend project, without worker exception text, stack traces or logs.
Turning crash reports off immediately revokes eligibility for active jobs;
re-enabling applies to new jobs and never replays a revoked job's failure.
Changing usage sharing alone does not revoke crash-report consent.

## Configuration

| Variable | Where it is read |
| --- | --- |
| `GOPRO_SENTRY_MACOS_DSN` | macOS host/interface; embedded at app build time |
| `GOPRO_SENTRY_WEB_DSN` | Web server startup; browser receives its DSN only after crash opt-in |
| `GOPRO_SENTRY_BACKEND_DSN` | Web server and host-reported worker failures; embedded in macOS builds |
| `GOPRO_APP_ENVIRONMENT` | `development` (default), `beta`, or `production` |
| `GOPRO_APP_RELEASE` | Release identity; default `gopro-video-repair@0.1.2` |

Hosts pass the same environment/release to their interface and workers.
Production is never inferred from an optimized build; set both identity variables
explicitly for official releases. Defaults/allowed values live in
`src/gopro_video_repair/resources/application-metadata.json`. The web service reads identity at startup; macOS at build time.

DSNs are public ingest addresses, not account credentials. Official DSNs are
GitHub Actions repository variables in `njtman/gopro-video-repair`, under the names
above: **Settings → Secrets and variables → Actions → Variables**. An authenticated
maintainer can retrieve them with `gh api repos/njtman/gopro-video-repair/actions/variables/VARIABLE_NAME`.
Pass values explicitly to local processes or workflow step environments using
`${{ vars.VARIABLE_NAME }}`. Repository variables do not automatically reach processes.
Authentication/upload tokens belong in Secrets, never app bundles or source.

Source deployments need the optional Python SDK dependencies for backend reporting:

```sh
python3 -m venv /path/to/reporting-venv
/path/to/reporting-venv/bin/python -m pip install -r requirements/reporting.txt
/path/to/reporting-venv/bin/python -m pip install .
GOPRO_SENTRY_WEB_DSN='https://public-key@example.ingest.sentry.io/project-id' \
GOPRO_SENTRY_BACKEND_DSN='https://public-key@example.ingest.sentry.io/project-id' \
/path/to/reporting-venv/bin/python apps/server/server.py --data-dir /path/to/private-data
```

Those DSNs are placeholders; supply your project's real values. Recovery works
without them. `requirements/reporting.txt` pins the web backend dependencies.
The macOS worker uses the Python standard library and recovery package, while
the native host and interface handle macOS reporting. Routine tests and CI run
with reporting disabled.

## Data policy

Crash filters keep exception type, function/line frames and fixed component tags.
Native reports also keep the app executable's UUID and load address so Sentry
can match the release's debug symbols.
They remove arbitrary exception text, local paths, source text, local variables,
request/user data, breadcrumbs and other unapproved context. Ordinary recovery
failures, cancellation and FFmpeg diagnostics are not crash events. No footage,
LRV/GPS content, filenames, raw logs, minidumps or attachments are sent.

The project's Sentry organization uses the United States data region. Sentry receives
network metadata, including IP addresses and potentially derived geography. Provider-side
IP scrubbing is currently off.
Self-hosted deployments using their own Sentry projects follow those projects' settings.
[Sentry data storage locations](https://docs.sentry.io/organization/data-storage-location/)

On the project's current Developer plan, crash reports and Application Metrics
expire from Sentry after 30 days. Turning reporting off stops new captures. Sentry
can delete a crash issue and its grouped reports. Usage metrics have no stable
user or device ID for finding an individual's submissions. The project keeps
daily aggregate repair counts beyond the 30-day window.
[Sentry retention](https://docs.sentry.io/security-legal-pii/security/data-retention-periods/) ·
[Sentry deletion options](https://www.sentry.help/en/articles/16187006-how-do-i-complete-a-gdpr-erasure-request-for-a-user-in-sentry)

The production projects share monthly allowances of 5,000 error events and
5 GB of Application Metrics. Sentry can drop reports that exceed quotas or
match an inbound filter. The web project filters known browser extensions
and crawlers. Localhost filtering is off so opt-in reports can arrive from
locally hosted deployments. Maintainers can check rejected traffic in Sentry Stats.
[Sentry Stats](https://docs.sentry.io/product/stats/)

## Usage metrics

`src/gopro_video_repair/resources/usage-catalog.json` is the shared allowlist of metrics, attributes and fixed
values. There is no session replay or automatic click collection.

| Unit counter | Meaning |
| --- | --- |
| `gopro.videos.repaired` | Successful repair operations validated and published by the host |
| `gopro.recovery` | Attempt outcomes with coarse stage/duration buckets |
| `gopro.usage` | Fixed actions such as selection, pairing, help, retry, cancel and download |

Counters include schema, environment/release and allowed platform/mode/telemetry
attributes. Duration buckets are <1, 1–5, 5–15, 15–60 and >60 minutes. No stable
user/device/job ID, recording settings or arbitrary strings are collected.
SDK-added context is stripped; protocol-required random trace IDs do not link jobs/sessions.

A repair counts after successful output publication (and the web database commit),
only if usage stayed enabled from start to finish. Failure/cancel/failed publication
do not count. Refresh, polling and downloads do not replay a repair; a new successful
attempt on the same input counts again. Enabling does not backfill previous work.
App opens are not installs/unique users; download clicks do not prove completed downloads.

UI delivery permits four outstanding requests; hosts cap interaction events at
120/minute. SDK queues are bounded and best effort, without a disk-backed outbox
or application retry loop. Offline loss, opt-out, quotas and retention affect totals.

## Reading counts

Use [the saved production usage report](https://jon-tancer.sentry.io/explore/metrics/?id=2813268)
or Sentry **Explore → Metrics**, summing `gopro.videos.repaired` with
`environment:production` across macOS and backend projects. Web-host metrics use
the backend project, not the browser project. Group by platform/mode/telemetry;
use outcomes and actions for aggregate reliability/friction, not user funnels.

```sh
sentry explore jon-tancer/ --dataset metrics --metric gopro.videos.repaired \
  --agg sum --environment production --period 30d --fresh
```

Describe totals as **successful repair operations reported by opted-in installations
within a period**. Development includes synthetic tests. The private weekly export
maintains one aggregate count per completed UTC day starting December 5, 2026.

## Release verification

The reporting tests exercise consent, payload filtering and delivery routing.
The production audit confirmed that Sentry received crash reports in all three
projects and usage metrics in the macOS and backend projects. Native symbol upload
and crash verification with the signed macOS package are tracked in
[#5](https://github.com/njtman/gopro-video-repair/issues/5).
