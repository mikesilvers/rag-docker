"""Host-only checks of scripts/verify/all.sh with docker and curl stubbed.

- The LLM pre-check (llm_sanity.py) runs only when a selected suite calls the
  LLM and RAG_SKIP_SLOW isn't 1 (#119); 27_telemetry counts only with
  RAG_VERIFY_TELEMETRY=1 (#1100).
- The summary gives each suite's elapsed time; the total line is unchanged (#1087).
- suite_inputs.py, which lets a re-review skip suites, can read that summary (#1088).

Each test runs a copy of all.sh, lib.sh, lock.sh and llm_sanity.py in a scratch
checkout, with stub suites, an empty fixtures.py, its own lock and fixtures
paths and no inherited RAG_* or COMPOSE_* variables. No Docker or stack needed.

Run: python3 scripts/tests/test_verify_all.py
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / 'scripts/verify'
sys.path.insert(0, str(VERIFY))
import suite_inputs

# Logs its arguments, and a marker when the script on stdin is llm_sanity.py;
# answers like the pre-check with STUB_SANITY_TEXT and STUB_SANITY_EXIT.
DOCKER = '''#!/usr/bin/env python3
import os, sys
data = sys.stdin.read()
marker = ' <llm_sanity.py' if 'Does the answer LLM' in data else ''
with open(os.environ['STUB_LOG'], 'a') as log:
    log.write(' '.join(sys.argv[1:]) + marker + '\\n')
print(os.environ.get('STUB_SANITY_TEXT', 'stub-model answers sensibly'))
sys.exit(int(os.environ.get('STUB_SANITY_EXIT', '0')))
'''
CURL = '#!/bin/sh\nprintf 200\n'
SUITE_LINE = re.compile(r'^  (ok    |FAIL  )(\S+)  \((\d+)m(\d\d)s\)$')
TOTAL_LINE = re.compile(r'^  Summary  \(\d+m\d\ds\)$')


def bash_array(name):
    """The words of `NAME=(...)` in all.sh."""
    found = re.findall(r'^' + name + r'=\(([^)]*)\)$', (VERIFY / 'all.sh').read_text(), re.M)
    assert len(found) == 1, name
    return found[0].split()


class AllShTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(os.path.realpath(temp.name))
        self.verify = self.root / 'checkout/scripts/verify'
        self.verify.mkdir(parents=True)
        for name in ('all.sh', 'lib.sh', 'lock.sh', 'llm_sanity.py'):
            shutil.copy(VERIFY / name, self.verify / name)
        (self.verify / 'fixtures.py').write_text('')
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        for tool, text in (('docker', DOCKER), ('curl', CURL)):
            (bin_dir / tool).write_text(text)
            (bin_dir / tool).chmod(0o755)
        self.log = self.root / 'stub.log'
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('RAG_', 'COMPOSE_'))}
        self.env.update({
            'PATH': '{}:{}'.format(bin_dir, os.environ['PATH']),
            'TMPDIR': str(self.root),
            'STUB_LOG': str(self.log),
            'COMPOSE_PROJECT_NAME': 'rag-verify',
            'RAG_API': 'http://localhost:9/api',
            'RAG_VERIFY_LOCK': str(self.root / 'verify.lock'),
            'RAG_FIXTURES': str(self.root / 'fixtures'),
        })

    def suite(self, name, status=0, sleep=0):
        (self.verify / (name + '.sh')).write_text(
            'echo "ran {}"\nsleep {}\nexit {}\n'.format(name, sleep, status))

    def run_all(self, *names, **env):
        return subprocess.run(['bash', str(self.verify / 'all.sh'), *names],
                              env={**self.env, **env}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)

    def prechecks(self):
        if not self.log.exists():
            return 0
        return sum(1 for line in self.log.read_text().splitlines() if line.endswith('<llm_sanity.py'))

    def test_suites_without_llm_work_skip_the_precheck(self):
        self.suite('07_settings')
        result = self.run_all('07')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.prechecks(), 0)
        self.assertIn('LLM pre-check skipped: no selected suite calls the LLM.', result.stdout)
        self.assertIn('ran 07_settings', result.stdout)

    def test_a_selected_llm_suite_runs_the_precheck_first(self):
        self.suite('03_query')
        self.suite('07_settings')
        for names in (('03',), ('07', '03')):
            with self.subTest(names=names, sanity='degraded'):
                self.log.unlink(missing_ok=True)
                result = self.run_all(*names, STUB_SANITY_EXIT='1', STUB_SANITY_TEXT='stub-model looks degraded')
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(self.prechecks(), 1)
                self.assertIn('stub-model looks degraded', result.stdout)
                self.assertIn('Restart it and run again', result.stdout)
                self.assertNotIn('ran ', result.stdout)
                self.assertNotIn('Building fixtures', result.stdout)
            with self.subTest(names=names, sanity='sensible'):
                self.log.unlink(missing_ok=True)
                result = self.run_all(*names)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.prechecks(), 1)
                self.assertNotIn('LLM pre-check skipped', result.stdout)
                self.assertIn('ran 03_query', result.stdout)

    def test_skip_slow_never_runs_the_precheck(self):
        self.suite('03_query')
        result = self.run_all('03', RAG_SKIP_SLOW='1')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.prechecks(), 0)
        self.assertNotIn('LLM pre-check skipped', result.stdout)
        self.assertIn('ran 03_query', result.stdout)

    def test_telemetry_suite_runs_the_precheck_only_with_telemetry_on(self):
        self.suite('27_telemetry')
        for env, expected in (({}, 0), ({'RAG_VERIFY_TELEMETRY': '0'}, 0), ({'RAG_VERIFY_TELEMETRY': '1'}, 1),
                              ({'RAG_VERIFY_TELEMETRY': '1', 'RAG_SKIP_SLOW': '1'}, 0)):
            with self.subTest(env=env):
                self.log.unlink(missing_ok=True)
                result = self.run_all('27_telemetry', **env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.prechecks(), expected)
                skipped = 'LLM pre-check skipped: no selected suite calls the LLM.' in result.stdout
                self.assertEqual(skipped, env.get('RAG_VERIFY_TELEMETRY') != '1', result.stdout)
                self.assertIn('ran 27_telemetry', result.stdout)

    def test_unmatched_suite_name_stops_before_the_precheck(self):
        self.suite('03_query')
        result = self.run_all('99')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.prechecks(), 0)
        self.assertIn('No suite matched: 99', result.stdout)
        self.assertNotIn('ran ', result.stdout)

    def test_degraded_precheck_in_external_mode_names_the_host_ollama(self):
        self.suite('03_query')
        result = self.run_all('03', RAG_VERIFY_EXTERNAL_OLLAMA='1', STUB_SANITY_EXIT='2',
                              STUB_SANITY_TEXT='no answer from stub-model')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.prechecks(), 1)
        self.assertIn('no answer from stub-model', result.stdout)
        self.assertIn('Restart the Ollama on this host', result.stdout)
        self.assertNotIn('docker compose restart ollama', result.stdout)
        self.assertNotIn('ran ', result.stdout)

    def test_llm_suites_are_suites_all_sh_runs(self):
        llm, every = bash_array('LLM_SUITES'), bash_array('ALL')
        self.assertTrue(llm)
        self.assertEqual([name for name in llm if name not in every], [])

    def test_summary_gives_each_suite_its_time(self):
        self.suite('07_settings', sleep=1)
        self.suite('03_query', status=1)
        result = self.run_all('07', '03')
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        total = [line for line in lines if 'Summary' in line]
        self.assertEqual(len(total), 1, result.stdout)
        self.assertRegex(total[0], TOTAL_LINE)
        rows = [SUITE_LINE.match(line) for line in lines if SUITE_LINE.match(line)]
        self.assertEqual([(m.group(1), m.group(2)) for m in rows], [('ok    ', '07_settings'), ('FAIL  ', '03_query')],
                         result.stdout)
        minutes, seconds = int(rows[0].group(3)), int(rows[0].group(4))
        self.assertGreaterEqual(minutes * 60 + seconds, 1)
        self.assertIn('At least one suite failed.', result.stdout)

    def test_the_suite_record_reads_what_all_sh_prints(self):
        # If the two formats drift apart, no evaluation writes a record again.
        names = ['07_settings', '18_lan']
        for name in names:
            self.suite(name)
        for status, expected in ((0, 'ok'), (1, 'FAIL')):
            with self.subTest(expected):
                self.suite('18_lan', status=status)
                result = self.run_all(*names)
                log = '{}\nverify project rag-verify removed\nstack.sh exit={}\n'.format(result.stdout, result.returncode)
                self.assertEqual(suite_inputs.read_log(log, names), {'07_settings': 'ok', '18_lan': expected})


if __name__ == '__main__':
    unittest.main()
