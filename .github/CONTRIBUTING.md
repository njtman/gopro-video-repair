# Contributing

Run commands from the repository root. Use Python 3.15, Node 22.13+ and make.
FFmpeg/ffprobe with libx265 and lavfi
are needed for integration fixtures, not fast checks.

```sh
make setup PYTHON=python3.15
make check
```

For integration checks, install the browser once, then run the complete tests:

```sh
npm ci --prefix tests/browser
(cd tests/browser && npx playwright install --with-deps chromium)
make test
```
`make help` lists individual suites, native/container/package checks and optional
formatting commands. Missing prerequisites fail rather than silently skip tests.
See [development](../docs/development.md) for platform/build details.

Enable optional lint-on-commit hooks after setup with `make hooks-install`;
remove them with `make hooks-uninstall`. This clone's linked worktrees share the
setting, using each worktree's `.githooks` directory. Install dev tools in each
worktree, or set `VENV` to an existing environment. Branches without `.githooks`
have no hook. Existing custom hooks are never replaced automatically.

The hook runs `make lint` against a temporary snapshot of the staged files,
reusing installed tools. It does not stash, auto-fix, stage or modify working
files. Documentation-only changes skip lint. Tests remain explicit/CI checks;
hooks are offline and can be bypassed with `git commit --no-verify`. CI still
checks the PR, including lint. Formatting is not a commit gate.

Keep changes focused. Add regression tests for demonstrated failures; preserve
file safety, exact media timing, cancellation/cleanup and reporting consent.
Do not use personal footage, LRVs, GPS or private diagnostic dumps in commits.
Generated SDK bundles, upstream notices and dependency sources are not formatting targets.
Broad mechanical formatting belongs in a separate change from behavior fixes.

Work on a focused branch. Use separate Git worktrees and desktop build directories
for concurrent changes. Summarize the problem, behavior change and relevant check
results in the PR; note any manual verification still needed. Repository-specific
guidance for coding agents is in [AGENTS.md](../AGENTS.md).

Application code is source available under [PolyForm Noncommercial](../LICENSE).
Read the [commercial/contribution policy](../docs/commercial-licensing.md) and contact
the maintainer about contribution permissions before submitting outside code.
A pull request is not a copyright assignment or an automatic commercial-license grant.
For vulnerabilities, use [private reporting guidance](SECURITY.md).
