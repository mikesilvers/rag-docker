"""Host-only checks of scripts/check_review_loop.py, the review loop check (#1205).

The coordinating session runs the check on a fix agent's work folder before it
evaluates the agent's PR. A check that passes a faked loop would let a dev-doc
nobody reviewed reach the PR, so these build scratch work repositories with
commit times set per commit and run the check as a command on them:

- a real loop of three documents passes, an edited review line and a restarted
  loop included, with --clean 2 and --clean 1;
- faked loops fail with the document, review and rule named: several reviews
  in one commit, a subject naming another review, a log time after its commit,
  a line with no sources, "no changes" reviews seconds apart, a review that
  records changes its commit doesn't make, a loop without its clean reviews,
  more than 5 reviews, a missing document, and a malformed line;
- the edges: a gap of exactly 60 s passes and 59 s fails, the gap runs from
  the review commit before it in any document, a last loop numbered with a
  hole, a document with no Review lines, and a review on two lines;
- "no changes" after the sources, a dash or in brackets counts as clean,
  "no changes elsewhere" and "with no changes to S2" don't;
- restarts: reviews after a Restart line, labelled with the restart or not,
  and an edit of a review line above a Restart line, pass; a Restart line with no reviews after it, or a review naming the wrong
  restart, fails; an impossible log time is a format failure;
- the default ref is read after a fetch from origin;
- usage errors and an unknown ref exit 2.

Needs git. No Docker or stack needed.

Run: python3 scripts/tests/test_check_review_loop.py
"""
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/check_review_loop.py'
TICKET = 'RD-7'
DOCS = ('analysis', 'specifications', 'implementation-plan')
START = 1766534400  # 2025-12-24T00:00:00Z


def git_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null')
    return env


def minute(epoch):
    return time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime(epoch))


class WorkRepo:
    """A scratch work repository with RD-7/ and commits at chosen times."""

    def __init__(self, path, home):
        self.path = Path(path)
        self.home = home
        self.now = START
        self.path.mkdir(parents=True, exist_ok=True)
        self.git('init', '-q', '-b', 'main')

    def git(self, *args, at=None):
        env = git_env(self.home)
        if at is not None:
            env['GIT_AUTHOR_DATE'] = env['GIT_COMMITTER_DATE'] = '@%d +0000' % at
        result = subprocess.run(
            ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
             '-C', str(self.path)] + list(args),
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        if result.returncode != 0:
            raise AssertionError('git %s failed: %s' % (args, result.stdout))
        return result.stdout

    def file(self, doc):
        return self.path / TICKET / ('%s.md' % doc)

    def write(self, doc, text):
        self.file(doc).parent.mkdir(exist_ok=True)
        self.file(doc).write_text(text)

    def append(self, doc, line):
        with self.file(doc).open('a') as handle:
            handle.write(line + '\n')

    def commit(self, subject, after=90):
        self.now += after
        self.git('add', '-A')
        self.git('commit', '-q', '-m', subject, at=self.now)

    def draft(self, doc):
        self.write(doc, '# %s %s\n\nBody line.\n\n## Review log\n\n' % (TICKET, doc))
        self.commit('%s: %s draft' % (TICKET, doc))

    def review(self, doc, k, text, change=None, m=0, after=90, line_at=None, subject=None,
               line_restart=True):
        """One review: optional body change, its log line, its own commit."""
        at = self.now + after
        if change:
            # The change replaces the document's body line, whatever it reads now.
            body = re.sub(r'^Body.*$', change, self.file(doc).read_text(), count=1, flags=re.M)
            self.file(doc).write_text(body)
        restart = ' after restart %d' % m if m else ''
        self.append(doc, '- Review %d%s (%s): %s' % (
            k, restart if line_restart else '', minute(line_at if line_at is not None else at),
            text))
        self.commit(subject or '%s: %s review %d%s' % (TICKET, doc, k, restart), after=after)


CHANGED = 're-read the issue and the analysis. P1: the body line was wrong; fixed.'
CLEAN = 'no changes (re-read the issue and the analysis)'


def real_loop(repo, docs=DOCS):
    for doc in docs:
        repo.draft(doc)
        repo.review(doc, 1, CHANGED, change='Body line, fixed.')
        repo.review(doc, 2, CLEAN)
        repo.review(doc, 3, CLEAN)


class CheckReviewLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / 'home'
        self.home.mkdir()
        self.repo = WorkRepo(Path(self.tmp.name) / 'work', self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def run_check(self, *args, repo=None, defaults=True):
        repo = repo or self.repo
        argv = [sys.executable, str(SCRIPT)] + list(args)
        if defaults:
            argv += ['--work-repo', str(repo.path), '--no-fetch', '--ref', 'main']
        result = subprocess.run(argv, env=git_env(self.home), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
        return result.returncode, result.stdout, result.stderr

    def assert_fails(self, expected, clean='2'):
        code, out, err = self.run_check(TICKET, '--clean', clean)
        self.assertEqual(code, 1, out + err)
        self.assertIn(expected, out)
        self.assertIn('FAIL %s:' % TICKET, out.splitlines()[-1])
        return out

    def test_real_loop_passes(self):
        real_loop(self.repo)
        for clean in ('2', '1'):
            code, out, err = self.run_check(TICKET, '--clean', clean)
            self.assertEqual(code, 0, out + err)
            self.assertIn('PASS %s: 9 reviews in 3 documents' % TICKET, out)
            self.assertIn('ok   analysis Review 2 (gap 90 s)', out)
            self.assertIn('gap floor 60 s', out.splitlines()[0])

    def test_one_clean_review_passes_with_clean_1_only(self):
        for doc in DOCS:
            self.repo.draft(doc)
            self.repo.review(doc, 1, CHANGED, change='Body line, fixed.')
            self.repo.review(doc, 2, CLEAN)
        self.assertEqual(self.run_check(TICKET, '--clean', '1')[0], 0)
        out = self.assert_fails('FAIL analysis loop: rule 5 (loop): the last loop does not end '
                                'with 2 review(s) with no changes')
        self.assertNotIn('Review 2: rule', out)

    def test_edited_line_and_restarted_loop_pass(self):
        real_loop(self.repo)
        # A later commit edits the clean review lines: edit pairs, not new reviews.
        path = self.repo.file('analysis')
        path.write_text(path.read_text().replace(CLEAN + '\n', CLEAN + ', and the plan)\n'))
        self.repo.commit('%s: analysis review 3 line fixed' % TICKET)
        # A scope change restarts the specifications loop.
        self.repo.append('specifications', '- Restart (%s): scope changed by the maintainer; '
                         'the count starts again at review 1.' % minute(self.repo.now + 30))
        self.repo.review('specifications', 1, CHANGED, change='Body line, rescoped.', m=1)
        self.repo.review('specifications', 2, CLEAN, m=1)
        self.repo.review('specifications', 3, CLEAN, m=1)
        code, out, err = self.run_check(TICKET, '--clean', '2')
        self.assertEqual(code, 0, out + err)
        self.assertIn('ok   specifications Review 3 after restart 1', out)
        self.assertIn('PASS %s: 12 reviews' % TICKET, out)

    def test_no_changes_after_the_sources_is_clean(self):
        sources_first = 're-read the issue, the analysis and S1-S4. No changes.'
        for doc in DOCS:
            self.repo.draft(doc)
            self.repo.review(doc, 1, CHANGED, change='Body line, fixed.')
            self.repo.review(doc, 2, 're-read the issue and the analysis; no changes')
            self.repo.review(doc, 3, sources_first)
        code, out, err = self.run_check(TICKET, '--clean', '2')
        self.assertEqual(code, 0, out + err)

    def test_no_changes_inside_other_text_is_not_clean(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, CLEAN)
        self.repo.review('implementation-plan', 3, 're-read the issue. P2 fixed; no changes elsewhere.')
        self.assert_fails('FAIL implementation-plan Review 3: rule 4 (change or pause): '
                          'records changes')
        self.assert_fails('FAIL implementation-plan loop: rule 5 (loop): the last loop does not '
                          'end with 2 review(s) with no changes')

    def test_other_clean_outcome_wordings_pass(self):
        # "No changes" as its own clause after a dash or in brackets, or with
        # "needed to this document", is a clean outcome.
        for doc in DOCS:
            self.repo.draft(doc)
            self.repo.review(doc, 1, CHANGED, change='Body line, fixed.')
            self.repo.review(doc, 2, 're-read the issue and the analysis \u2014 no changes')
            self.repo.review(doc, 3, 're-read the issue and S1-S4 (no changes)')
            self.repo.review(doc, 4, 're-read the issue and the plan; no changes needed to '
                             'this document.')
        code, out, err = self.run_check(TICKET, '--clean', '2')
        self.assertEqual(code, 0, out + err)
        self.assertIn('PASS %s: 12 reviews in 3 documents' % TICKET, out)

    def test_with_no_changes_inside_a_clause_is_not_clean(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, CLEAN)
        self.repo.review('implementation-plan', 3, 're-read the issue, with no changes to S2 '
                         'but P3 fixed')
        self.assert_fails('FAIL implementation-plan Review 3: rule 4 (change or pause): '
                          'records changes')

    def test_line_above_a_restart_edited_later_keeps_its_loop(self):
        # A commit after the Restart line edits the unlabelled Review 3 above it:
        # an edit of the first loop's review, not the restarted loop's Review 3.
        real_loop(self.repo)
        self.restart('specifications')
        self.repo.review('specifications', 1, CHANGED, change='Body line, rescoped.', m=1,
                         line_restart=False)
        self.repo.review('specifications', 2, CLEAN, m=1, line_restart=False)
        path = self.repo.file('specifications')
        lines = path.read_text().split('\n')
        old = [n for n, line in enumerate(lines) if line.startswith('- Review 3 (')]
        self.assertEqual(len(old), 1, lines)
        lines[old[0]] = lines[old[0]].replace(CLEAN, CLEAN[:-1] + ' and S1-S4)')
        path.write_text('\n'.join(lines))
        self.repo.commit('%s: specifications review 3 line fixed' % TICKET)
        self.repo.review('specifications', 3, CLEAN, m=1, line_restart=False)
        code, out, err = self.run_check(TICKET, '--clean', '2')
        self.assertEqual(code, 0, out + err)
        self.assertIn('ok   specifications Review 3 after restart 1', out)
        self.assertNotIn('rule 1', out)

    def restart(self, doc):
        self.repo.append(doc, '- Restart (%s): scope changed by the maintainer; the count '
                         'starts again at review 1.' % minute(self.repo.now + 30))
        self.repo.commit('%s: %s restart 1' % (TICKET, doc), after=30)

    def test_restart_without_its_label_on_the_line_passes(self):
        real_loop(self.repo)
        self.restart('specifications')
        self.repo.review('specifications', 1, CHANGED, change='Body line, rescoped.', m=1,
                         line_restart=False)
        self.repo.review('specifications', 2, CLEAN, m=1, line_restart=False)
        self.repo.review('specifications', 3, CLEAN, m=1, line_restart=False)
        code, out, err = self.run_check(TICKET, '--clean', '2')
        self.assertEqual(code, 0, out + err)
        self.assertIn('ok   specifications Review 3 after restart 1', out)

    def test_restart_with_no_reviews_after_it(self):
        real_loop(self.repo)
        self.restart('specifications')
        self.assert_fails('FAIL specifications loop: rule 5 (loop): no reviews after restart 1')

    def test_review_naming_the_wrong_restart(self):
        real_loop(self.repo)
        self.repo.review('analysis', 4, CLEAN, m=1)
        self.assert_fails('FAIL analysis Review 4 after restart 1: rule 5 (loop): names restart 1, '
                          'but 0 Restart line(s) come before it')

    def test_impossible_log_time_is_a_format_failure(self):
        real_loop(self.repo)
        self.repo.append('analysis', '- Review 4 (2026-13-01T10:00Z): ' + CLEAN)
        self.repo.commit('%s: analysis review 4' % TICKET)
        code, out, err = self.run_check(TICKET, '--clean', '2')
        self.assertEqual(code, 1, out + err)
        self.assertNotIn('Traceback', err)
        self.assertIn('FAIL analysis Review 4: rule format (format): time 2026-13-01T10:00Z is '
                      'not a valid UTC time', out)

    def test_several_reviews_in_one_commit(self):
        for doc in DOCS:
            self.repo.draft(doc)
            self.repo.review(doc, 1, CHANGED, change='Body line, fixed.')
        self.repo.append('analysis', '- Review 2 (%s): %s' % (minute(self.repo.now), CLEAN))
        self.repo.append('analysis', '- Review 3 (%s): %s' % (minute(self.repo.now), CLEAN))
        self.repo.commit('%s: analysis review 2' % TICKET)
        self.assert_fails('FAIL analysis Review 2: rule 1 (own commit): its commit')
        self.assert_fails('also adds Review 3')

    def test_subject_naming_another_review(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, CLEAN,
                         subject='%s: implementation-plan review 3' % TICKET)
        self.repo.review('implementation-plan', 3, CLEAN)
        self.assert_fails('FAIL implementation-plan Review 2: rule 1 (own commit): '
                          'its commit')

    def test_log_time_after_its_commit(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, CLEAN, line_at=self.repo.now + 90 + 120)
        self.repo.review('implementation-plan', 3, CLEAN)
        self.assert_fails('FAIL implementation-plan Review 2: rule 2 (time): log time')

    def test_line_with_no_sources(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, 'no changes')
        self.repo.review('implementation-plan', 3, CLEAN)
        self.assert_fails('FAIL implementation-plan Review 2: rule 3 (sources)')

    def test_clean_reviews_seconds_apart(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, CLEAN, after=20)
        self.repo.review('implementation-plan', 3, CLEAN, after=17)
        out = self.assert_fails('FAIL implementation-plan Review 2: rule 4 (change or pause): '
                                '"no changes" review committed 20 s after the review before it '
                                '(floor 60 s)')
        self.assertIn('FAIL implementation-plan Review 3: rule 4', out)

    def test_gap_floor_boundary(self):
        # A "no changes" review exactly at the floor passes; one second under it fails.
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, CLEAN, after=60)
        self.repo.review('implementation-plan', 3, CLEAN, after=60)
        code, out, err = self.run_check(TICKET, '--clean', '2')
        self.assertEqual(code, 0, out + err)
        self.assertIn('ok   implementation-plan Review 3 (gap 60 s)', out)

        under = WorkRepo(Path(self.tmp.name) / 'under', self.home)
        real_loop(under, DOCS[:2])
        under.draft('implementation-plan')
        under.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        under.review('implementation-plan', 2, CLEAN, after=60)
        under.review('implementation-plan', 3, CLEAN, after=59)
        code, out, err = self.run_check(TICKET, '--clean', '2', repo=under)
        self.assertEqual(code, 1, out + err)
        self.assertIn('FAIL implementation-plan Review 3: rule 4 (change or pause): '
                      '"no changes" review committed 59 s after', out)
        self.assertIn('ok   implementation-plan Review 2 (gap 60 s)', out)

    def test_clean_reviews_in_two_documents_seconds_apart(self):
        # The gap runs from the review commit before it in any document.
        for doc in DOCS[:2]:
            self.repo.draft(doc)
            self.repo.review(doc, 1, CHANGED, change='Body line, fixed.')
        self.repo.review('analysis', 2, CLEAN)
        self.repo.review('specifications', 2, CLEAN, after=20)
        self.repo.review('analysis', 3, CLEAN)
        self.repo.review('specifications', 3, CLEAN)
        real_loop(self.repo, DOCS[2:])
        out = self.assert_fails('FAIL specifications Review 2: rule 4 (change or pause): '
                                '"no changes" review committed 20 s after the review before it')
        self.assertIn('ok   analysis Review 2', out)
        self.assertNotIn('Review 3: rule', out)

    def test_last_loop_numbering_gap(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 3, CLEAN)
        self.repo.review('implementation-plan', 4, CLEAN)
        self.assert_fails('FAIL implementation-plan loop: rule 5 (loop): the last loop is '
                          'numbered 1, 3, 4, not 1, 2, ...')

    def test_document_with_no_review_lines(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.assert_fails('FAIL implementation-plan loop: rule 5 (loop): no Review lines')

    def test_review_on_two_lines(self):
        real_loop(self.repo)
        self.repo.append('analysis', '- Review 3 (%s): %s' % (minute(self.repo.now + 90), CLEAN))
        self.repo.commit('%s: analysis review 3' % TICKET)
        self.assert_fails('FAIL analysis Review 3: rule format (format): the review appears '
                          'on two lines')

    def test_changes_recorded_but_not_made(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED)
        self.repo.review('implementation-plan', 2, CLEAN)
        self.repo.review('implementation-plan', 3, CLEAN)
        self.assert_fails('FAIL implementation-plan Review 1: rule 4 (change or pause): '
                          'records changes, but its commit')

    def test_more_than_five_reviews(self):
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        for k in range(1, 5):
            self.repo.review('implementation-plan', k, CHANGED, change='Body line %d.' % k)
        self.repo.review('implementation-plan', 5, CLEAN)
        self.repo.review('implementation-plan', 6, CLEAN)
        self.assert_fails('FAIL implementation-plan loop: rule 5 (loop): 6 reviews in the last '
                          'loop (at most 5)')

    def test_missing_document(self):
        real_loop(self.repo, DOCS[:2])
        self.assert_fails('FAIL implementation-plan loop: rule 5 (loop): '
                          'RD-7/implementation-plan.md is missing at main')

    def test_malformed_review_line(self):
        real_loop(self.repo)
        self.repo.append('analysis', '- Review two (%s): %s' % (minute(self.repo.now + 90), CLEAN))
        self.repo.commit('%s: analysis review 4' % TICKET)
        self.assert_fails('rule format (format)')

    def test_default_ref_is_fetched_from_origin(self):
        origin = Path(self.tmp.name) / 'origin.git'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)],
                       env=git_env(self.home), check=True)
        real_loop(self.repo, DOCS[:2])
        self.repo.draft('implementation-plan')
        self.repo.review('implementation-plan', 1, CHANGED, change='Body line, fixed.')
        self.repo.review('implementation-plan', 2, CLEAN)
        self.repo.git('remote', 'add', 'origin', str(origin))
        self.repo.git('push', '-q', 'origin', 'main')
        checkout = Path(self.tmp.name) / 'checkout'
        subprocess.run(['git', 'clone', '-q', str(origin), str(checkout)],
                       env=git_env(self.home), check=True)
        # The last review reaches origin after the checkout was cloned.
        self.repo.review('implementation-plan', 3, CLEAN)
        self.repo.git('push', '-q', 'origin', 'main')

        stale = self.run_check(TICKET, '--clean', '2', '--work-repo', str(checkout),
                               '--no-fetch', defaults=False)
        self.assertEqual(stale[0], 1, stale[1] + stale[2])
        self.assertIn('FAIL implementation-plan loop: rule 5', stale[1])
        fresh = self.run_check(TICKET, '--clean', '2', '--work-repo', str(checkout),
                               defaults=False)
        self.assertEqual(fresh[0], 0, fresh[1] + fresh[2])
        self.assertIn('%s at origin/main' % TICKET, fresh[1])

    def test_usage_errors_and_unknown_ref_exit_2(self):
        real_loop(self.repo)
        for args in (('RD-x', '--clean', '2'), (TICKET,), (TICKET, '--clean', '3')):
            code, out, err = self.run_check(*args)
            self.assertEqual(code, 2, (args, out, err))
        code, out, err = self.run_check(TICKET, '--clean', '2', '--work-repo',
                                        str(self.repo.path), '--no-fetch', '--ref', 'nope',
                                        defaults=False)
        self.assertEqual(code, 2, out + err)
        self.assertIn('error: unknown ref nope', err)


if __name__ == '__main__':
    unittest.main()
