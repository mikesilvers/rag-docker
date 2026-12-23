#!/usr/bin/env python3
"""Run one unittest file and fail closed on skips or empty discovery."""
import importlib.util
import io
import sys
import unittest
from pathlib import Path


def run_test_file(test_file):
    path = Path(test_file).resolve()
    if not path.is_file():
        return False, 'test file does not exist: {}'.format(path)
    sys.path.insert(0, str(path.parent))
    module_name = 'prepush_test_{}'.format(abs(hash(str(path))))
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            return False, 'could not load test module: {}'.format(path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        suite = unittest.defaultTestLoader.loadTestsFromModule(module)
    except (Exception, SystemExit) as error:
        return False, 'could not discover {}: {!r}'.format(path, error)

    count = suite.countTestCases()
    if count == 0:
        return False, 'no tests discovered in {}'.format(path)
    output = io.StringIO()
    result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
    details = output.getvalue()
    if result.skipped:
        skips = '; '.join('{}: {}'.format(test.id(), reason) for test, reason in result.skipped)
        details += 'Skipped tests are not accepted: {}\n'.format(skips)
    if not result.wasSuccessful() or result.skipped:
        return False, details or 'test run failed'
    return True, '{} tests passed'.format(count)


def main(argv):
    if len(argv) != 2:
        print('usage: prepush_runner.py TEST_FILE', file=sys.stderr)
        return 2
    ok, details = run_test_file(argv[1])
    if ok:
        print('PASS: {}'.format(Path(argv[1]).name))
        return 0
    print('FAIL: {}'.format(Path(argv[1]).name), file=sys.stderr)
    print(details, file=sys.stderr, end='' if details.endswith('\n') else '\n')
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
