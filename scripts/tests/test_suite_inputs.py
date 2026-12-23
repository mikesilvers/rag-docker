"""Host-only checks of scripts/verify/suite_inputs.py and its map, suite_inputs.json (#1088).

On a re-review, the map decides which verify suites run again and which carry
their last result over, so a gap in it could let an untested change merge.

- The tool, run as the review runs it, on scratch git checkouts with a small
  map: each reason for a full run, each refusal to write a record, records that
  aren't the review's own, and results carried over a chain of evaluations.
- The real map: it lists all.sh's suites and every tracked file, and each suite's
  entry covers the tests the suite runs and the repository files those tests name.
  The README ("Suites carried over on a re-review") says what to do when one fails.

Needs git and a checkout. No Docker or stack needed.

Run: python3 scripts/tests/test_suite_inputs.py
"""
import ast
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / 'scripts/verify'
TOOL = VERIFY / 'suite_inputs.py'
REVIEW_SKILL = '.claude/skills/rag-pr-review-tests/SKILL.md'
LOGIN = 'reviewer'

spec = importlib.util.spec_from_file_location('suite_inputs', TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

GIT_ENV = {**{name: value for name, value in os.environ.items() if not name.startswith('GIT_')},
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
           'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.invalid',
           'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'}

ONE, TWO, THREE = '01_one', '02_two', '03_three'
SMALL_MAP = {
    'version': 1,
    'full_run': ['**/Dockerfile', '**/.env*', '**/docker-compose*.yml', 'scripts/verify/**', 'core/**'],
    'suites': {
        ONE: {'files': ['one.txt', 'shared.txt']},
        TWO: {'files': ['two.txt', 'shared.txt', 'wide/**']},
        THREE: {'files': ['three.txt'], 'also': ['wide/**'], 'refs': ['origin/main:base.txt']},
    },
    'no_suite': ['notes/**'],
}
SMALL_FILES = ('one.txt', 'two.txt', 'three.txt', 'shared.txt', 'base.txt', 'wide/w.txt', 'notes/n.md',
               'core/app.txt', 'core/Dockerfile')


def all_sh(suites):
    return '#!/bin/bash\nALL=({})\nexit 1\n'.format(' '.join(suites))


def sha(number):
    return '{:040x}'.format(number)


def run_log(results, code=None, verdict=None):
    """What a stack.sh run leaves in its log, for {suite: 'ok' or 'FAIL'}."""
    passed = 'FAIL' not in results.values()
    if code is None:
        code = 0 if passed else 1
    if verdict is None:
        verdict = 'All suites passed.' if passed else 'At least one suite failed.'
    lines = ['some suite output', '', '═' * 62, '  Summary  (12m05s)', '═' * 62]
    lines += ['  {:<4}  {}  (1m02s)'.format(result, suite) for suite, result in results.items()]
    return '\n'.join(lines + ['', '  ' + verdict, '', 'verify project removed', 'stack.sh exit={}'.format(code), ''])


class Scratch(unittest.TestCase):
    """A main checkout's tool and map in `main`, and the checkout under test in `tree`."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.main, self.tree = self.base / 'main', self.base / 'tree'
        self.main.mkdir()
        self.tree.mkdir()
        self.reviews, self.commits = [], 0
        self.build()

    def build(self):
        shutil.copy(TOOL, self.main)
        self.set_map(self.main, SMALL_MAP)
        for name in SMALL_FILES:
            self.write(name, 'first ' + name)
        self.write('scripts/verify/all.sh', all_sh(SMALL_MAP['suites']))
        self.set_map(self.tree / 'scripts/verify', SMALL_MAP)
        self.git('init', '-q')
        self.commit()
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

    def set_map(self, folder, data):
        (folder / 'suite_inputs.json').write_text(data if isinstance(data, str) else json.dumps(data))

    def write(self, name, text):
        path = self.tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(self, *arguments):
        return subprocess.run(['git', '-C', str(self.tree), *arguments], env=GIT_ENV, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', 'state')

    def change(self, name, text=None):
        self.write(name, text or 'changed {}'.format(self.commits))
        self.commit()

    def command(self, *arguments, env=None):
        return subprocess.run([sys.executable, str(self.main / 'suite_inputs.py'), *map(str, arguments)],
                              env=env or GIT_ENV, capture_output=True, text=True)

    def run_plan(self, *extra, mode='container', reviews=None, env=None):
        saved, out = self.base / 'reviews.json', self.base / 'plan.json'
        if reviews is None:
            reviews = json.dumps([self.reviews])
        saved.write_text(reviews)
        self.commits += 1
        self.head = sha(self.commits)
        result = self.command('plan', '--checkout', self.tree, '--reviews', saved, '--login', LOGIN, '--reviewed',
                              self.head, '--mode', mode, *extra, '--out', out, env=env)
        return result, json.loads(out.read_text()) if out.exists() else None

    def plan(self, *extra, **options):
        result, data = self.run_plan(*extra, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return data

    def record(self, log):
        """`log` is the text of the run's log, or None when there was no run."""
        out, arguments = self.base / 'record.json', []
        if log is not None:
            (self.base / 'run.log').write_text(log)
            arguments = ['--log', self.base / 'run.log']
        result = self.command('record', '--checkout', self.tree, '--plan', self.base / 'plan.json', *arguments, '--out', out)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(out.read_text())

    def post(self, line, body=None, **fields):
        """The recap of the last evaluated head, with the record on its second line."""
        if body is None:
            body = '\n'.join(filter(None, ['<!-- rag-pr-review:run:{} -->'.format(self.head), line, '## Recap']))
        self.reviews.append({'user': {'login': LOGIN}, 'body': body,
                             'submitted_at': '2026-01-01T00:00:{:02d}Z'.format(len(self.reviews)),
                             'html_url': 'https://example.invalid/recap-{}'.format(self.commits), **fields})

    def evaluate(self, *extra, failing=(), **options):
        """One whole evaluation: plan, the run it asks for, record and recap."""
        plan = self.plan(*extra, **options)
        names = [item['suite'] for item in plan['run']]
        log = run_log({name: 'FAIL' if name in failing else 'ok' for name in names}) if names else None
        self.saved = self.record(log)
        self.post(self.saved['record_line'])
        return plan

    def ran(self, plan):
        return [item['suite'] for item in plan['run']]

    def stored(self):
        return json.loads(tool.RECORD_LINE.fullmatch(self.saved['record_line']).group(1))

    def assertFull(self, plan, reason, suites=(ONE, TWO, THREE)):
        self.assertEqual(plan['decision'], 'full', plan)
        self.assertIn(reason, '\n'.join(plan['reasons']))
        self.assertEqual(plan['carried'], [])
        self.assertEqual(self.ran(plan), list(suites))


class PlanTests(Scratch):
    def test_first_evaluation_is_full_and_the_same_tree_then_runs_nothing(self):
        self.assertFull(self.evaluate(), 'no earlier recap')
        first = self.head
        plan = self.evaluate()
        self.assertEqual((plan['decision'], plan['run']), ('none', []))
        self.assertEqual({item['suite']: item['run'] for item in plan['carried']}, dict.fromkeys((ONE, TWO, THREE), first))
        self.assertEqual({entry['run'] for entry in self.stored()['suites'].values()}, {first})

    def test_only_the_suites_whose_inputs_changed_run(self):
        cases = {'one.txt': [ONE], 'two.txt': [TWO], 'shared.txt': [ONE, TWO], 'wide/w.txt': [TWO, THREE], 'notes/n.md': []}
        self.evaluate()
        for name, expected in cases.items():
            with self.subTest(name):
                self.change(name)
                plan = self.evaluate()
                self.assertEqual(self.ran(plan), expected)
                self.assertEqual(plan['decision'], 'subset' if expected else 'none')

    def test_mode_content_kind_and_removal_all_count_as_changes(self):
        self.evaluate()
        path = self.tree / 'one.txt'
        content = path.read_text()
        changes = {
            'executable': lambda: path.chmod(0o755),
            'link': lambda: (path.unlink(), path.symlink_to('two.txt')),
            'link target': lambda: (path.unlink(), path.symlink_to('three.txt')),
            'deleted on disk, still tracked': path.unlink,
            'restored': lambda: path.write_text(content),
        }
        for name, change in changes.items():
            with self.subTest(name):
                change()
                self.assertEqual(self.ran(self.evaluate()), [ONE])

    def test_a_link_is_hashed_as_its_target_and_never_followed(self):
        outside = self.base / 'outside.txt'
        outside.write_text('a')
        (self.tree / 'one.txt').unlink()
        (self.tree / 'one.txt').symlink_to(outside)
        self.evaluate()
        outside.write_text('b')
        self.assertEqual(self.evaluate()['decision'], 'none')

    def test_a_ref_counts_as_an_input(self):
        self.evaluate()
        before = self.git('rev-parse', 'HEAD')
        self.change('base.txt')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        self.git('reset', '-q', '--hard', before)
        self.assertEqual(self.ran(self.evaluate()), [THREE])
        self.git('update-ref', '-d', 'refs/remotes/origin/main')
        self.assertFull(self.evaluate(), 'git cat-file failed', suites=())

    def test_full_run_files_force_a_full_run(self):
        self.evaluate()
        for name in ('core/app.txt', 'core/Dockerfile', 'new/Dockerfile', 'deep/er/docker-compose.x.yml',
                     '.env.example', 'ui/.env.test', 'scripts/verify/lib.sh'):
            with self.subTest(name):
                self.change(name)
                self.assertFull(self.evaluate(), 'every suite depends on')

    def test_new_changed_and_removed_unmapped_files_force_a_full_run(self):
        self.evaluate()
        self.write('unknown.txt', 'not even committed')
        self.assertFull(self.evaluate(), "in no suite's list")
        self.assertEqual(self.evaluate()['decision'], 'none')
        self.change('unknown.txt')
        self.assertFull(self.evaluate(), "in no suite's list")
        (self.tree / 'unknown.txt').unlink()
        self.commit()
        self.assertFull(self.evaluate(), "in no suite's list")

    def test_a_new_suite_forces_a_full_run(self):
        self.evaluate()
        suites = [*SMALL_MAP['suites'], '04_four']
        self.change('scripts/verify/all.sh', all_sh(suites))
        plan = self.evaluate()
        self.assertFull(plan, "don't list the same suites", suites=())
        self.assertIsNone(self.saved['record_line'])
        self.set_map(self.tree / 'scripts/verify',
                     {**SMALL_MAP, 'suites': {**SMALL_MAP['suites'], '04_four': {'files': ['four.txt']}}})
        self.assertFull(self.evaluate(), 'has no record', suites)
        self.assertIsNotNone(self.saved['record_line'])
        self.change('scripts/verify/all.sh', all_sh(SMALL_MAP['suites']))
        self.set_map(self.tree / 'scripts/verify', SMALL_MAP)
        self.assertFull(self.evaluate(), 'the list of suites has changed')

    def test_a_suite_list_that_is_not_plain_text_forces_a_full_run(self):
        good = all_sh(SMALL_MAP['suites'])
        bad = ('', good + 'ALL+=(04_four)\n', good + good, 'ALL=($(ls))\n', 'ALL=(\n01_one\n)\n',
               all_sh([ONE, ONE, TWO, THREE]), 'ALL=()\n')
        for text in bad:
            with self.subTest(text):
                self.write('scripts/verify/all.sh', text)
                plan = self.plan()
                self.assertFull(plan, "suite list in the checkout's all.sh can't be read", suites=())
                self.assertFalse(plan['record_allowed'])

    def test_another_mode_forces_a_full_run(self):
        self.evaluate(mode='external-ollama')
        for mode in ('container', 'external-ollama+restart'):
            self.assertFull(self.plan(mode=mode), 'the last run used the mode external-ollama')
        self.assertEqual(self.plan(mode='external-ollama')['decision'], 'none')

    def test_another_tool_or_trusted_map_forces_a_full_run(self):
        self.evaluate()
        with open(self.main / 'suite_inputs.py', 'a') as out:
            out.write('# changed\n')
        self.assertFull(self.evaluate(), 'the tool or the map has changed')
        self.assertEqual(self.plan()['decision'], 'none')
        self.set_map(self.main, json.dumps(SMALL_MAP, indent=1))
        self.assertFull(self.plan(), 'the tool or the map has changed')

    def test_a_missing_or_invalid_map_forces_a_full_run_and_leaves_no_record(self):
        small = json.dumps(SMALL_MAP)
        one = {'files': ['one.txt']}

        def with_one(entry):
            return json.dumps({**SMALL_MAP, 'suites': {**SMALL_MAP['suites'], ONE: entry}})

        bad = ['', '[]', small[:-1] + ', "version": 1}', json.dumps({**SMALL_MAP, 'version': 2}),
               json.dumps({**SMALL_MAP, 'version': True}), json.dumps({**SMALL_MAP, 'extra': []}),
               json.dumps({**SMALL_MAP, 'suites': {}}), json.dumps({**SMALL_MAP, 'no_suite': 'notes/**'}),
               with_one([]), with_one({}), with_one({**one, 'extra': []}), with_one({'files': ['a', 'a']}),
               with_one({**one, 'refs': ['--help:x']}), with_one({**one, 'refs': ['no-colon']})]
        bad += [with_one({'files': [pattern]}) for pattern in
                ('/etc/x', '../x', 'a/../b', 'a\\b', 'a?', 'a[b]', 'a/**/b', 'a**', './a', 'a//b', 'a/', '')]
        for folder in (self.main, self.tree / 'scripts/verify'):
            for text in bad:
                with self.subTest(folder=folder.name, text=text[-90:]):
                    self.set_map(folder, text)
                    plan = self.plan()
                    self.assertFull(plan, '', suites=())
                    self.assertTrue(plan['reasons'])
                    self.assertFalse(plan['record_allowed'])
            (folder / 'suite_inputs.json').unlink()
            self.assertFull(self.plan(), 'is missing', suites=())
            self.set_map(folder, SMALL_MAP)

    def test_the_prs_map_can_add_inputs_and_take_none_away(self):
        pr_map = json.loads(json.dumps(SMALL_MAP))
        pr_map['full_run'] = ['added-full.txt']
        pr_map['no_suite'] = ['notes/**', 'two.txt', 'hidden.txt']
        pr_map['suites'][ONE] = {'files': ['added.txt']}
        pr_map['suites'][TWO] = {'files': ['two.txt']}
        self.set_map(self.tree / 'scripts/verify', pr_map)
        for name in ('added.txt', 'added-full.txt'):
            self.write(name, 'x')
        self.evaluate()
        for name, expected in {'one.txt': [ONE], 'shared.txt': [ONE, TWO], 'wide/w.txt': [TWO, THREE],
                               'two.txt': [TWO], 'added.txt': [ONE]}.items():
            with self.subTest(name):
                self.change(name)
                self.assertEqual(self.ran(self.evaluate()), expected)
        for name in ('core/app.txt', 'added-full.txt', 'hidden.txt'):
            with self.subTest(name):
                self.change(name)
                self.assertFull(self.evaluate(), 'every suite depends on')

    def test_a_file_git_ignores_that_a_build_reads_forces_a_full_run_and_is_never_shown(self):
        self.write('.gitignore', '.env\n.env.*\ndocker-compose.override.yml\nother.log\n')
        self.evaluate()
        self.write('other.log', 'ignored, and no build reads it')
        self.assertEqual(self.plan()['decision'], 'none')
        for name in ('.env', 'ui/.env.local', 'docker-compose.override.yml'):
            with self.subTest(name):
                self.write(name, 'PASSWORD=hunter2')
                plan = self.plan()
                self.assertFull(plan, 'a file git ignores', suites=())
                self.assertFalse(plan['record_allowed'])
                self.assertNotIn('hunter2', json.dumps(plan))
                self.assertIsNone(self.record(run_log({}))['record_line'])
                (self.tree / name).unlink()

    def test_what_is_not_a_plain_file_forces_a_full_run(self):
        self.evaluate()
        os.mkfifo(self.tree / 'one.pipe')
        (self.tree / 'one.txt').unlink()
        os.mkfifo(self.tree / 'one.txt')
        self.assertFull(self.plan(), 'is not a file or a link', suites=())
        (self.tree / 'one.txt').unlink()
        (self.tree / 'one.txt').mkdir()
        self.assertFull(self.plan(), 'is not a file or a link', suites=())
        (self.tree / 'one.txt').rmdir()
        (self.tree / 'wide/w.txt').unlink()
        (self.tree / 'wide').rmdir()
        (self.tree / 'wide').symlink_to('notes')
        self.assertFull(self.plan(), 'is not inside plain folders', suites=())

    @unittest.skipIf(os.geteuid() == 0, 'root reads every file')
    def test_an_unreadable_file_forces_a_full_run(self):
        self.evaluate()
        (self.tree / 'one.txt').chmod(0)
        self.assertFull(self.plan(), "can't be read", suites=())

    def test_git_reads_the_checkout_whatever_the_callers_environment(self):
        self.evaluate()
        env = {**GIT_ENV, 'GIT_DIR': '/nonexistent', 'GIT_WORK_TREE': '/', 'GIT_INDEX_FILE': '/nonexistent'}
        self.assertEqual(self.plan(env=env)['decision'], 'none')

    def test_a_folder_that_is_not_a_checkouts_root_forces_a_full_run(self):
        shutil.rmtree(self.tree / '.git')
        self.assertFull(self.plan(), 'git rev-parse failed', suites=())


class RecordInThePRTests(Scratch):
    def setUp(self):
        super().setUp()
        self.evaluate()
        self.good = self.reviews[0]
        self.lines = self.good['body'].split('\n')

    def test_the_latest_recap_must_hold_one_valid_record(self):
        run, record, rest = self.lines
        stored = self.stored()

        def line(**fields):
            return '<!-- rag-pr-review:suites {} -->'.format(json.dumps({**stored, **fields}))

        suite = stored['suites'][ONE]
        cases = {
            'none': ([run, rest], 'has no record'),
            'twice': ([run, record, record, rest], 'more than one'),
            'quoted below as well': ([run, record, rest, '> ' + record], 'more than one'),
            'third line': ([run, rest, record], 'out of place'),
            'before the marker': ([record, run, rest], "doesn't start with its marker"),
            'text after it': ([run, record + ' x', rest], 'out of place'),
            'not JSON': ([run, '<!-- rag-pr-review:suites {x} -->'], 'not valid JSON'),
            'a repeated key': ([run, record.replace('{"version":1', '{"version":1,"version":1', 1)], 'repeated'),
            'another version': ([run, line(version=2)], 'unexpected values'),
            'another field': ([run, line(extra=1)], 'unexpected fields'),
            'an unknown mode': ([run, line(mode='fast')], 'unexpected values'),
            'a short hash': ([run, line(full='ab')], 'unexpected values'),
            'no suites': ([run, line(suites={})], 'unexpected values'),
            'an unknown result': ([run, line(suites={ONE: {**suite, 'result': 'skipped'}})], 'unexpected values'),
            'another commit': ([run, line(reviewed=sha(99))], "isn't its recap's"),
            'an abbreviated marker': (['<!-- rag-pr-review:run:abc1234 -->', record], "doesn't start with its marker"),
        }
        for name, (lines, reason) in cases.items():
            with self.subTest(name):
                self.assertFull(self.plan(reviews=json.dumps([[{**self.good, 'body': '\n'.join(lines)}]])), reason)

    def test_windows_line_ends_and_unpaged_reviews_are_read(self):
        review = {**self.good, 'body': '\r\n'.join(self.lines)}
        self.assertEqual(self.plan(reviews=json.dumps([review]))['decision'], 'none')

    def test_only_the_latest_recap_counts(self):
        self.change('one.txt')
        self.plan()
        self.post(None)
        self.assertFull(self.plan(), 'the latest recap has no record')
        # The order of the list doesn't decide which one is the latest.
        self.reviews.reverse()
        self.assertFull(self.plan(), 'the latest recap has no record')

    def test_another_accounts_recap_never_counts(self):
        forged = {**self.good, 'user': {'login': 'someone-else'}}
        self.assertFull(self.plan(reviews=json.dumps([[forged]])), 'no earlier recap')
        later = {**forged, 'submitted_at': '2026-02-01T00:00:00Z', 'body': self.lines[0]}
        self.assertEqual(self.plan(reviews=json.dumps([[self.good, later, {**forged, 'user': None}]]))['decision'], 'none')

    def test_reviews_that_cannot_be_read_force_a_full_run(self):
        cases = {'': 'not valid JSON', '{}': 'not a list', '[[1]]': 'unexpected form', '[[]]': 'no earlier recap',
                 '[]': 'no earlier recap', json.dumps([[{**self.good, 'submitted_at': None}]]): 'no submission time',
                 json.dumps([[{**self.good, 'html_url': 'javascript:x'}]]): 'no link',
                 json.dumps([[self.good, self.good]]): 'the same submission time'}
        for reviews, reason in cases.items():
            with self.subTest(reason):
                self.assertFull(self.plan(reviews=reviews), reason)

    def test_a_run_whose_recap_is_gone_is_not_carried_over(self):
        self.change('one.txt')
        self.evaluate()
        del self.reviews[0]
        self.assertFull(self.plan(), 'is not on the PR')


class RecordTests(Scratch):
    def assertNoRecord(self, log, reason):
        saved = self.record(log)
        self.assertIsNone(saved['record_line'])
        self.assertIn(reason, saved['reason'])

    def test_each_run_stays_with_the_suite_it_came_from(self):
        self.evaluate()
        first = self.head
        self.change('one.txt')
        self.evaluate()
        second = self.head
        self.change('two.txt')
        plan = self.evaluate()
        third = self.head
        self.assertEqual(self.ran(plan), [TWO])
        self.assertEqual({item['suite']: (item['run'], item['link']) for item in plan['carried']},
                         {ONE: (second, 'https://example.invalid/recap-2'), THREE: (first, 'https://example.invalid/recap-1')})
        stored = self.stored()
        self.assertEqual({suite: entry['run'] for suite, entry in stored['suites'].items()},
                         {ONE: second, TWO: third, THREE: first})
        self.assertEqual((stored['last_full'], stored['reviewed']), (first, third))

    def test_the_recap_names_what_ran_and_what_carried_over(self):
        self.evaluate()
        self.assertEqual(self.saved['recap'], 'full run of 3 suites')
        self.assertIsNone(self.saved['carried_table'])
        link = '[`{}`](https://example.invalid/recap-1)'.format(self.head[:7])
        self.change('one.txt')
        self.evaluate()
        self.assertEqual(self.saved['recap'], 'ran `01_one`; carried over from {}: `02_two`, `03_three`'.format(link))
        self.assertIn('| `02_two` | {} |'.format(link), self.saved['carried_table'])
        self.assertNotIn('01_one', self.saved['carried_table'])
        self.evaluate()
        self.assertIn("none ran: no suite's inputs changed; carried over from", self.saved['recap'])

    def test_a_failed_suite_runs_again(self):
        self.evaluate()
        self.change('shared.txt')
        self.evaluate(failing=[ONE])
        self.assertEqual(self.stored()['suites'][ONE]['result'], 'FAIL')
        self.assertIn('(failed: `01_one`)', self.saved['recap'])
        plan = self.evaluate()
        self.assertEqual(plan['run'], [{'suite': ONE, 'why': 'it failed in the last record'}])
        self.assertEqual(self.evaluate()['decision'], 'none')

    def test_a_suite_that_failed_in_the_targeted_stage_runs_again(self):
        self.evaluate()
        plan = self.evaluate('--failed', ONE, THREE)
        self.assertEqual(self.ran(plan), [ONE, THREE])
        self.assertIn('targeted stage', plan['run'][0]['why'])

    def test_a_full_run_with_a_failure_leaves_no_record(self):
        self.evaluate(failing=[TWO])
        self.assertIsNone(self.saved['record_line'])
        self.assertIn('failed in the full run', self.saved['reason'])
        self.assertFull(self.plan(), 'has no record')

    def test_a_subset_that_grew_to_every_suite_is_a_full_run(self):
        self.evaluate()
        self.change('shared.txt')
        self.change('three.txt')
        self.assertFull(self.evaluate(), 'every suite has to run again')
        self.assertEqual(self.stored()['last_full'], self.head)

    def test_a_log_that_does_not_prove_the_planned_run_leaves_no_record(self):
        good = dict.fromkeys((ONE, TWO, THREE), 'ok')
        text = run_log(good)
        self.plan()
        cases = {
            None: 'there is no log',
            '': "doesn't end with",
            text.replace('stack.sh exit=0', ''): "doesn't end with",
            text + 'more\n': "doesn't end with",
            'stack.sh exit=0\n': 'has no summary',
            run_log({ONE: 'ok', TWO: 'ok'}): 'exactly the planned suites',
            run_log({**good, '04_four': 'ok'}): 'exactly the planned suites',
            text.replace('  ok    02_two', '  ok    01_one'): 'exactly the planned suites',
            text.replace('  ok    02_two', '  skip  02_two'): 'exactly the planned suites',
            run_log(good, code=1): 'disagree',
            run_log(good, verdict='At least one suite failed.'): 'disagree',
            run_log({**good, ONE: 'FAIL'}, code=0): 'disagree',
            run_log({**good, ONE: 'FAIL'}, verdict='All suites passed.'): 'disagree',
            text.split('  All suites')[0] + 'stack.sh exit=0\n': 'disagree',
            # An earlier summary, such as one a suite prints itself, is not the run's.
            text + run_log({ONE: 'ok'}): 'exactly the planned suites',
        }
        for log, reason in cases.items():
            with self.subTest(reason=reason, end=(log or '')[-60:]):
                self.assertNoRecord(log, reason)
        self.assertIsNotNone(self.record(run_log({ONE: 'ok'}) + text)['record_line'])

    def test_a_checkout_that_changed_after_the_plan_leaves_no_record(self):
        good = run_log(dict.fromkeys((ONE, TWO, THREE), 'ok'))
        self.plan()
        self.write('one.txt', 'edited during the run')
        self.assertNoRecord(good, 'changed after the plan')
        self.plan()
        self.git('commit', '-q', '--allow-empty', '-m', 'another commit')
        self.assertNoRecord(good, 'changed after the plan')
        self.plan()
        self.write('.gitignore', '.env\n')
        self.write('.env', 'X=1')
        self.assertNoRecord(good, 'a file git ignores')

    def test_a_plan_to_run_nothing_takes_no_log(self):
        self.evaluate()
        self.assertEqual(self.plan()['decision'], 'none')
        self.assertNoRecord(run_log({ONE: 'ok'}), 'said to run nothing')


class CommandLineTests(Scratch):
    def test_a_refused_command_leaves_no_plan(self):
        self.plan()
        result, data = self.run_plan('--failed', '09_unknown')
        self.assertEqual((result.returncode, data), (2, None), result.stderr)
        self.assertIn('names no suite', result.stderr)

    def test_the_result_must_be_outside_the_checkout_and_not_an_input(self):
        self.plan()
        common = ['plan', '--checkout', self.tree, '--login', LOGIN, '--reviewed', sha(1), '--mode', 'container']
        saved = self.base / 'reviews.json'
        for out in (self.tree / 'plan.json', saved):
            with self.subTest(out.name):
                self.assertEqual(self.command(*common, '--reviews', saved, '--out', out).returncode, 2)
        self.assertTrue(saved.exists())
        self.assertFalse((self.tree / 'plan.json').exists())
        short = [*common[:-3], 'abc1234', '--mode', 'container', '--reviews', saved, '--out', self.base / 'plan.json']
        self.assertEqual(self.command(*short).returncode, 2)
        self.assertFalse((self.base / 'plan.json').exists())

    def test_no_plan_means_no_record_and_an_old_one_is_removed(self):
        out = self.base / 'record.json'
        for text in (None, '', '[]', '{"version": 1}'):
            with self.subTest(text):
                out.write_text('an old record')
                plan = self.base / 'plan.json'
                plan.unlink(missing_ok=True)
                if text is not None:
                    plan.write_text(text)
                result = self.command('record', '--checkout', self.tree, '--plan', plan, '--out', out)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(out.exists())

    def test_the_commands_in_the_review_skill_are_ones_the_tool_takes(self):
        skill = (ROOT / REVIEW_SKILL).read_text().replace('\\\n', ' ')
        found = re.findall(r'suite_inputs\.py ((?:plan|record) --[^\n]*)', skill)
        self.assertEqual([command.split()[0] for command in found], ['plan', 'record'])
        for command in found:
            with self.subTest(command):
                command = command.replace('"$(gh api user --jq .login)"', LOGIN).replace('<mode>', 'container')
                options = tool.parse(shlex.split(re.sub(r'[\[\]]', '', re.sub(r'<([a-z-]+)>', r'\1', command))))
                self.assertEqual(str(options.checkout), 'bundle/merged')


# --- The real map ------------------------------------------------------------

TOKEN = re.compile(r'[A-Za-z0-9_.@-]+(?:/[A-Za-z0-9_.@-]+)*')
ROOT_NAMES = {'ROOT', 'REPO', 'REPO_ROOT', 'root', 'repo'}
# Suites name these in messages and checks; none runs them.
NOT_RUN = {'scripts/verify/all.sh', 'scripts/verify/stack.sh', 'scripts/verify/prepush.sh'}


class Tree:
    """The tracked files, and which of them a script or a test names."""

    def __init__(self):
        try:
            result = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], env=GIT_ENV, capture_output=True)
        except OSError:
            result = None
        if result is None or result.returncode != 0 or not result.stdout:
            raise AssertionError('this test needs git and a git checkout: it compares the map with the tracked files')
        self.files = sorted(os.fsdecode(name) for name in result.stdout.split(b'\0') if name)
        self.known = set(self.files)
        self.by_name, self.folders = {}, set()
        for path in self.files:
            self.by_name.setdefault(path.rsplit('/', 1)[-1], set()).add(path)
            while '/' in path:
                path = path.rsplit('/', 1)[0]
                self.folders.add(path)
        self.seen = {}

    def source(self, path):
        return (ROOT / path).read_text(encoding='utf-8', errors='replace')

    def python(self, path):
        """(string constants but docstrings, imported modules, paths joined with `/`)."""
        tree = ast.parse(self.source(path))
        skip = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
        strings, modules, joins, inner = [], set(), [], set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                strings.append(node.value)
            elif isinstance(node, ast.Import):
                modules.update(name.name.split('.')[0] for name in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split('.')[0])
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                inner.add(id(node.left))
                parts, start = [], node
                while isinstance(start, ast.BinOp) and isinstance(start.op, ast.Div):
                    value = start.right.value if isinstance(start.right, ast.Constant) else None
                    parts.insert(0, value if isinstance(value, str) else None)
                    start = start.left
                fixed = parts[:parts.index(None)] if None in parts else parts
                if fixed:
                    joins.append((id(node), '/'.join(fixed).strip('/'), self.is_root(start)))
        return strings, modules, [(path, root and key not in inner) for key, path, root in joins]

    @staticmethod
    def is_root(node):
        """Whether an expression is the repository root, as far as its name tells; self.root is a scratch folder."""
        if isinstance(node, ast.Name):
            return node.id in ROOT_NAMES
        if isinstance(node, ast.Attribute):
            return node.attr in ROOT_NAMES and not (isinstance(node.value, ast.Name) and node.value.id == 'self')
        return any(isinstance(child, ast.Name) and child.id == '__file__' for child in ast.walk(node))

    def named(self, token):
        """Every tracked file a name can mean."""
        name = re.sub(r'^(?:.*/)?\.\.?/', '', token)
        name = re.sub(r'^(?:REPO_ROOT|repo)/', '', name.strip('/')).rstrip('.')
        if name in self.known:
            return {name}
        if '/' in name:
            return {path for path in self.files if path.endswith('/' + name) or '/' in path and name.endswith('/' + path)}
        return self.by_name.get(name, set()) if '.' in name else set()

    def read(self, path):
        """(tracked files this file names, test or helper files it would run)."""
        if path in self.seen:
            return self.seen[path]
        if path.endswith('.py'):
            strings, modules, joins = self.python(path)
        else:
            strings = [line for line in self.source(path).splitlines() if not line.lstrip().startswith('#')]
            modules, joins = set(), []
        names = set().union(*(self.named(token) for text in strings for token in TOKEN.findall(text)))
        for joined, whole in joins:
            if joined in self.known:
                names.add(joined)
            elif joined in self.folders and whole:
                names.update(file for file in self.files if file.startswith(joined + '/'))
        runs = {folder + module + '.py' for module in modules for folder in ('scripts/tests/', 'scripts/verify/')} & self.known
        if path.startswith('scripts/verify/'):
            runs |= names | {'scripts/tests/' + module + '.py' for text in strings
                             for module in re.findall(r'\btest_[a-z0-9_]+', text)} & self.known
        runs = {name for name in runs if re.fullmatch(r'scripts/verify/[^/]+\.(?:sh|py)|scripts/tests/[^/]+\.(?:sh|py)', name)}
        self.seen[path] = names | runs, runs - NOT_RUN
        return self.seen[path]

    def suite(self, suite):
        """(the scripts and tests a suite runs, every tracked file they name)."""
        run, names, waiting = set(), set(), ['scripts/verify/{}.sh'.format(suite)]
        while waiting:
            path = waiting.pop()
            if path not in run:
                run.add(path)
                found, more = self.read(path)
                names |= found
                waiting.extend(more)
        return run, names


class RealMapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = Tree()
        cls.map = tool.load_map(VERIFY / 'suite_inputs.json', 'the map')
        cls.full = staticmethod(tool.matcher(cls.map['full_run']))
        cls.unread = staticmethod(tool.matcher(cls.map['no_suite']))
        cls.files = {suite: tool.matcher(entry['files']) for suite, entry in cls.map['suites'].items()}
        cls.also = {suite: tool.matcher(entry.get('also', [])) for suite, entry in cls.map['suites'].items()}

    def test_the_map_lists_the_suites_of_all_sh(self):
        self.assertEqual(list(self.map['suites']), tool.suites_of((VERIFY / 'all.sh').read_text()))

    def test_every_tracked_file_is_mapped(self):
        unmapped = [path for path in self.tree.files if not self.full(path) and not self.unread(path)
                    and not any(match(path) for match in self.files.values())]
        self.assertEqual(unmapped, [], 'add each to the suites that read it, or to no_suite when none does')

    def test_no_file_is_both_an_input_and_unread(self):
        both = [path for path in self.tree.files if self.unread(path)
                and (self.full(path) or any(match(path) for match in self.files.values()))]
        self.assertEqual(both, [])

    def test_each_suites_tests_and_the_files_they_name_are_its_inputs(self):
        for suite in self.map['suites']:
            run, names = self.tree.suite(suite)
            missing = sorted(path for path in run | names
                             if not (self.full(path) or self.files[suite](path) or self.also[suite](path)))
            with self.subTest(suite):
                self.assertEqual(missing, [], 'add each to this suite in scripts/verify/suite_inputs.json')

    def test_a_suite_that_opens_the_ui_has_all_of_it_as_input(self):
        # These suites name no ui/ file: they use the built pages in a browser.
        browsing = [suite for suite in self.map['suites']
                    if any('RAG_UI_BASE' in self.tree.source(path) for path in self.tree.suite(suite)[0]
                           if path.endswith('.sh'))]
        self.assertTrue({'06_ui', '22_ui_ingest'} <= set(browsing))
        for suite in browsing:
            with self.subTest(suite):
                self.assertEqual([path for path in self.tree.files if path.startswith('ui/')
                                  and not (self.full(path) or self.files[suite](path))], [])

    def test_the_search_finds_what_the_suites_run(self):
        # If the search stopped finding files, the test above would pass on nothing.
        expected = {
            '01_infrastructure': ['scripts/verify/16_api_paths.sh', 'scripts/tests/test_collector.py',
                                  'scripts/tests/test_suite_inputs.py'],
            '02_ingest': ['scripts/verify/08_overlap.sh', 'scripts/tests/test_mcp_delete.py'],
            '03_query': ['scripts/verify/11_retrieval.sh'],
            '04_goldstandard': ['scripts/verify/12_persistence.sh', 'scripts/verify/09_sampling.sh'],
            '05_transfer': ['scripts/verify/15_transfer_paths.sh', 'scripts/tests/test_distribution.py'],
            '07_settings': ['scripts/tests/test_settings_validation.py'],
        }
        for suite, files in expected.items():
            with self.subTest(suite):
                self.assertEqual(set(files) - self.tree.suite(suite)[0], set())
        self.assertIn('ui/src/App.tsx', self.tree.suite('01_infrastructure')[1])

    def test_every_container_mode_file_forces_a_full_run(self):
        skill = (ROOT / REVIEW_SKILL).read_text()
        patterns = re.findall(r"""grep -\w*E\w* '(\^[^'\n]*)'""", skill)
        self.assertEqual(len(patterns), 2, "the mode selector's two patterns aren't where this test looks for them")
        for pattern in patterns:
            rule = re.compile(pattern)
            matched = [path for path in self.tree.files if rule.search(path)]
            with self.subTest(pattern[:60]):
                self.assertTrue(matched)
                self.assertEqual([path for path in matched if not self.full(path)], [])


class RealMapChangeTests(Scratch):
    """Acceptance (#1088), with the real map, tool and file list, and short stand-ins for the files."""

    def build(self):
        self.real = tool.load_map(VERIFY / 'suite_inputs.json', 'the map')
        for name in ('suite_inputs.py', 'suite_inputs.json'):
            shutil.copy(VERIFY / name, self.main)
        for path in Tree().files:
            self.write(path, 'first')
        self.write('.gitignore', '')
        for name in ('all.sh', 'suite_inputs.json'):
            shutil.copy(VERIFY / name, self.tree / 'scripts/verify')
        self.git('init', '-q')
        self.commit()
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

    def test_a_ui_change_reruns_its_suites_and_a_shared_file_reruns_all(self):
        self.evaluate()
        for path in ('ui/src/App.tsx', 'ui/src/pages/AuditPage.tsx'):
            readers = [suite for suite, entry in self.real['suites'].items()
                       if tool.matcher(entry['files'] + entry.get('also', []))(path)]
            self.assertIn('06_ui', readers)
            self.change(path)
            plan = self.evaluate()
            with self.subTest(path):
                self.assertEqual((plan['decision'], self.ran(plan)), ('subset', readers))
                self.assertEqual({item['suite'] for item in plan['carried']}, set(self.real['suites']) - set(readers))
                self.assertTrue({'15_telemetry', '20_offline_model', '24_query_only'} <= {item['suite'] for item in plan['carried']})
        for path in ('docker-compose.yml', 'docker-compose.lan.yml', 'api/Dockerfile', 'ui/Dockerfile', 'mcp/Dockerfile',
                     'api/requirements.txt', 'mcp/requirements.txt', 'ui/package.json', '.env.example', 'ui/.env.test',
                     'scripts/verify/lib.sh', 'scripts/verify/06_ui.sh', 'ollama/entrypoint.sh', 'install-offline.sh',
                     'package-offline.sh', 'api/services/model_bundle.py', 'api/services/ollama_startup.py',
                     'proxy/ollama-relay.conf.template', 'scripts/check-external-ollama.sh', 'scripts/tests/test_llm_split.py',
                     'a-new-file.txt'):
            with self.subTest(path):
                self.change(path)
                self.assertFull(self.evaluate(), 'every suite depends on', self.real['suites'])


if __name__ == '__main__':
    unittest.main()
