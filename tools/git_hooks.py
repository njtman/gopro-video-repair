"""Opt-in commit linting of the Git index, without stashing or editing work files."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HOOKS = '.githooks'


def git(*args):
    return subprocess.run(['git', *args], check=True, capture_output=True).stdout


def configured(*scope):
    result = subprocess.run(['git', 'config', *scope, '--get', 'core.hooksPath'],
                            capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip() if result.returncode == 0 else None


def install():
    current = configured()
    if current not in (None, HOOKS):
        raise ValueError(f'Existing core.hooksPath={current}; leave it unchanged or integrate the hook manually.')
    if current is None:
        directory = Path(os.fsdecode(git('rev-parse', '--git-path', 'hooks')).strip())
        if directory.exists() and any(path.is_file() and not path.name.endswith('.sample')
                                      and os.access(path, os.X_OK) for path in directory.iterdir()):
            raise ValueError('Existing Git hooks found; integrate manually rather than replacing them.')
    git('config', '--local', 'core.hooksPath', HOOKS)
    print('Commit lint enabled for this clone and its linked worktrees.')


def uninstall():
    if configured('--local') == HOOKS:
        git('config', '--local', '--unset-all', 'core.hooksPath')
        print('Removed this clone’s commit-lint setting. Other hook settings are unchanged.')
    else:
        print('No commit-lint setting to remove; other hook settings are unchanged.')


def check(venv):
    root = Path(os.fsdecode(git('rev-parse', '--show-toplevel')).strip()).resolve()
    changed = [os.fsdecode(name) for name in git('diff', '--cached', '--name-only', '-z').split(b'\0') if name]
    configurations = {'Makefile', 'pyproject.toml', 'package.json', 'package-lock.json', 'eslint.config.mjs'}
    if not any(Path(name).suffix in {'.py', '.sh', '.js', '.mjs', '.cjs'}
               or name.startswith('.githooks/') or name in configurations for name in changed):
        print('No staged lint inputs; skipping commit lint.')
        return 0
    venv = venv.resolve()
    modules = root / 'node_modules'
    if not modules.is_dir() or not venv.is_dir():
        raise ValueError('Commit lint needs installed dev tools. Run make setup PYTHON=python3.15.')
    if not shutil.which('make') or not shutil.which('npm'):
        raise ValueError('Commit lint needs make and Node/npm on PATH; see .github/CONTRIBUTING.md.')
    # checkout-index reads the current index (including GIT_INDEX_FILE) into a
    # private directory; no stash, checkout, index refresh or git add is involved.
    with tempfile.TemporaryDirectory(prefix='gopro-commit-lint-') as directory:
        snapshot = Path(directory)
        git('checkout-index', '--all', '--prefix=' + str(snapshot) + os.sep)
        (snapshot / 'node_modules').symlink_to(modules, target_is_directory=True)
        print('Linting staged snapshot (Ruff, ESLint, ShellCheck)…', flush=True)
        result = subprocess.run(['make', '--no-print-directory', 'lint', 'VENV=' + str(venv)],
                                cwd=snapshot, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1',
                                                   'npm_config_offline': 'true',
                                                   'npm_config_update_notifier': 'false'})
        if result.returncode:
            print('Commit lint failed; work files and staging are unchanged. '
                  'Fix the staged change, or run make setup if tools are missing.', file=sys.stderr)
        return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('install', 'uninstall', 'check'))
    parser.add_argument('--venv', type=Path, default=Path(os.environ.get('VENV', '.venv')))
    args = parser.parse_args()
    try:
        if args.command == 'check':
            return check(args.venv)
        if args.command == 'install':
            install()
        else:
            uninstall()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f'Git hook: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
