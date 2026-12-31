"""Host-only check of the security-scan workflow and its gate (#1230).

Reads .github/workflows/security-scan.yml, .github/dependabot.yml and
.semgrep/compose-rules.yml as text: the triggers and permissions, the action
pins and tool checksums, the five scan jobs, the Compose rules, the SARIF
upload and artifact that come before each gate, and the gate each job runs.
Then runs scripts/security_gate.py on small reports for each tool, and checks
that README.md and CONTRIBUTING.md describe the scans. The workflow's real
test is its own run on the pull request; this keeps its rules from drifting.
Standard library only; no Docker or stack needed.

Run: python3 scripts/tests/test_security_scan_workflow.py
"""
from pathlib import Path
import json
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / '.github/workflows/security-scan.yml'
DEPENDABOT = ROOT / '.github/dependabot.yml'
RULES = ROOT / '.semgrep/compose-rules.yml'
GATE = ROOT / 'scripts/security_gate.py'
JOBS = ('semgrep', 'osv-scanner', 'gitleaks', 'trivy-fs', 'trivy-image')
# Each job's gate call: the tool name and the report it reads.
GATES = {
    'semgrep': 'semgrep semgrep.json',
    'osv-scanner': 'osv osv.json',
    'gitleaks': 'gitleaks gitleaks.sarif',
    'trivy-fs': 'trivy trivy-fs.json',
    'trivy-image': 'trivy "trivy-image-$IMAGE.json"',
}
COMPOSE_RULES = (
    'rag-compose-privileged-service',
    'rag-compose-docker-socket-mount',
    'rag-compose-no-new-privileges-missing',
    'rag-compose-seccomp-or-selinux-disabled',
)


def code(text):
    """The text without its comment lines."""
    return '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))


def workflow():
    return code(WORKFLOW.read_text())


def top_block(text, key):
    """A top-level key's lines, its own line included."""
    lines = text.splitlines()
    start = lines.index(key + ':')
    block = [lines[start]]
    for line in lines[start + 1:]:
        if line and not line.startswith(' '):
            break
        block.append(line)
    return '\n'.join(line for line in block if line.strip()) + '\n'


def jobs(text):
    """Each job's text, by job id."""
    body = top_block(text, 'jobs').splitlines()[1:]
    found, name = {}, None
    for line in body:
        match = re.match(r'^  ([A-Za-z0-9_-]+):\s*$', line)
        if match:
            name = match.group(1)
            found[name] = []
        elif name is not None:
            found[name].append(line)
    return {key: '\n'.join(lines) + '\n' for key, lines in found.items()}


def steps(job_text):
    """Each step's text, in order."""
    out = []
    for line in job_text.splitlines():
        if re.match(r'^      - ', line):
            out.append([line])
        elif out and line.startswith('        '):
            out[-1].append(line)
        elif out and not line.startswith('      '):
            break
    return ['\n'.join(step) for step in out]


def permissions(job_text):
    lines = job_text.splitlines()
    start = lines.index('    permissions:')
    block = []
    for line in lines[start + 1:]:
        if not line.startswith('      '):
            break
        block.append(line.strip())
    return block


def rules():
    """The rule file's rules, by id, each as its text."""
    found, name = {}, None
    for line in code(RULES.read_text()).splitlines():
        match = re.match(r'^  - id: (\S+)\s*$', line)
        if match:
            name = match.group(1)
            found[name] = []
        elif name is not None:
            found[name].append(line)
    return {key: '\n'.join(lines) + '\n' for key, lines in found.items()}


def run_gate(tool, report):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'report.json'
        path.write_text(report if isinstance(report, str) else json.dumps(report))
        result = subprocess.run([sys.executable, str(GATE), tool, str(path)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True)
    return result.returncode, result.stdout + result.stderr


class WorkflowTests(unittest.TestCase):
    def test_s1_events_and_concurrency(self):
        text = workflow()
        self.assertIn('name: Security scan\n', text)
        self.assertEqual(top_block(text, 'on'),
                         'on:\n  pull_request:\n    branches: [develop]\n  push:\n    branches: [develop]\n')
        for event in ('pull_request_target', 'workflow_run', 'workflow_dispatch', 'schedule'):
            self.assertNotIn(event, text)
        self.assertEqual(top_block(text, 'concurrency'),
                         'concurrency:\n'
                         '  group: security-scan-${{ github.event.pull_request.number || github.ref }}\n'
                         '  cancel-in-progress: true\n')

    def test_s2_permissions_secrets_and_credentials(self):
        text = workflow()
        self.assertEqual(top_block(text, 'permissions'), 'permissions:\n  contents: read\n')
        self.assertNotIn('secrets.', text)
        self.assertNotIn('GITHUB_TOKEN', text)
        for name, job in jobs(text).items():
            with self.subTest(job=name):
                self.assertEqual(permissions(job), ['contents: read', 'security-events: write'])
                checkouts = [s for s in steps(job) if 'actions/checkout@' in s]
                self.assertEqual(len(checkouts), 1)
                self.assertIn('persist-credentials: false', checkouts[0])

    def test_s3_actions_pinned_to_commit_shas(self):
        uses = re.findall(r'uses: (\S+)(.*)', workflow())
        self.assertTrue(uses)
        for action, rest in uses:
            with self.subTest(action=action):
                self.assertRegex(action, r'^(actions|github)/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)?@[0-9a-f]{40}$')
                self.assertRegex(rest, r'^ # v\d+\.\d+\.\d+$')

    def test_s3_tools_pinned_by_digest_or_checksum(self):
        text = workflow()
        self.assertRegex(text, r'SEMGREP_IMAGE: semgrep/semgrep@sha256:[0-9a-f]{64}\n')
        self.assertNotRegex(text, r'semgrep/semgrep:')
        for name, job in jobs(text).items():
            downloads = [s for s in steps(job) if 'curl ' in s]
            for step in downloads:
                with self.subTest(job=name):
                    self.assertRegex(step, r'echo "\$[A-Z]+_SHA256  \$[a-z]+" \| sha256sum -c -')
                    self.assertLess(step.index('curl '), step.index('sha256sum -c -'))
                    after = step[step.index('sha256sum -c -'):]
                    self.assertTrue('tar -x' in after or 'chmod +x' in after)
                    var = re.search(r'echo "\$([A-Z]+_SHA256)', step).group(1)
                    self.assertRegex(job, r'      {}: [0-9a-f]{{64}}\n'.format(var))
        self.assertNotRegex(text, r'curl [^\n]*\| *(ba)?sh')

    def test_s4_dependabot_moves_the_action_pins(self):
        text = DEPENDABOT.read_text()
        self.assertIn('  - package-ecosystem: "github-actions"\n'
                      '    directory: "/"\n'
                      '    schedule:\n'
                      '      interval: "weekly"\n', text)
        for ecosystem in ('npm', 'docker', 'docker-compose'):
            self.assertIn('  - package-ecosystem: "{}"\n'.format(ecosystem), text)

    def test_s5_one_job_per_scan(self):
        found = jobs(workflow())
        self.assertEqual(tuple(found), JOBS)
        semgrep = found['semgrep']
        for config in ('p/default', 'p/python', 'p/javascript', 'p/typescript', 'p/dockerfile',
                       '.semgrep/compose-rules.yml'):
            self.assertIn('--config {}'.format(config), semgrep)
        self.assertIn('--metrics=off', semgrep)
        self.assertIn('-L api/requirements.txt -L mcp/requirements.txt -L ui/package-lock.json',
                      found['osv-scanner'])
        self.assertIn('fetch-depth: 0', found['gitleaks'])
        self.assertIn('gitleaks" git --redact', found['gitleaks'])
        self.assertIn('fs --scanners vuln,misconfig', found['trivy-fs'])
        image = found['trivy-image']
        self.assertIn('        image: [api, ui]\n', image)
        self.assertIn('fail-fast: false', image)
        self.assertIn('docker build -t "rag-docker-$IMAGE:scan" "./$IMAGE"', image)

    def test_s5a_compose_rules(self):
        found = rules()
        self.assertEqual(tuple(found), COMPOSE_RULES)
        for name, rule in found.items():
            with self.subTest(rule=name):
                self.assertIn('    languages: [yaml]\n', rule)
                self.assertIn('    severity: MEDIUM\n', rule)
                self.assertIn('      include: ["docker-compose*.yml"]\n', rule)
                self.assertIn('    message: ', rule)
                self.assertIn('services:', rule)
        self.assertIn('privileged: true', found['rag-compose-privileged-service'])
        self.assertIn('/var/run/docker\\.sock', found['rag-compose-docker-socket-mount'])
        self.assertIn('"no-new-privileges:true"', found['rag-compose-no-new-privileges-missing'])
        self.assertIn('(seccomp|label)[:=](unconfined|disable)',
                      found['rag-compose-seccomp-or-selinux-disabled'])

    def test_s6_s7_upload_and_artifact_before_each_gate(self):
        for name, job in jobs(workflow()).items():
            with self.subTest(job=name):
                names = steps(job)
                upload = [i for i, s in enumerate(names) if 'codeql-action/upload-sarif@' in s]
                artifact = [i for i, s in enumerate(names) if 'actions/upload-artifact@' in s]
                gate = [i for i, s in enumerate(names) if 'scripts/security_gate.py' in s]
                self.assertEqual((len(upload), len(artifact), len(gate)), (1, 1, 1))
                self.assertLess(upload[0], gate[0])
                self.assertLess(artifact[0], gate[0])
                self.assertEqual(gate[0], len(names) - 1)
                self.assertIn('python3 scripts/security_gate.py ' + GATES[name], names[gate[0]])
                for i in upload + artifact:
                    self.assertRegex(names[i], r"if: \$\{\{ !cancelled\(\) && hashFiles\(")
                self.assertIn('category: ', names[upload[0]])
                self.assertIn('name: security-scan-', names[artifact[0]])
        self.assertIn('category: trivy-image-${{ matrix.image }}', workflow())

    def test_scans_do_not_fail_on_findings(self):
        found = jobs(workflow())
        self.assertNotIn('--error', found['semgrep'])
        self.assertIn('--exit-code 0', found['gitleaks'])
        self.assertNotIn('--exit-code', found['trivy-fs'] + found['trivy-image'])
        self.assertIn('[ "$status" -ne 0 ] && [ "$status" -ne 1 ]', found['osv-scanner'])


class GateTests(unittest.TestCase):
    def test_semgrep(self):
        def report(severity):
            return {'results': [{'check_id': 'r', 'path': 'a.py', 'start': {'line': 3},
                                 'extra': {'severity': severity}}]}
        for severity in ('ERROR', 'HIGH', 'CRITICAL'):
            self.assertEqual(run_gate('semgrep', report(severity))[0], 1, severity)
        for severity in ('WARNING', 'MEDIUM', 'INFO', 'LOW'):
            self.assertEqual(run_gate('semgrep', report(severity))[0], 0, severity)
        status, out = run_gate('semgrep', report('ERROR'))
        self.assertIn('r a.py:3', out)
        self.assertEqual(run_gate('semgrep', {'results': []})[0], 0)

    def test_osv_score_then_rating(self):
        def report(score, rating):
            vuln = {'id': 'GHSA-1'}
            if rating is not None:
                vuln['database_specific'] = {'severity': rating}
            return {'results': [{'source': {'path': '/src/ui/package-lock.json'}, 'packages': [{
                'package': {'name': 'pkg', 'version': '1.0'},
                'vulnerabilities': [vuln],
                'groups': [{'ids': ['GHSA-1'], 'aliases': ['GHSA-1'], 'max_severity': score}]}]}]}
        self.assertEqual(run_gate('osv', report('7.0', None))[0], 1)
        self.assertEqual(run_gate('osv', report('9.8', 'LOW'))[0], 1)
        self.assertEqual(run_gate('osv', report('6.9', 'HIGH'))[0], 0)
        self.assertEqual(run_gate('osv', report('', 'HIGH'))[0], 1)
        self.assertEqual(run_gate('osv', report('', 'critical'))[0], 1)
        self.assertEqual(run_gate('osv', report('', 'MODERATE'))[0], 0)
        self.assertEqual(run_gate('osv', report('', None))[0], 0)
        status, out = run_gate('osv', report('', 'HIGH'))
        self.assertIn('GHSA-1 in pkg 1.0', out)
        self.assertEqual(run_gate('osv', {'results': []})[0], 0)

    def test_gitleaks_any_result_and_no_secret(self):
        secret = 'ghp_' + 'A' * 36
        report = {'runs': [{'results': [{
            'ruleId': 'github-pat', 'message': {'text': secret},
            'locations': [{'physicalLocation': {'artifactLocation': {'uri': 'a.env'},
                                                'region': {'startLine': 2, 'snippet': {'text': secret}}}}],
            'partialFingerprints': {'commitSha': '0123456789abcdef'}}]}]}
        status, out = run_gate('gitleaks', report)
        self.assertEqual(status, 1)
        self.assertIn('github-pat at a.env:2 (commit 0123456789ab)', out)
        self.assertNotIn(secret, out)
        self.assertEqual(run_gate('gitleaks', {'runs': [{'results': []}]})[0], 0)

    def test_trivy(self):
        def report(severity, status='FAIL'):
            return {'Results': [{'Target': 'api', 'Vulnerabilities': [
                {'VulnerabilityID': 'CVE-1', 'PkgName': 'p', 'InstalledVersion': '1', 'Severity': severity}],
                'Misconfigurations': [{'ID': 'DS-1', 'Title': 't', 'Status': status, 'Severity': 'LOW'}]}]}
        self.assertEqual(run_gate('trivy', report('HIGH'))[0], 1)
        self.assertEqual(run_gate('trivy', report('CRITICAL'))[0], 1)
        self.assertEqual(run_gate('trivy', report('MEDIUM'))[0], 0)
        misconf = {'Results': [{'Target': 'api/Dockerfile', 'Misconfigurations': [
            {'ID': 'DS-2', 'Title': 't', 'Status': 'FAIL', 'Severity': 'HIGH'}]}]}
        self.assertEqual(run_gate('trivy', misconf)[0], 1)
        misconf['Results'][0]['Misconfigurations'][0]['Status'] = 'PASS'
        self.assertEqual(run_gate('trivy', misconf)[0], 0)
        self.assertEqual(run_gate('trivy', {'Results': None})[0], 0)

    def test_unreadable_or_wrong_report(self):
        self.assertEqual(run_gate('trivy', 'not json')[0], 2)
        self.assertEqual(run_gate('osv', {'results': 'x'})[0], 2)
        self.assertEqual(run_gate('semgrep', [])[0], 2)
        missing = subprocess.run([sys.executable, str(GATE), 'trivy', '/nonexistent/report.json'],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(missing.returncode, 2)
        usage = subprocess.run([sys.executable, str(GATE), 'nope', 'x'],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(usage.returncode, 2)


class DocumentationTests(unittest.TestCase):
    def test_readme_section_and_link(self):
        readme = (ROOT / 'README.md').read_text()
        self.assertTrue('\n## Security scans\n' in readme, 'README.md has no "Security scans" section')
        verifying = readme.split('\n## Verifying a change\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('[Security scans](#security-scans)', verifying)
        section = readme.split('\n## Security scans\n', 1)[1].split('\n## ', 1)[0]
        for text in ('.github/workflows/security-scan.yml', '.semgrep/compose-rules.yml',
                     'scripts/security_gate.py', 'nosemgrep', 'osv-scanner.toml', 'effectiveUntil',
                     '.gitleaksignore', '.trivyignore', 'Dependabot') + JOBS:
            self.assertIn(text, section)

    def test_contributing_item(self):
        text = (ROOT / 'CONTRIBUTING.md').read_text()
        expectations = text.split('\n## Pull request expectations\n', 1)[1].split('\n## ', 1)[0]
        self.assertIn('README.md#security-scans', expectations)


if __name__ == '__main__':
    unittest.main()
