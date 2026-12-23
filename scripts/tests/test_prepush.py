"""Host-only regressions for the stack-free pre-push gate (#506).

Run: python3 scripts/tests/test_prepush.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / 'scripts/verify'
sys.path.insert(0, str(VERIFY))
import prepush_cache  # noqa: E402
import prepush_runner  # noqa: E402


class ImageIdentityTests(unittest.TestCase):
    def test_unreadable_context_traversal_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            context = Path(temp)
            (context / 'Dockerfile').write_text('FROM python:3.11-slim\n')
            (context / 'requirements.txt').write_text('fastapi==1.0\n')
            unreadable = context / 'unreadable'
            unreadable.mkdir()
            scandir = prepush_cache.os.scandir

            def fail_unreadable(path):
                if Path(path).resolve() == unreadable.resolve():
                    raise OSError('unreadable context')
                return scandir(path)

            with patch.object(prepush_cache.os, 'scandir', side_effect=fail_unreadable):
                with self.assertRaisesRegex(OSError, 'unreadable context'):
                    prepush_cache.input_digest(context)

    def test_api_build_context_changes_get_a_new_image_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            context = Path(temp)
            dockerfile = context / 'Dockerfile'
            requirements = context / 'requirements.txt'
            source = context / 'main.py'
            dockerfile.write_text('FROM python:3.11-slim\n')
            requirements.write_text('fastapi==1.0\n')
            source.write_text('value = 1\n')
            first = prepush_cache.input_digest(context)
            self.assertEqual(len(first), 64)
            self.assertRegex(prepush_cache.image_tag(first), r'^rag-prepush-api:[0-9a-f]{24}$')
            dockerfile.write_text('FROM python:3.11\n')
            changed_dockerfile = prepush_cache.input_digest(context)
            self.assertNotEqual(changed_dockerfile, first)
            self.assertNotEqual(prepush_cache.image_tag(changed_dockerfile), prepush_cache.image_tag(first))
            dockerfile.write_text('FROM python:3.11-slim\n')
            requirements.write_text('fastapi==2.0\n')
            self.assertNotEqual(prepush_cache.input_digest(context), first)
            requirements.write_text('fastapi==1.0\n')
            source.write_text('value = 2\n')
            self.assertNotEqual(prepush_cache.input_digest(context), first)

    def test_dockerignored_entries_do_not_change_the_image_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            context = Path(temp)
            (context / 'Dockerfile').write_text('FROM python:3.11-slim\n')
            (context / 'requirements.txt').write_text('fastapi==1.0\n')
            (context / '.dockerignore').write_text('__pycache__/\n**/__pycache__/\n')
            (context / 'main.py').write_text('value = 1\n')
            root_cache = context / '__pycache__'
            nested_cache = context / 'package' / '__pycache__'
            root_cache.mkdir()
            nested_cache.mkdir(parents=True)
            (root_cache / 'module.pyc').write_bytes(b'first root cache')
            (nested_cache / 'module.pyc').write_bytes(b'first nested cache')
            first = prepush_cache.input_digest(context)
            (root_cache / 'module.pyc').write_bytes(b'changed root cache')
            (nested_cache / 'module.pyc').write_bytes(b'changed nested cache')
            (nested_cache / 'new.pyc').write_bytes(b'new ignored cache')
            self.assertEqual(prepush_cache.input_digest(context), first)
            (context / '.dockerignore').write_text(
                '__pycache__/\n**/__pycache__/\n*.tmp\n')
            self.assertNotEqual(prepush_cache.input_digest(context), first)
            rules_changed = prepush_cache.input_digest(context)
            (context / 'main.py').write_text('value = 2\n')
            self.assertNotEqual(prepush_cache.input_digest(context), rules_changed)

    def test_symlinks_are_hashed_without_following_their_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            context = base / 'api'
            context.mkdir()
            (context / 'Dockerfile').write_text('FROM python:3.11-slim\n')
            (context / 'requirements.txt').write_text('fastapi==1.0\n')
            target_a = base / 'target-a'
            target_b = base / 'target-b'
            target_a.write_text('not in the build context\n')
            target_b.write_text('also not in the build context\n')
            link = context / 'external-link'
            link.symlink_to(target_a)
            first = prepush_cache.input_digest(context)
            target_a.write_text('changed target outside the build context\n')
            self.assertEqual(prepush_cache.input_digest(context), first)
            link.unlink()
            link.symlink_to(target_b)
            self.assertNotEqual(prepush_cache.input_digest(context), first)

    def test_unsupported_context_entries_fail_closed(self):
        if not hasattr(os, 'mkfifo'):
            self.skipTest('FIFO entries are not supported on this platform')
        with tempfile.TemporaryDirectory() as temp:
            context = Path(temp)
            (context / 'Dockerfile').write_text('FROM python:3.11-slim\n')
            (context / 'requirements.txt').write_text('fastapi==1.0\n')
            os.mkfifo(context / 'unsupported-fifo')
            with self.assertRaisesRegex(ValueError, 'unsupported API build-context entry'):
                prepush_cache.input_digest(context)

    def test_image_tag_rejects_malformed_digests(self):
        for malformed in ('a' * 63, 'A' * 64, 'g' * 64):
            with self.subTest(digest=malformed[:8]):
                with self.assertRaisesRegex(ValueError, 'lowercase SHA-256'):
                    prepush_cache.image_tag(malformed)


class RunnerTests(unittest.TestCase):
    def test_runner_rejects_empty_discovery(self):
        with tempfile.TemporaryDirectory() as temp:
            test_file = Path(temp) / 'empty.py'
            test_file.write_text('# intentionally empty\n')
            ok, details = prepush_runner.run_test_file(test_file)
            self.assertFalse(ok)
            self.assertIn('no tests discovered', details)

    def test_runner_rejects_skipped_repository_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            test_file = Path(temp) / 'skipped.py'
            test_file.write_text(
                'import unittest\n'
                'class Checks(unittest.TestCase):\n'
                ' def test_repository(self): self.skipTest("repository mount missing")\n')
            ok, details = prepush_runner.run_test_file(test_file)
            self.assertFalse(ok)
            self.assertIn('repository mount missing', details)

    def test_runner_preserves_normal_success(self):
        with tempfile.TemporaryDirectory() as temp:
            test_file = Path(temp) / 'passing.py'
            test_file.write_text(
                'import unittest\n'
                'class Checks(unittest.TestCase):\n'
                ' def test_ok(self): self.assertTrue(True)\n')
            ok, details = prepush_runner.run_test_file(test_file)
            self.assertTrue(ok, details)

    def test_runner_rejects_module_system_exit_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            test_file = Path(temp) / 'exits.py'
            test_file.write_text('import sys\nsys.exit(0)\n')
            ok, details = prepush_runner.run_test_file(test_file)
            self.assertFalse(ok)
            self.assertIn('SystemExit(0)', details)


class GateIsolationTests(unittest.TestCase):
    def test_script_uses_only_its_content_addressed_image_and_isolated_container(self):
        text = (VERIFY / 'prepush.sh').read_text()
        cache = (VERIFY / 'prepush_cache.py').read_text()
        self.assertIn('rag-prepush-api:', cache)
        self.assertIn('docker image inspect', text)
        self.assertIn('org.rag.prepush.input-sha256', text)
        self.assertIn('--network none', text)
        self.assertIn('--mount "type=bind,source=$REPO_ROOT,target=/repo,readonly"', text)
        self.assertIn('--env RAG_TEST_API_DIR=/repo/api', text)
        self.assertNotRegex(text, r'\bdocker\s+compose\b')
        self.assertNotRegex(text, r'\bdocker\s+volume\b')
        self.assertNotRegex(text, r'--(?:tag|-t)(?:=|\s+)(?:rag-docker|rag-verify)')

    def test_script_discovers_implementation_checks_and_fails_closed(self):
        text = (VERIFY / 'prepush.sh').read_text()
        self.assertIn("-name 'test_*_implementation.py'", text)
        self.assertIn('no test_*_implementation.py files were discovered', text)
        self.assertIn('FAILURES=$((FAILURES + 1))', text)
        self.assertIn('exit 1', text)


DOCKER_STUB = r'''#!/usr/bin/env python3
"""Controlled docker shim for exercising prepush.sh without starting Docker."""
import json
import os
import subprocess
import sys

state = os.environ['PREPUSH_STUB_STATE']
args = sys.argv[1:]
with open(os.path.join(state, 'calls.jsonl'), 'a') as stream:
    stream.write(json.dumps(args) + '\n')
labels_path = os.path.join(state, 'labels.json')
if os.path.exists(labels_path):
    with open(labels_path) as stream:
        labels = json.load(stream)
else:
    labels = {}

if args[:2] == ['image', 'inspect']:
    image = args[-1]
    if image not in labels:
        raise SystemExit(1)
    print(labels[image])
elif args[0] == 'build':
    if os.environ.get('PREPUSH_STUB_FAIL_BUILD') == '1':
        print('stubbed build failure', file=sys.stderr)
        raise SystemExit(1)
    image = args[args.index('--tag') + 1]
    digest_label = args[args.index('--label') + 1]
    labels[image] = digest_label.split('=', 1)[1]
    with open(labels_path, 'w') as stream:
        json.dump(labels, stream)
elif args[0] == 'run':
    image_index = next(index for index, value in enumerate(args)
                       if value.startswith('rag-prepush-api:'))
    root = os.environ['PREPUSH_STUB_ROOT']
    command = [value.replace('/repo', root) for value in args[image_index + 1:]]
    environment = dict(os.environ, RAG_TEST_API_DIR=os.path.join(root, 'api'))
    raise SystemExit(subprocess.run(command, env=environment).returncode)
else:
    print('unexpected docker call: {}'.format(args), file=sys.stderr)
    raise SystemExit(97)
'''

PASSING_TEST = (
    'import unittest\n'
    'class Checks(unittest.TestCase):\n'
    '    def test_ok(self): self.assertTrue(True)\n'
    'if __name__ == "__main__": unittest.main()\n')


class GateRunTests(unittest.TestCase):
    """Exercise the shell gate against a fixture repository and a docker shim."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / 'repo'
        self.state = base / 'state'
        self.stub_bin = base / 'bin'
        for folder in (self.root / 'api', self.root / 'scripts/tests',
                       self.root / 'scripts/verify', self.state, self.stub_bin):
            folder.mkdir(parents=True)
        for name in ('prepush.sh', 'prepush_cache.py', 'prepush_runner.py'):
            shutil.copy(VERIFY / name, self.root / 'scripts/verify' / name)
        (self.root / 'api/Dockerfile').write_text('FROM python:3.12-slim\n')
        (self.root / 'api/requirements.txt').write_text('fastapi==1.0\n')
        (self.root / 'IMPLEMENTATION.md').write_text('# fixture\n')
        (self.root / 'scripts/tests/test_settings_validation.py').write_text(PASSING_TEST)
        (self.root / 'scripts/tests/test_fixture_implementation.py').write_text(PASSING_TEST)
        stub = self.stub_bin / 'docker'
        stub.write_text(DOCKER_STUB)
        stub.chmod(0o755)
        self.env = dict(os.environ)
        self.env.update({
            'PATH': '{}:{}'.format(self.stub_bin, self.env.get('PATH', '')),
            'PREPUSH_STUB_STATE': str(self.state),
            'PREPUSH_STUB_ROOT': str(self.root),
        })
        self.env.pop('RAG_TEST_API_DIR', None)

    def gate(self):
        calls_file = self.state / 'calls.jsonl'
        calls_file.unlink(missing_ok=True)
        result = subprocess.run(
            ['bash', str(self.root / 'scripts/verify/prepush.sh')],
            env=self.env, capture_output=True, text=True, timeout=120)
        calls = ([json.loads(line) for line in calls_file.read_text().splitlines()]
                 if calls_file.exists() else [])
        return result, calls

    def test_gate_runs_with_a_private_image_and_restricted_container(self):
        result, calls = self.gate()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('Pre-push gate passed', result.stdout)
        self.assertEqual(sorted({call[0] for call in calls}), ['build', 'image', 'run'])
        build = next(call for call in calls if call[0] == 'build')
        self.assertRegex(build[build.index('--tag') + 1], r'^rag-prepush-api:[0-9a-f]{24}$')
        run = next(call for call in calls if call[0] == 'run')
        self.assertIn('--rm', run)
        self.assertEqual(run[run.index('--network') + 1], 'none')
        self.assertIn('type=bind,source={},target=/repo,readonly'.format(self.root), run)
        self.assertIn('RAG_TEST_API_DIR=/repo/api', run)
        self.assertNotIn('compose', [call[0] for call in calls])
        self.assertNotIn('volume', [call[0] for call in calls])

    def test_gate_reuses_a_matching_image_then_rebuilds_for_changed_inputs(self):
        self.assertEqual(self.gate()[0].returncode, 0)
        cached, calls = self.gate()
        self.assertEqual(cached.returncode, 0, cached.stdout + cached.stderr)
        self.assertNotIn('build', [call[0] for call in calls])
        self.assertIn('API image cache matches this checkout', cached.stdout)
        (self.root / 'api/requirements.txt').write_text('fastapi==2.0\n')
        changed, calls = self.gate()
        self.assertEqual(changed.returncode, 0, changed.stdout + changed.stderr)
        self.assertIn('build', [call[0] for call in calls])
        self.assertIn('API image built for this checkout', changed.stdout)

    def test_gate_fails_when_no_implementation_checks_are_discovered(self):
        (self.root / 'scripts/tests/test_fixture_implementation.py').unlink()
        result, _ = self.gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('no test_*_implementation.py files were discovered', result.stderr)

    def test_gate_fails_before_docker_when_a_prerequisite_is_missing(self):
        (self.root / 'api/requirements.txt').unlink()
        result, calls = self.gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('pre-push prerequisites', result.stderr)
        self.assertEqual(calls, [])

    def test_gate_fails_when_an_embedded_copy_check_fails(self):
        (self.root / 'scripts/tests/test_fixture_implementation.py').write_text(
            PASSING_TEST.replace('self.assertTrue(True)', 'self.fail("copy drift")'))
        result, _ = self.gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('FAIL: embedded-copy check test_fixture_implementation.py',
                      result.stderr)

    def test_gate_fails_closed_on_skipped_or_empty_settings_checks(self):
        settings = self.root / 'scripts/tests/test_settings_validation.py'
        cases = (
            ('failed', PASSING_TEST.replace('self.assertTrue(True)',
                                            'self.fail("settings validation failed")')),
            ('skipped', PASSING_TEST.replace('self.assertTrue(True)',
                                             'self.skipTest("fixture skip")')),
            ('empty', '# no checks discovered\n'),
        )
        for name, contents in cases:
            with self.subTest(name=name):
                settings.write_text(contents)
                result, _ = self.gate()
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn('FAIL: repository-wide settings validation', result.stderr)

    def test_gate_fails_if_the_api_image_cannot_be_built(self):
        self.env['PREPUSH_STUB_FAIL_BUILD'] = '1'
        result, calls = self.gate()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('FAIL: API image build', result.stderr)
        self.assertNotIn('run', [call[0] for call in calls])


if __name__ == '__main__':
    unittest.main()
