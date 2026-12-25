# Development

Run commands from the repository root unless a block changes directory. Keep
personal footage, LRVs, GPS data and diagnostic dumps outside the checkout.
GitHub issues are the roadmap; put validation results in the relevant PR.

## Local checks

Use Python 3.15, Node 22.13+ and make. Install pinned development tools once:

```sh
make setup PYTHON=python3.15
make check
make test
```

`make check` runs Ruff, ESLint, ShellCheck and fast Node UI/adapter tests.
`make test` runs the existing Python integration runner, Node tests and Chromium
suites. It needs FFmpeg/ffprobe with libx265, lavfi and setts, plus the
[browser test setup](../tests/browser/README.md). Use `make test-python`,
`make test-ui` or `make test-browser` for individual layers. Run as a normal user
so unreadable-file checks are meaningful. Missing tools fail rather than skip.

Native checks, container tests (`make test-container IMAGE=gopro-recovery:local`)
and the packaged checker are explicit targets; see `make help`. None enables
reporting or uses personal footage. Keep each platform boundary covered rather
than assuming a shared fixture makes its tests redundant.

`make test-wheel` builds and installs the Python distribution into a fresh virtual
environment, then checks resources, CLI and worker recovery outside the checkout.
Its pinned build backend may need downloading on the first run. Editable development
installs use `make setup`; Make selects `.venv/bin/python` when present.

Tools are development-only: `pyproject.toml` and the root npm lock pin
Ruff/ShellCheck and ESLint/Prettier; `rust-toolchain.toml` pins Rust, Clippy and
rustfmt. Lint starts with correctness rules, excluding generated SDK/vendor files.
Python, JS/HTML/CSS/JSON and Rust formatting use Ruff, Prettier and rustfmt.
`make format-check` / `make format` are opt-in: existing code has not adopted a
full formatting baseline, so format-check currently reports style differences.
Keep that mechanical rollout separate from behavior fixes; it is not hidden
inside the green fast-check target. Markdown/licenses/upstream notices are not
Prettier targets. See [contribution guidance](../.github/CONTRIBUTING.md).

## macOS app

Build on Apple Silicon/macOS 27+ with Xcode, Rust/Cargo and Node 22+:

```sh
cargo install cargo-about --version 0.9.3 --locked --features cli
rustup component add rust-docs
npm ci --prefix apps/desktop
npm run build --prefix apps/desktop
```

The first build downloads pinned Python/FFmpeg sources/dependencies and compiles
native FFmpeg; later builds reuse them. The command prints the `.app` location.
Output stays in a temporary directory keyed by checkout/runtime lock. Set
`GOPRO_DESKTOP_BUILD` to a new empty directory to choose a location; do not share
one build directory across worktrees. Lockfiles pin runtime, npm and Cargo inputs.
[Reporting configuration](sentry.md#configuration) is optional.

Native checks use this worktree's generated packaging configuration so
icons/resources resolve:

```sh
make lint-native NATIVE_BUILD=/path/to/build
make test-native NATIVE_BUILD=/path/to/build
```

Replace `/path/to/build` with the build directory above. Checks reject a build
owned by another worktree. Clippy enforces correctness while leaving broad style
changes separate. Real-worker tests also need the fixture tools on PATH.

Check the packaged app and generate files for manual testing:

```sh
make test-package APP="/path/to/GoPro Video Repair.app"
python3 -B tests/create_desktop_fixture.py
python3 -B tests/create_desktop_fixture.py --seconds 180 --size 1920x1080
```

The checker verifies signatures, dependencies, aliases, notices, supported target,
recovery with/without LRV and cancellation/cleanup. Host FFmpeg generates fixtures;
recovery uses only in-bundle tools in an isolated environment. This is a dependency
isolation check on the development Mac, not a clean-machine or full accessibility audit.
Current support is Apple Silicon/macOS 27+; Developer-ID signing/notarization and
final release acceptance are covered below.

Preserve runtime aliases when making ZIP downloads, then check the extracted app:

```sh
ditto -c -k --sequesterRsrc --keepParent "/path/to/GoPro Video Repair.app" recovery.zip
ditto -x -k recovery.zip /path/to/extracted
python3 -B tests/check_desktop_bundle.py "/path/to/extracted/GoPro Video Repair.app"
```

See [distribution notices](release-licensing.md) before shipping binaries.

### GitHub macOS releases

Prepare a version bump with `make bump-version VERSION=0.1.2` using the
intended release version, then merge that change into `main`. The command
updates the app version, package metadata, lockfiles, and reporting defaults.
CI checks that they agree with the Tauri version.

Run **macOS release** in GitHub Actions. Leave **create_draft** off for an
unsigned build and packaged recovery check on the selected branch. To stage a
release, run from `main` with **create_draft** on and approve the
`macos-release` deployment after checking the run's commit and workflow.
The job signs, notarizes, staples and verifies the download, then creates a
draft release with the ZIP and its SHA-256 checksum. Review the draft and test
that ZIP before publishing it.

The `macos-release` environment should allow only the `main` branch, require
the repository owner's approval and disable administrator bypass. Add its
`APPLE_TEAM_ID` variable and these environment secrets directly in GitHub.

| Secret | Value |
| --- | --- |
| `MACOS_CERTIFICATE_P12` | Base64 of the password-protected Developer ID Application `.p12` export, including its private key |
| `MACOS_CERTIFICATE_PASSWORD` | Password chosen when exporting the `.p12` |
| `APPLE_ID` | Apple Account email used for notarization |
| `APPLE_NOTARY_PASSWORD` | App-specific password generated for the release workflow |
| `SENTRY_MACOS_SYMBOL_UPLOAD_TOKEN` | Sentry organization token with the `org:ci` scope for uploading debug symbols |

The workflow checks that the dSYM and the bundled executable share the same
arm64 UUID, then checks the UUID again after signing. The protected job uploads
the dSYM to the macOS Sentry project without source files. The dSYM travels
between jobs in a one-day Actions artifact. The release download contains the app.

### Verify packaged crash reporting

Dispatch **macOS release** from `main` with **verify_reporting** enabled and
approve the `macos-release` deployment. Download and extract
**macos-reporting-check** from the completed run. This is a signed, notarized
beta package with separate preferences and a release label ending in
`-reporting-check.<run-id>.<attempt>`.

1. Open the beta app and leave crash reports off. Quit and run its executable
   with `--reporting-check-native` from Terminal. The synthetic panic should
   exit with status 1. Confirm the beta release has no new native report.
2. Reopen the beta app, enable crash reports in Settings, quit, and repeat the
   same command. In the macOS Sentry project, filter by the beta release label.
   Confirm the event matches the uploaded UUID and that an app frame has a
   resolved function and source location.
3. Open the beta app with `--reporting-check-webkit`. In the Web Inspector
   console, run `setTimeout(() => { throw new Error('Synthetic WebKit reporting check'); }, 0)`.
   Confirm the desktop UI report reaches the same beta release with crash
   reports enabled. Turn crash reports off, repeat the console check, and
   confirm the next event is suppressed.

### Signing a download locally

Development builds stay ad hoc. For distribution, create a **Developer ID
Application** certificate in Xcode → Settings → Apple Accounts → paid team →
Manage Certificates. Its private key must be in this Mac's Keychain. Check with
`security find-identity -v -p codesigning`; an Apple Development certificate
does not qualify.

If the identity appears only without `-v`, check its dates and trust chain. A
missing intermediate can be installed from [Apple's certificate authority page](https://www.apple.com/certificateauthority/)
(Developer ID G2 for G2-issued certificates). Retain default trust settings;
do not use an Always Trust override to make an invalid certificate pass.

Store notarization credentials once in Keychain using the interactive command
below. Use an Apple app-specific password, never your normal account password;
do not put credentials in Git, shell arguments or chat.

```sh
xcrun notarytool store-credentials gopro-notary
```

Build normally, then sign a separate copy. Replace the identity with the exact
Developer ID Application name (or SHA-1) from `security find-identity`:

```sh
python3 apps/desktop/scripts/release_macos.py sign "/path/to/GoPro Video Repair.app" \
  --identity "Developer ID Application: Your Name (TEAMID)" \
  --output "/path/to/signed/GoPro Video Repair.app"
python3 -B tests/check_desktop_bundle.py "/path/to/signed/GoPro Video Repair.app"
python3 apps/desktop/scripts/release_macos.py notarize "/path/to/signed/GoPro Video Repair.app" \
  --keychain-profile gopro-notary --output-dir /path/to/new-download-directory
python3 -B tests/check_desktop_bundle.py "/path/to/signed/GoPro Video Repair.app" --distribution
```

The helper refuses existing destinations, signs nested binaries before the app,
requires one signing team, timestamps and hardened runtime, then submits the ZIP
to Apple. It saves the submission ID/log, staples the accepted ticket, and verifies
Gatekeeper and the extracted final ZIP. Review `notary-log.json` for warnings.
Only that final ZIP is a distribution download; signing alone is insufficient.
No release is published by these commands.

If Apple's response takes longer than 30 minutes, keep the signed app and receipt.
Use `xcrun notarytool info ID --keychain-profile gopro-notary` to check it and
`xcrun notarytool log ID --keychain-profile gopro-notary /path/to/log.json` for
diagnostics. Once accepted, staple with `xcrun stapler staple APP`, verify with
the helper's `verify APP --notarized` command, then recreate and extract the ZIP
as above. Never distribute an unaccepted submission.

See Apple's [notarization workflow](https://developer.apple.com/documentation/security/customizing-the-notarization-workflow).

## CI

CI runs on ready PRs targeting main, conversion from draft to ready, main pushes
and manual dispatch. The test jobs skip changes limited to `README.md` and
`docs/`; mixed documentation/code changes still run all jobs. Draft PR jobs skip;
returning to draft cancels older runs through concurrency settings.

Run the Container workflow manually to test both architectures. Publishing requires a separate selection on dispatch.

Workflow summaries show structured pass/fail/skipped/unrun counts and failures,
not coverage percentages. Host recovery runs on Ubuntu and Apple Silicon macOS
with Python 3.15; browser checks use Chromium. Native Rust/package validation
remains local. Hosted macOS engine checks do not validate the macOS 27+ app.

Linux CI builds the fixture toolchain from `docker/ci.Dockerfile` and
extracts its pinned FFmpeg and x265 tools. Hosted macOS builds FFmpeg from the
desktop runtime's source pin and uses the same x265 pin. Both caches can be
rebuilt from source. Runtime builds keep their smaller recovery configuration.

The **Required CI** check runs for every ready PR. For documentation-only
changes it reports success after confirming that the test jobs skipped. For
other changes it requires all test jobs to pass.

For recovery checks inside the CI image:

```sh
docker build -f docker/ci.Dockerfile -t gopro-ci:local .
docker run --rm --network none --read-only --mount type=volume,target=/tmp \
  --user "$(id -u):$(id -g)" \
  --mount "type=bind,source=$PWD,target=/workspace,readonly" \
  gopro-ci:local python3 -B tests/run_ci.py
```

The temporary volume is disk-backed and removed with the container. The sparse
1 GiB cancellation fixture needs more capacity than a small tmpfs provides.

For native Linux runtime integration, extract tools to a new path, then test:

```sh
tools="$(mktemp -d)/ci-tools"
bash docker/use-ci-tools.sh gopro-ci:local "$tools" --local
PATH="$tools/bin:$PATH" GOPRO_DOCKER_IMAGE=gopro-recovery:local python3 -B tests/run_ci.py
```

For the combined web distribution, build and test its Compose service:

```sh
docker compose build
GOPRO_WEB_DOCKER_IMAGE=gopro-video-repair-web:local python3 -B tests/run_ci.py
```

These tests use isolated temporary Compose projects and volumes, removed afterward.
They cover recovery with/without telemetry, downloads, restart persistence,
cleanup, shutdown and mapped-port origin checks. Host fixture tools are required.

The CI toolchain workflow tests both architectures for recipe PRs and on
manual runs. The optional refresh input invalidates the OS package cache.

The CI image includes GPL FFmpeg/x265 for fixture encoding, with matching source
and notices at `/opt/ci-tools/source`. It is distinct from the LGPL recovery runtime.

## Private telemetry validation

For a real recording, keep the damaged clip, compatible reference and actual
matching LRV outside Git. Recover with `--lrv`; retain the start offset and video
interval. Use ffprobe packet payload hashes, PTS/DTS, durations and time bases to
compare the retained telemetry sequence with the proxy after subtracting the
offset. Account for container rounding and whole packets overlapping interval
boundaries. Track presence alone does not verify synchronization.

Record only a sanitized outcome, revision/tool versions, counts, tolerance and
maximum timing discrepancy in the PR. Do not commit personal footage, GPS,
metadata dumps or hashes tied to that footage.

## Dependency updates

Keep pins/lockfiles and review advisories for runtime Python/FFmpeg, Cargo/npm,
optional reporting wheels and Actions, separately from development/fixture tools.
Use `make audit-npm` for the root, desktop and browser npm lockfiles (network required);
review RustSec, Python package advisories and FFmpeg security/release notices for
the pinned versions. Record unresolved runtime findings in the release tracker.
A clean npm audit alone is not a whole-application security review.

Review supported-branch patch releases as well as major upgrades. Triage advisories
and changes before selecting a version. Review exact sources/checksums, notices,
affected recovery regressions and bundle size together. Use reviewed update PRs;
do not enable automatic major upgrades.
Native/package release checks remain required even when routine CI is paused.
