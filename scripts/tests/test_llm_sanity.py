"""Does the sanity check judge the LLM's reply correctly? Mocked httpx, no model call.

scripts/verify/llm_sanity.py is the LLM pre-check all.sh runs before the LLM
suites (#119). Most cases come from PR #125's evaluation; the template,
line-count and whole-word cases test the tighter judgement of RD-55.
Suite 01 runs it in a container from the API image with the checkout mounted.

Run: python3 scripts/tests/test_llm_sanity.py (with the API's dependencies)
"""
import os
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

api_dir = os.environ.get('RAG_TEST_API_DIR')
sys.path.insert(0, api_dir or str(Path(__file__).resolve().parents[2] / 'api'))
import httpx

SCRIPT = str(Path(__file__).resolve().parents[2] / 'scripts' / 'verify' / 'llm_sanity.py')


def run_sanity(reply=None, post_error=None, status_error=None):
    """Runs llm_sanity.py as a script with httpx.post mocked. Returns the exit
    code from sys.exit(), or None when the script completed without exiting
    (the sensible case: it only prints)."""
    if post_error is not None:
        post = MagicMock(side_effect=post_error)
    else:
        resp = MagicMock()
        if status_error is not None:
            resp.raise_for_status.side_effect = status_error
        resp.json.return_value = {'message': {'content': reply}}
        post = MagicMock(return_value=resp)
    with patch.object(httpx, 'post', post):
        try:
            runpy.run_path(SCRIPT, run_name='__main__')
        except SystemExit as exc:
            return exc.code
    return None


class LlmSanityTests(unittest.TestCase):
    def test_sensible_reply_does_not_exit(self):
        self.assertIsNone(run_sanity(reply='Department managers approve all overtime requests.'))

    def test_keyword_check_is_case_insensitive(self):
        self.assertIsNone(run_sanity(reply='Department MANAGERS approve it.'))

    def test_reply_at_the_character_boundary_is_not_flagged_on_length_alone(self):
        # 600 chars exactly must not trip the `> MAX_CHARS` check.
        reply = 'manager: ' + 'a' * (600 - len('manager: '))
        self.assertEqual(len(reply), 600)
        self.assertIsNone(run_sanity(reply=reply))

    def test_empty_reply_is_degraded(self):
        self.assertEqual(run_sanity(reply=''), 1)

    def test_reply_missing_the_expected_word_is_degraded(self):
        self.assertEqual(run_sanity(reply='The finance team handles that.'), 1)

    def test_reply_over_the_character_limit_is_degraded(self):
        self.assertEqual(run_sanity(reply='manager ' + 'x' * 600), 1)

    def test_mostly_non_ascii_reply_is_degraded(self):
        self.assertEqual(run_sanity(reply='经理 经理 经理 经理 manager'), 1)

    def test_template_heading_line_is_degraded(self):
        for heading in ('### Instruction', '# Solution'):  # the fragments #119 recorded
            with self.subTest(heading=heading):
                reply = 'Department managers approve overtime.\n' + heading + '\nWrite a poem.'
                self.assertEqual(run_sanity(reply=reply), 1)

    def test_markdown_heading_passes(self):
        self.assertIsNone(run_sanity(reply='# Answer\nDepartment managers approve overtime.'))

    def test_special_token_fragment_is_degraded(self):
        self.assertEqual(run_sanity(reply='Department managers approve it.<|end|>'), 1)

    def test_more_than_three_lines_is_degraded(self):
        self.assertEqual(run_sanity(reply='\n'.join(['Managers approve overtime.'] * 4)), 1)

    def test_three_lines_pass(self):
        self.assertIsNone(run_sanity(reply='\n'.join(['Managers approve overtime.'] * 3)))

    def test_keyword_must_be_a_word(self):
        self.assertEqual(run_sanity(reply='Managerial staff approve overtime.'), 1)

    def test_connection_error_exits_2(self):
        self.assertEqual(run_sanity(post_error=httpx.ConnectError('nohost')), 2)

    def test_timeout_exits_2(self):
        self.assertEqual(run_sanity(post_error=httpx.ReadTimeout('slow')), 2)

    def test_http_error_status_exits_2(self):
        self.assertEqual(run_sanity(reply='irrelevant', status_error=RuntimeError('500 server error')), 2)

    def test_request_uses_zero_temperature_bounded_tokens_and_a_timeout(self):
        resp = MagicMock()
        resp.json.return_value = {'message': {'content': 'Department managers approve overtime.'}}
        post = MagicMock(return_value=resp)
        with patch.object(httpx, 'post', post):
            runpy.run_path(SCRIPT, run_name='__main__')
        _, kwargs = post.call_args
        self.assertEqual(kwargs['json']['options']['temperature'], 0)
        self.assertLessEqual(kwargs['json']['options']['num_predict'], 100)
        # Well under the API's own 300s synthesis timeout (#119): the sanity
        # check must fail fast, not hang as long as a real generation call.
        self.assertGreater(kwargs['timeout'], 0)
        self.assertLess(kwargs['timeout'], 300)


if __name__ == '__main__':
    unittest.main()
