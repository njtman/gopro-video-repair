.DEFAULT_GOAL := help
VENV ?= .venv
PYTHON ?= $(if $(wildcard $(VENV)/bin/python),$(VENV)/bin/python,python3)
NODE ?= node
IMAGE ?= $(GOPRO_DOCKER_IMAGE)
CARGO ?= cargo

.PHONY: help setup hooks-install hooks-uninstall bump-version check-version check lint lint-python lint-js lint-shell lint-native test test-python test-ui test-browser test-native test-container test-package test-wheel audit-npm format format-check

help:
	@printf '%s\n' 'make hooks-install     Enable optional staged lint before commits (hooks-uninstall removes it)'
	@printf '%s\n' 'make bump-version VERSION=0.1.2  Update application and package versions' 'make check-version              Check for version drift'
	@printf '%s\n' 'make setup             Install pinned dev tools (use Python 3.15 / Node 22.13+)' 'make check             Lint Python/JS/shell and run fast UI/adapter tests' 'make test              Python + UI + Chromium integration (needs FFmpeg and browser setup)' 'make test-python       Existing host/engine/server suites' 'make test-ui           Fast dependency-free Node suites' 'make test-browser      Real Chromium suites' 'make lint-native       Clippy correctness (NATIVE_BUILD=/path/to/build)' 'make test-native       Rust tests (NATIVE_BUILD=/path/to/build)' 'make test-container    Runtime tests (IMAGE=gopro-recovery:local)' 'make test-package      Packaged macOS checks (APP="/path/to/App.app")' 'make test-wheel        Installed Python wheel checks' 'make audit-npm         Review npm advisories in all three lockfiles (network required)' 'make format[-check]    Opt-in formatting; existing style baseline is not a release gate'

setup:
	"$(PYTHON)" -m venv "$(VENV)"
	"$(VENV)/bin/python" -m pip install -e '.[dev]'
	npm ci --ignore-scripts --no-audit --no-fund

hooks-install:
	"$(PYTHON)" -B tools/git_hooks.py install
hooks-uninstall:
	"$(PYTHON)" -B tools/git_hooks.py uninstall

bump-version: export GOPRO_RELEASE_VERSION = $(VERSION)
bump-version:
	"$(PYTHON)" -B tools/release_version.py --version="$$GOPRO_RELEASE_VERSION"

check-version:
	"$(PYTHON)" -B tools/release_version.py --check

check: check-version lint test-ui
lint: lint-python lint-js lint-shell
lint-python:
	"$(VENV)/bin/ruff" check .
lint-js:
	npm run lint
lint-shell:
	@set -e; for script in .githooks/pre-commit tools/*.sh docker/*.sh apps/desktop/scripts/*.sh; do \
	  case "$$script" in \
	    docker/use-ci-tools.sh) "$(VENV)/bin/shellcheck" --exclude=SC2016 "$$script" ;; \
	    *) "$(VENV)/bin/shellcheck" "$$script" ;; \
	  esac; \
	done
	@# use-ci-tools.sh prints literal Markdown backticks (SC2016); other rules remain enabled.

# Heavy/platform-specific checks are explicit; a missing prerequisite must fail.
test: test-python test-ui test-browser
test-python:
	"$(PYTHON)" -B tests/run_ci.py
test-ui:
	@"$(NODE)" --test --test-reporter=tap tests/ui/*.test.mjs apps/desktop/src-tauri/tests/*.test.mjs
test-browser:
	@python_path="$$("$(PYTHON)" -B -c 'import sys; print(sys.executable)')" || exit 1; \
	GOPRO_TEST_PYTHON="$$python_path" "$(NODE)" --test --test-concurrency=1 --test-timeout=120000 --test-reporter=tap tests/browser/*.test.mjs

define native
	@test "$$(uname -s)" = Darwin || { echo 'Native app checks require macOS.' >&2; exit 1; }
	@test -f "$(NATIVE_BUILD)/tauri-bundle.json" || { echo 'Set NATIVE_BUILD to this worktree’s prepared app build directory; see docs/development.md.' >&2; exit 1; }
	@test "$$(cat "$(NATIVE_BUILD)/.gopro-build-root")" = "$(CURDIR)" || { echo 'NATIVE_BUILD belongs to another checkout; prepare this worktree separately.' >&2; exit 1; }
	@python_path="$$("$(PYTHON)" -B -c 'import sys; print(sys.executable)')" || exit 1; \
	TAURI_CONFIG="$$(cat "$(NATIVE_BUILD)/tauri-bundle.json")" GOPRO_TEST_PYTHON="$$python_path" "$(CARGO)" $(1) --locked --manifest-path apps/desktop/src-tauri/Cargo.toml $(2)
endef

lint-native:
	$(call native,clippy --all-targets,-- -A clippy::all -D clippy::correctness)
test-native:
	$(call native,test,)
test-container:
	@test -n "$(IMAGE)" || { echo 'Set IMAGE to a locally built runtime image.' >&2; exit 1; }
	GOPRO_DOCKER_IMAGE="$(IMAGE)" "$(PYTHON)" -B tests/run_ci.py
test-package:
	@test -n "$(APP)" || { echo 'Set APP to the packaged .app path.' >&2; exit 1; }
	"$(PYTHON)" -B tests/check_desktop_bundle.py "$(APP)"
test-wheel:
	"$(PYTHON)" -B tests/check_python_package.py

audit-npm:
	@failed=0; for directory in . apps/desktop tests/browser; do \
	  printf '\nChecking npm advisories: %s\n' "$$directory"; \
	  (cd "$$directory" && npm audit) || failed=1; \
	done; exit "$$failed"

# Deliberately separate from check: adopting a full style baseline is mechanical work.
format:
	"$(VENV)/bin/ruff" format .
	npm run format
	"$(CARGO)" fmt --manifest-path apps/desktop/src-tauri/Cargo.toml
format-check:
	"$(VENV)/bin/ruff" format --check .
	npm run format:check
	"$(CARGO)" fmt --check --manifest-path apps/desktop/src-tauri/Cargo.toml
