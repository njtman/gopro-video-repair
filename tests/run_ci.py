"""Run CI checks locally or on hosted runners, without Python packages."""
import hashlib
import html
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
# Exercise this checkout, including in offline/read-only CI toolchain mounts.
# Installed-wheel and packaged-app checks independently cover distribution layout.
os.environ['PYTHONPATH'] = str(ROOT/'src') + os.pathsep + os.environ.get('PYTHONPATH', '')
STATUSES = ('passed', 'failed', 'skipped', 'not_run')


def new_report():
    suites = [('Web container', 'test_web_container.py')] if os.environ.get('GOPRO_WEB_DOCKER_IMAGE') else (
        [('Container', 'test_container.py')] if os.environ.get('GOPRO_DOCKER_IMAGE') else [
        ('Wrapper', 'test_batch.py'), ('Smoke', 'smoke.py'), ('Reference metadata', 'test_reference_metadata.py'), ('HiLights', 'test_hilights.py'), ('Publication', 'test_publication.py'), ('Registry', 'test_registry.py'),
        ('Worker', 'test_worker.py'), ('Server', 'test_server.py'), ('Git hook safety', 'test_git_hooks.py'),
        ('Truncation helper', 'test_truncate.py'), ('Release notices', 'test_notices.py'), ('macOS signing safety', 'test_macos_signing.py'), ('Application identity', 'test_application_metadata.py'), ('Usage analytics', 'test_usage_analytics.py')])
    return {'checks': {name: {'status': 'not_run', 'details': ''}
                       for name in ('Dependencies', 'Bash syntax', 'Checkout unchanged')},
            'suites': [{'name': name, 'script': script, 'cases': None,
                        'started': False, 'error': ''}
                       for name, script in suites],
            'error': ''}


def annotate(title, message):
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        # Escape workflow-command data so messages cannot inject commands.
        message = message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print(f'::error title={title}::{message}', flush=True)


def summarize(report):
    lines = ['## Recovery checks', '',
             '| Check | Result |', '| --- | --- |']
    for name, check in report['checks'].items():
        lines.append(f'| {name} | {check["status"].replace("_", " ")} |')
        if check['status'] == 'failed':
            annotate('CI check failed', name + ': ' + check['details'])
    lines += ['', '| Suite | Passed | Failed | Skipped | Unrun |',
              '| --- | ---: | ---: | ---: | ---: |']
    details = []
    for suite in report['suites']:
        if suite['cases'] is None:
            state = 'Results unavailable' if suite['started'] else 'Not run'
            lines.append(f'| {suite["name"]} | — | — | — | {state} |')
        else:
            counts = [sum(case['status'] == state for case in suite['cases'])
                      for state in STATUSES]
            lines.append('| ' + suite['name'] + ' | ' +
                         ' | '.join(map(str, counts)) + ' |')
            for case in suite['cases']:
                if case['status'] != 'passed':
                    details.append(f'- **{case["status"].replace("_", " ")}**: '
                                   f'<code>{html.escape(case["name"])}</code>')
                    if case['details']:
                        details.append('<pre>' + html.escape(case['details'][:4000]) + '</pre>')
                    if case['status'] == 'failed':
                        annotate('Test failed', case['name'] + '\n' + case['details'][:2000])
        if suite['error']:
            details.append(f'- **Suite execution error ({suite["name"]})**: ' +
                           html.escape(suite['error']))
            annotate('Test suite execution failed', suite['name'] + ': ' + suite['error'])
    if report['error']:
        details.append('- **CI error**: ' + html.escape(report['error']))
        annotate('Recovery CI failed', report['error'])
    if details:
        lines += ['', '### Failures, skips, and unrun cases', ''] + details
    lines += ['', 'Counts are test cases per platform, not code coverage. '
              'Unrun cases are never counted as passes. Full tracebacks are in the job logs.', '']
    summary = '\n'.join(lines)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a', encoding='utf-8') as output:
            output.write(summary)
        print('Published test summary to the workflow overview.', flush=True)
    print(summary)


def check(report, name, function):
    try:
        value = function()
    except Exception as exc:
        report['checks'][name] = {'status': 'failed', 'details': str(exc)}
        raise
    report['checks'][name]['status'] = 'passed'
    return value


def run_suite(suite, report_path):
    suite['started'] = True
    os.environ['GOPRO_TEST_REPORT'] = str(report_path)
    failed = False
    try:
        run(sys.executable, '-B', ROOT / 'tests' / suite['script'])
    except subprocess.CalledProcessError:
        failed = True
    finally:
        os.environ.pop('GOPRO_TEST_REPORT', None)
    try:
        cases = json.loads(report_path.read_text(encoding='utf-8'))['cases']
        if not isinstance(cases, list) or not cases or not all(
            isinstance(case, dict) and case.get('status') in STATUSES
            and isinstance(case.get('name'), str) and isinstance(case.get('details'), str)
            for case in cases
        ):
            raise ValueError('Invalid test result structure')
        suite['cases'] = cases
        incomplete = any(case['status'] != 'passed' for case in cases)
        if failed and not any(case['status'] == 'failed' for case in cases):
            suite['error'] = 'Test process failed without reporting a failed case; results may be incomplete.'
        return failed or incomplete
    except (OSError, ValueError, KeyError, TypeError) as exc:
        suite['error'] = 'Missing or invalid structured test results: ' + str(exc)
        return True


def snapshot():
    """Include untracked/ignored files, too, so artifacts cannot hide in Git."""
    result = {}
    for path in ROOT.rglob('*'):
        relative = path.relative_to(ROOT)
        if '.git' in relative.parts:
            continue
        if path.is_symlink():
            result[str(relative)] = ('symlink', os.readlink(path))
        elif path.is_file():
            digest = hashlib.sha256()
            with path.open('rb') as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    digest.update(chunk)
            result[str(relative)] = ('file', digest.hexdigest())
    return result


def run(*args, capture=False):
    print('+ ' + ' '.join(map(str, args)), flush=True)
    return subprocess.run(
        list(map(str, args)), cwd=ROOT, check=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
    )


def require_capabilities(option, names):
    report = run('ffmpeg', '-hide_banner', option, capture=True)
    available = {
        token for line in report.stdout.splitlines() for token in line.split()
    }
    missing = set(names) - available
    if missing:
        raise RuntimeError(f'FFmpeg {option} is missing: {", ".join(sorted(missing))}')
    print(f'Available {option}: {", ".join(names)}', flush=True)


def check_environment():
    if not __debug__:
        raise RuntimeError('Run without -O: the smoke tests require Python assertions.')
    if os.geteuid() == 0:
        raise RuntimeError('Run as a normal user; root bypasses unreadable-file checks.')
    for name in ('python3', 'bash', 'ffmpeg', 'ffprobe'):
        if shutil.which(name) is None:
            raise RuntimeError(f'Required program not found on PATH: {name}')
    run(sys.executable, '--version')
    run('bash', '--version')
    run('ffmpeg', '-version')
    run('ffprobe', '-version')
    image = os.environ.get('GOPRO_WEB_DOCKER_IMAGE') or os.environ.get('GOPRO_DOCKER_IMAGE')
    if image:
        run('docker', 'version')
        run('docker', 'image', 'inspect', image)
    require_capabilities('-decoders', ('hevc', 'aac'))
    require_capabilities('-encoders', ('aac', 'libx265'))
    require_capabilities('-devices', ('lavfi',))
    require_capabilities('-bsfs', ('setts',))
    with tempfile.TemporaryDirectory(prefix='gopro-ci-permissions-') as directory:
        probe = Path(directory) / 'unreadable'
        probe.touch()
        try:
            probe.chmod(0)
            if os.access(probe, os.R_OK):
                raise RuntimeError('Unreadable-file checks cannot run on this filesystem.')
        finally:
            probe.chmod(0o600)


def main(report):
    # The wrapper invokes python3 and bash through PATH. Select the same Python
    # as this runner and the OS Bash even if Homebrew provides another Bash.
    with tempfile.TemporaryDirectory(prefix='gopro-ci-tools-') as directory:
        tools = Path(directory)
        (tools / 'bash').symlink_to('/bin/bash')
        (tools / 'python3').symlink_to(sys.executable)
        original_path = os.environ.get('PATH', '')
        os.environ['PATH'] = str(tools) + os.pathsep + original_path
        os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
        os.environ['PYTHONOPTIMIZE'] = '0'
        sys.dont_write_bytecode = True
        try:
            check(report, 'Dependencies', check_environment)
            check(report, 'Bash syntax', lambda: run('bash', '-n', 'tools/recover_gopro_batch.sh'))
            before = snapshot()
            failed = False
            try:
                for suite in report['suites']:
                    if run_suite(suite, tools / (suite['script'] + '.json')):
                        failed = True
            finally:
                after = snapshot()
                changed = sorted(key for key in before.keys() | after.keys()
                                 if before.get(key) != after.get(key))
                if changed:
                    message = 'Tests changed checkout contents: ' + ', '.join(changed)
                    report['checks']['Checkout unchanged'] = {'status': 'failed', 'details': message}
                    raise RuntimeError(message)
                report['checks']['Checkout unchanged']['status'] = 'passed'
            if failed:
                raise RuntimeError('Recovery tests failed; see the test output above.')
            print('PASS: all recovery checks; checkout contents unchanged.', flush=True)
        finally:
            os.environ['PATH'] = original_path


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--summary-only':
        try:
            report = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            report = new_report()
            if os.environ.get('GOPRO_TEST_STEP_OUTCOME') == 'skipped':
                report['error'] = 'CI setup did not complete; tests did not run. See the failed setup step.'
            else:
                report['error'] = 'CI result report unavailable; test counts are unknown. Inspect the failed or interrupted step.'
                for suite in report['suites']:
                    suite['started'] = True
        summarize(report)
        sys.exit(0)
    report = new_report()
    exit_code = 0
    try:
        main(report)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        report['error'] = str(exc)
        exit_code = 1
        print(f'ERROR: {exc}', file=sys.stderr)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            print(exc.stderr, file=sys.stderr)
    finally:
        if os.environ.get('GOPRO_CI_REPORT'):
            Path(os.environ['GOPRO_CI_REPORT']).write_text(json.dumps(report), encoding='utf-8')
        else:
            summarize(report)
    sys.exit(exit_code)
