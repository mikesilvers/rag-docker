"""Host-only regressions for the stack-free pre-push gate (#506).

Run: python3 scripts/tests/test_prepush.py
"""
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
            with patch.object(prepush_cache.os, 'walk', side_effect=OSError('unreadable context')):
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


if __name__ == '__main__':
    unittest.main()
