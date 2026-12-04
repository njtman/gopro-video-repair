"""Standard-library test results for console output and optional CI reports."""
import json
import os
from pathlib import Path
import time
import unittest


def run_tests(test_class):
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_class)
    cases = {test.id(): {'name': test.id(), 'status': 'not_run', 'details': ''}
             for test in suite}
    report_path = os.environ.get('GOPRO_TEST_REPORT')

    def save():
        if report_path:
            Path(report_path).write_text(json.dumps({'cases': list(cases.values())}),
                                        encoding='utf-8')

    class Result(unittest.TextTestResult):
        def startTest(self, test):
            super().startTest(test)
            self.started = time.monotonic()

        def record(self, test, status, details=''):
            case = cases.setdefault(test.id(), {'name': test.id(),
                                               'status': 'not_run', 'details': ''})
            # A subtest failure or cleanup error must not become a later pass.
            if case['status'] != 'failed':
                case['status'] = status
            if details:
                case['details'] += details + '\n'
            case['seconds'] = time.monotonic() - getattr(self, 'started', time.monotonic())
            save()

        def addSuccess(self, test):
            super().addSuccess(test)
            self.record(test, 'passed')

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self.record(test, 'failed', self._exc_info_to_string(err, test))

        def addError(self, test, err):
            super().addError(test, err)
            self.record(test, 'failed', self._exc_info_to_string(err, test))

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self.record(test, 'skipped', reason)

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err is not None:
                self.record(test, 'failed', str(subtest) + '\n' +
                            self._exc_info_to_string(err, test))

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            self.record(test, 'skipped', 'Expected failure')

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            self.record(test, 'failed', 'Unexpected success of an expected failure')

    save()  # Preserve known unrun cases if execution is interrupted.
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    save()
    return 0 if result.wasSuccessful() else 1
