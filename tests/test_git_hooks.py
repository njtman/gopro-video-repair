"""Exercise real commits against staged snapshots without modifying work files."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from reporting import run_tests

ROOT = Path(__file__).resolve().parents[1]


class HookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gopro hook tests ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        self.command('git', 'init', '-q')
        self.command('git', 'config', 'user.name', 'Hook test')
        self.command('git', 'config', 'user.email', 'hook@example.invalid')
        for name in ('.githooks/pre-commit', 'tools/git_hooks.py'):
            destination = self.root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, destination)
        venv = self.root / '.venv/bin'
        venv.mkdir(parents=True)
        (venv / 'python').symlink_to(sys.executable)
        (self.root / 'node_modules').mkdir()
        # A real syntax check keeps this safety suite independent of optional
        # linter installs. The production Makefile separately runs all linters.
        (self.root / 'Makefile').write_text('lint:\n\t"$(VENV)/bin/python" -B -c '
            '"import ast; from pathlib import Path; ast.parse(Path(\'source file.py\').read_text())"\n')
        (self.root / '.gitignore').write_text('.venv/\nnode_modules/\n')
        self.source = self.root / 'source file.py'
        self.source.write_text('value = 1\n')
        self.command('git', 'add', '.')
        self.command('git', 'commit', '-qm', 'Initial fixture')
        self.tool('install')

    def command(self, *args, cwd=None, check=True, env=None):
        return subprocess.run(list(map(str, args)), cwd=cwd or self.root,
                              env=env or self.env, check=check, capture_output=True, text=True)

    def tool(self, command, check=True):
        return self.command(sys.executable, '-B', self.root / 'tools/git_hooks.py', command, check=check)

    def staged(self):
        return self.command('git', 'show', ':source file.py').stdout

    def test_bad_staged_good_unstaged_is_blocked_without_rewriting_either(self):
        bad = 'def broken(:\n'
        self.source.write_text(bad)
        self.command('git', 'add', self.source)
        self.source.write_text('value = 2\n')
        result = self.command('git', 'commit', '-qm', 'Must fail', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Commit lint failed', result.stderr)
        self.assertEqual(self.staged(), bad)
        self.assertEqual(self.source.read_text(), 'value = 2\n')

    def test_good_staged_bad_unstaged_commits_only_staged_version(self):
        self.source.write_text('value = 2\n')
        self.command('git', 'add', self.source)
        self.source.write_text('def broken(:\n')
        self.command('git', 'commit', '-qm', 'Valid staged content')
        self.assertEqual(self.command('git', 'show', 'HEAD:source file.py').stdout, 'value = 2\n')
        self.assertEqual(self.source.read_text(), 'def broken(:\n')

    def test_docs_only_skip_and_install_uninstall_leave_other_hooks_alone(self):
        self.source.write_text('def broken(:\n')
        (self.root / 'README.md').write_text('Documentation only\n')
        self.command('git', 'add', 'README.md')
        result = self.command('git', 'commit', '-qm', 'Docs')
        self.assertIn('skipping commit lint', result.stdout + result.stderr)
        self.tool('uninstall')
        self.assertEqual(self.command('git', 'config', '--local', '--get', 'core.hooksPath', check=False).returncode, 1)
        self.command('git', 'config', '--local', 'core.hooksPath', 'custom-hooks')
        self.assertNotEqual(self.tool('install', check=False).returncode, 0)
        self.tool('uninstall')
        self.assertEqual(self.command('git', 'config', '--get', 'core.hooksPath').stdout.strip(), 'custom-hooks')
        self.command('git', 'config', '--local', '--unset', 'core.hooksPath')
        custom = self.root / '.git/hooks/pre-commit'
        custom.write_text('#!/bin/sh\nexit 0\n')
        custom.chmod(0o755)
        self.assertNotEqual(self.tool('install', check=False).returncode, 0)
        self.assertEqual(custom.read_text(), '#!/bin/sh\nexit 0\n')

    def test_shared_relative_hook_path_uses_linked_worktree_index(self):
        linked = self.root / 'linked'
        self.command('git', 'worktree', 'add', '-qb', 'linked', linked)
        (linked / 'node_modules').mkdir()
        source = linked / 'source file.py'
        source.write_text('def broken(:\n')
        self.command('git', 'add', 'source file.py', cwd=linked)
        environment = {**self.env, 'VENV': str(self.root / '.venv')}
        self.assertNotEqual(self.command('git', 'commit', '-qm', 'Invalid linked change', cwd=linked,
                                     env=environment, check=False).returncode, 0)
        self.assertEqual(self.command('git', 'status', '--porcelain').stdout, '?? linked/\n')
        self.assertEqual(self.staged(), 'value = 1\n')
        self.tool('uninstall')
        self.assertEqual(self.command('git', 'config', '--get', 'core.hooksPath', cwd=linked, check=False).returncode, 1)


if __name__ == '__main__':
    raise SystemExit(run_tests(HookTests))
