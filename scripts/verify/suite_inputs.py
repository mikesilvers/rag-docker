#!/usr/bin/env python3
"""Decides which verify suites a re-review must rerun, from what each suite reads (#1088).

    suite_inputs.py plan   --checkout DIR --reviews FILE --login NAME --reviewed SHA
                           --mode MODE [--failed SUITE ...] --out FILE
    suite_inputs.py record --checkout DIR --plan FILE [--log FILE] --out FILE

`plan` compares the checkout under test with the record in the PR's latest
rag-pr-review recap and decides `full`, `subset` or `none`. `record` checks the
run's log against the plan and writes the record for the next recap.

suite_inputs.json, next to this file, maps every tracked file. The copy in the
checkout under test can add inputs to it, never take one away, and that
checkout's copy of this tool is never run. Anything unknown, unmapped, missing
or unreadable gives a full run. An error this tool doesn't expect ends with exit
1 and no output file, which the review treats as a full run too.

Standard library only. "Suites carried over on a re-review" in README.md has the rules.
"""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

VERSION = 1
HERE = Path(__file__).resolve().parent
MAP_NAME = 'suite_inputs.json'
VERIFY_DIR = 'scripts/verify'
MODES = ('container', 'external-ollama', 'container+restart', 'external-ollama+restart')
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'[0-9a-f]{64}')
SUITE = re.compile(r'[0-9]{2}_[a-z0-9_]+')
REF = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_./-]*:[A-Za-z0-9_.][A-Za-z0-9_./-]*')
ALL_LINE = re.compile(r'\bALL\+?=.*')
RUN_MARKER = 'rag-pr-review:run:'
RECORD_MARKER = 'rag-pr-review:suites'
RUN_LINE = re.compile(r'<!-- rag-pr-review:run:([0-9a-f]{40}) -->')
RECORD_LINE = re.compile(r'<!-- rag-pr-review:suites (\{.*\}) -->')
SUMMARY = re.compile(r'  Summary  \([0-9]+m[0-9]{2}s\)')
RESULT = re.compile(r'  (ok  |FAIL)  (\S+)  \([0-9]+m[0-9]{2}s\)')
EXIT = re.compile(r'stack\.sh exit=([0-9]+)')
# Files git ignores that Compose or a build can still read. They may hold
# secrets and the record is public, so they are never hashed.
PRIVATE = re.compile(r'(?:.*/)?(?:\.env[^/]*|docker-compose[^/]*\.yml)', re.S)


class Problem(Exception):
    """A known reason why nothing can be carried over."""


class Refused(Exception):
    """A wrong command line: exit 2, no output file."""


# --- The map -----------------------------------------------------------------

def strict_json(text, what):
    """Parsed JSON; a repeated key or a constant such as NaN is an error."""
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError('a key is repeated')
        return result

    def constant(name):
        raise ValueError(name + ' is not allowed')

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError) as error:
        raise Problem('{} is not valid JSON: {}'.format(what, error))


def pattern_regex(pattern):
    """An exact path, or a glob: `**/` first, `/**` last, `**` alone, `*` inside a folder."""
    if pattern == '**':
        return re.compile('.*', re.S)
    body, before, after = pattern, '', ''
    if body.startswith('**/'):
        body, before = body[3:], '(?:.*/)?'
    if body.endswith('/**'):
        body, after = body[:-3], '/.*'
    parts = body.split('/')
    if re.search(r'[\\?\[\x00-\x1f]', pattern) or '**' in body or any(p in ('', '.', '..') for p in parts):
        raise Problem('the pattern {!r} is not allowed'.format(pattern))
    return re.compile(before + '[^/]*'.join(re.escape(piece) for piece in body.split('*')) + after, re.S)


def matcher(patterns):
    rules = [pattern_regex(pattern) for pattern in patterns]
    return lambda path: any(rule.fullmatch(path) for rule in rules)


def check_map(data, what):
    def strings(value, where):
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise Problem('{}: {} is not a list of strings'.format(what, where))
        if len(set(value)) != len(value):
            raise Problem('{}: {} has a repeated entry'.format(what, where))
        return value

    if not isinstance(data, dict) or set(data) != {'version', 'full_run', 'suites', 'no_suite'}:
        raise Problem('{}: unexpected fields'.format(what))
    if type(data['version']) is not int or data['version'] != VERSION:
        raise Problem('{}: unknown version'.format(what))
    for name in ('full_run', 'no_suite'):
        matcher(strings(data[name], name))
    if not isinstance(data['suites'], dict) or not data['suites']:
        raise Problem('{}: suites is not a filled object'.format(what))
    for suite, entry in data['suites'].items():
        if not SUITE.fullmatch(suite):
            raise Problem('{}: bad suite name {!r}'.format(what, suite))
        if not isinstance(entry, dict) or 'files' not in entry or not set(entry) <= {'files', 'also', 'refs'}:
            raise Problem('{}: unexpected fields in {}'.format(what, suite))
        for name in ('files', 'also'):
            matcher(strings(entry.get(name, []), suite + ' ' + name))
        for ref in strings(entry.get('refs', []), suite + ' refs'):
            if not REF.fullmatch(ref) or '..' in ref:
                raise Problem('{}: {} has the bad ref {!r}'.format(what, suite, ref))
    return data


def read_text(path, what):
    try:
        if path.is_symlink() or not path.is_file():
            raise Problem('{} is missing or not a plain file'.format(what))
        return path.read_bytes().decode('utf-8')
    except (OSError, UnicodeDecodeError) as error:
        raise Problem('{} can\'t be read: {}'.format(what, type(error).__name__))


def load_map(path, what):
    return check_map(strict_json(read_text(path, what), what), what)


def suites_of(text):
    """The names in all.sh's ALL=(...), read as text: the checkout's scripts are never run."""
    found = ALL_LINE.findall(text)
    match = re.fullmatch(r'ALL=\(([^()]*)\)', found[0].rstrip()) if len(found) == 1 else None
    names = match.group(1).split() if match else []
    if not names or len(set(names)) != len(names) or not all(SUITE.fullmatch(name) for name in names):
        raise Problem("the suite list in the checkout's all.sh can't be read")
    return names


def combine(trusted, tree, suites):
    """Both maps as one: the checkout's adds inputs, and only the trusted one says no_suite."""
    if set(suites) != set(tree['suites']):
        raise Problem("the checkout's all.sh and its map don't list the same suites")

    def union(*lists):
        return sorted(set().union(*lists))

    combined = {}
    for suite in suites:
        entries = [tree['suites'][suite], trusted['suites'].get(suite, {})]
        combined[suite] = {name: union(*(entry.get(name, []) for entry in entries))
                           for name in ('files', 'also', 'refs')}
    return {'full_run': union(trusted['full_run'], tree['full_run']), 'suites': combined,
            'no_suite': trusted['no_suite']}


# --- The checkout ------------------------------------------------------------

def git(checkout, *arguments):
    """git on the checkout and nothing else: the caller's GIT_* variables don't count."""
    env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    try:
        result = subprocess.run(['git', '-C', str(checkout), *arguments], env=env,
                                stdin=subprocess.DEVNULL, capture_output=True)
    except OSError as error:
        raise Problem('git can\'t run: {}'.format(type(error).__name__))
    if result.returncode != 0:
        raise Problem('git {} failed in the checkout'.format(arguments[0]))
    return result.stdout


def listed(checkout, *options):
    output = git(checkout, 'ls-files', '-z', *options)
    return {os.fsdecode(name) for name in output.split(b'\0') if name}


def checkout_root(checkout):
    top = os.fsdecode(git(checkout, 'rev-parse', '--show-toplevel')).rstrip('\n')
    if not os.path.samefile(top, checkout):
        raise Problem('--checkout is not the root of a git checkout')


def evaluated_commit(checkout):
    commit = git(checkout, 'rev-parse', '--verify', 'HEAD^{commit}').decode('ascii', 'replace').strip()
    if not SHA.fullmatch(commit):
        raise Problem("the checkout's commit can't be read")
    return commit


def file_identity(root, path):
    """(kind, SHA-256 of the content). A link is its target text, and is never followed."""
    parts = path.split('/')
    if path.startswith('/') or any(part in ('', '.', '..') for part in parts):
        raise Problem('{!r} is not a plain file'.format(path))
    full = os.path.join(str(root), path)
    try:
        folder = str(root)
        for part in parts[:-1]:
            folder = os.path.join(folder, part)
            if not stat.S_ISDIR(os.lstat(folder).st_mode):
                raise Problem('{!r} is not inside plain folders'.format(path))
        mode = os.lstat(full).st_mode
        if stat.S_ISLNK(mode):
            return 'link', hashlib.sha256(os.fsencode(os.readlink(full))).hexdigest()
        if not stat.S_ISREG(mode):
            raise Problem('{!r} is not a file or a link'.format(path))
        digest = hashlib.sha256()
        with open(full, 'rb') as source:
            for block in iter(lambda: source.read(1 << 20), b''):
                digest.update(block)
        return 'executable' if mode & stat.S_IXUSR else 'file', digest.hexdigest()
    except FileNotFoundError:
        return 'missing', ''
    except OSError as error:
        raise Problem('{!r} can\'t be read: {}'.format(path, type(error).__name__))


def digest_of(entries):
    """SHA-256 over (name, kind, content hash), each ended by a zero byte, in name order."""
    total = hashlib.sha256()
    for entry in sorted(entries, key=lambda item: [os.fsencode(field) for field in item]):
        for field in entry:
            total.update(os.fsencode(field) + b'\0')
    return total.hexdigest()


def scan(checkout):
    """(suites, hashes, commit) of the checkout as it is on disk; a Problem when it can't be trusted."""
    trusted_path = HERE / MAP_NAME
    trusted = load_map(trusted_path, 'the trusted map')
    tree = load_map(checkout / VERIFY_DIR / MAP_NAME, "the checkout's map")
    suites = suites_of(read_text(checkout / VERIFY_DIR / 'all.sh', "the checkout's all.sh"))
    mapping = combine(trusted, tree, suites)
    checkout_root(checkout)

    ignored = listed(checkout, '--others', '--ignored', '--exclude-standard')
    private = sorted(path for path in ignored if PRIVATE.fullmatch(path))
    if private:
        raise Problem('the checkout holds a file git ignores that a build can read: ' + ', '.join(map(repr, private)))
    files = listed(checkout) | listed(checkout, '--others', '--exclude-standard')
    identity = {path: file_identity(checkout, path) for path in files}

    forced = matcher(mapping['full_run'])
    unread = matcher(mapping['no_suite'])
    named = {suite: matcher(entry['files']) for suite, entry in mapping['suites'].items()}
    broad = {suite: matcher(entry['also']) for suite, entry in mapping['suites'].items()}
    full = [path for path in files
            if forced(path) or not (unread(path) or any(match(path) for match in named.values()))]
    hashes = {'full': digest_of([(path, *identity[path]) for path in full]),
              'tool': digest_of([(path.name, 'file', hashlib.sha256(path.read_bytes()).hexdigest())
                                 for path in (Path(__file__).resolve(), trusted_path)]),
              'suites': {}}
    for suite in suites:
        entries = [(path, *identity[path]) for path in files if named[suite](path) or broad[suite](path)]
        # Its own kind, so a ref can never stand in for a file of the same name.
        entries += [(ref, 'ref', hashlib.sha256(git(checkout, 'cat-file', 'blob', ref)).hexdigest())
                    for ref in mapping['suites'][suite]['refs']]
        hashes['suites'][suite] = digest_of(entries)
    return suites, hashes, evaluated_commit(checkout)


# --- The record in the PR ----------------------------------------------------

def check_record(record):
    fields = {'version', 'mode', 'reviewed', 'evaluated', 'last_full', 'full', 'tool', 'suites'}
    if not isinstance(record, dict) or set(record) != fields:
        raise Problem('the record has unexpected fields')

    def text(value, rule):
        return isinstance(value, str) and rule.fullmatch(value) is not None

    good = (type(record['version']) is int and record['version'] == VERSION and record['mode'] in MODES
            and all(text(record[name], SHA) for name in ('reviewed', 'evaluated', 'last_full'))
            and all(text(record[name], DIGEST) for name in ('full', 'tool'))
            and isinstance(record['suites'], dict) and record['suites'])
    if good:
        for suite, entry in record['suites'].items():
            good = good and text(suite, SUITE) and isinstance(entry, dict) and set(entry) == {'hash', 'result', 'run'} \
                and text(entry['hash'], DIGEST) and entry['result'] in ('ok', 'FAIL') and text(entry['run'], SHA)
    if not good:
        raise Problem('the record has unexpected values')
    return record


def recaps_of(reviews, login):
    """This account's recaps, oldest first: (time, lines, body, link)."""
    if not isinstance(reviews, list):
        raise Problem("the PR's reviews are not a list")
    if reviews and all(isinstance(page, list) for page in reviews):
        reviews = [review for page in reviews for review in page]
    found = []
    for review in reviews:
        if not isinstance(review, dict) or 'user' not in review or 'body' not in review:
            raise Problem("the PR's reviews have an unexpected form")
        user, body = review['user'], review['body']
        if not isinstance(user, dict) or user.get('login') != login or not isinstance(body, str) or RUN_MARKER not in body:
            continue
        try:
            when = datetime.strptime(review.get('submitted_at') or '', '%Y-%m-%dT%H:%M:%SZ')
        except (TypeError, ValueError):
            raise Problem('a recap has no submission time')
        link = review.get('html_url')
        if not isinstance(link, str) or not re.fullmatch(r'https://[^\s()<>|]+', link):
            raise Problem('a recap has no link')
        found.append((when, body.replace('\r\n', '\n').split('\n'), body, link))
    return sorted(found, key=lambda recap: recap[0])


def previous_record(reviews, login):
    """(record, link of its recap, {reviewed commit: link of its latest recap})."""
    recaps = recaps_of(reviews, login)
    if not recaps:
        raise Problem('the PR has no earlier recap')
    if len(recaps) > 1 and recaps[-1][0] == recaps[-2][0]:
        raise Problem('two recaps have the same submission time')
    links = {}
    for _, lines, _, link in recaps:
        marker = RUN_LINE.fullmatch(lines[0])
        if marker:
            links[marker.group(1)] = link
    _, lines, body, link = recaps[-1]
    marker = RUN_LINE.fullmatch(lines[0])
    if not marker:
        raise Problem("the latest recap doesn't start with its marker")
    if RECORD_MARKER not in body:
        raise Problem('the latest recap has no record')
    line = RECORD_LINE.fullmatch(lines[1]) if len(lines) > 1 else None
    if body.count(RECORD_MARKER) != 1 or not line:
        raise Problem('the latest recap has more than one record, or one out of place')
    record = check_record(strict_json(line.group(1), 'the record'))
    if record['reviewed'] != marker.group(1):
        raise Problem("the record's reviewed commit isn't its recap's")
    return record, link, links


# --- plan and record ---------------------------------------------------------

def make_plan(checkout, reviews, login, reviewed, mode, failed):
    plan = {'version': VERSION, 'decision': 'full', 'reasons': [], 'mode': mode, 'reviewed': reviewed,
            'evaluated': None, 'last_full': reviewed, 'run': [], 'carried': [], 'hashes': None,
            'record_allowed': False}
    try:
        suites, hashes, commit = scan(checkout)
    except Problem as problem:
        plan['reasons'].append(str(problem))
        return plan
    unknown = sorted(set(failed) - set(suites))
    if unknown:
        raise Refused('--failed names no suite of all.sh: ' + ', '.join(unknown))
    plan.update(evaluated=commit, hashes=hashes, record_allowed=True)

    reasons, record, links = plan['reasons'], None, {}
    try:
        record, _, links = previous_record(strict_json(read_text(reviews, 'the reviews file'), 'the reviews file'), login)
    except Problem as problem:
        reasons.append(str(problem))
    if record:
        if record['mode'] != mode:
            reasons.append('the last run used the mode {}, this one uses {}'.format(record['mode'], mode))
        if record['tool'] != hashes['tool']:
            reasons.append('the tool or the map has changed')
        if record['full'] != hashes['full']:
            reasons.append('a file that every suite depends on, or one in no suite\'s list, has changed')
        if set(record['suites']) != set(suites):
            reasons.append('the list of suites has changed')
    if not reasons:
        run, carried = [], []
        for suite in suites:
            old = record['suites'][suite]
            why = [text for text, applies in (
                ('its inputs changed', old['hash'] != hashes['suites'][suite]),
                ('it failed in the last record', old['result'] != 'ok'),
                ('it failed in this evaluation\'s targeted stage', suite in failed)) if applies]
            if why:
                run.append({'suite': suite, 'why': '; '.join(why)})
            elif old['run'] not in links:
                reasons.append('the recap of the run {} carries over from is not on the PR'.format(suite))
            else:
                carried.append({'suite': suite, 'hash': old['hash'], 'run': old['run'], 'link': links[old['run']]})
        if not reasons:
            plan.update(run=run, carried=carried, last_full=record['last_full'],
                        decision='none' if not run else 'subset' if carried else 'full')
            if plan['decision'] == 'full':
                reasons.append('every suite has to run again')
                plan['last_full'] = reviewed
    if plan['decision'] == 'full':
        plan.update(run=[{'suite': suite, 'why': 'full run'} for suite in suites], carried=[])
    return plan


def read_log(text, planned):
    """{suite: 'ok' or 'FAIL'} from the run's log; a Problem when it doesn't prove the planned run."""
    lines = [line.rstrip('\r') for line in text.split('\n')]
    while lines and not lines[-1].strip():
        lines.pop()
    ended = EXIT.fullmatch(lines[-1]) if lines else None
    if not ended:
        raise Problem("the log doesn't end with the run's exit code")
    starts = [number for number, line in enumerate(lines) if SUMMARY.fullmatch(line)]
    if not starts:
        raise Problem('the log has no summary')
    rest = lines[starts[-1] + 1:]
    if not rest or not re.fullmatch('═+', rest[0]):
        raise Problem('the summary is incomplete')
    results, position = [], 1
    while position < len(rest):
        match = RESULT.fullmatch(rest[position])
        if not match:
            break
        results.append((match.group(2), match.group(1).strip()))
        position += 1
    verdict = rest[position:position + 2]
    if sorted(name for name, _ in results) != sorted(planned):
        raise Problem("the summary doesn't list exactly the planned suites")
    passed = all(result == 'ok' for _, result in results)
    expected = '  All suites passed.' if passed else '  At least one suite failed.'
    if verdict != ['', expected] or passed != (int(ended.group(1)) == 0):
        raise Problem('the summary, its verdict and the exit code disagree')
    return dict(results)


def short(commit, link=None):
    return '[`{}`]({})'.format(commit[:7], link) if link else '`{}`'.format(commit[:7])


def recap_text(plan, results):
    """One line for the recap, and the table of the suites carried over."""
    def names(suites):
        return ', '.join('`{}`'.format(name) for name in suites)

    ran = [item['suite'] for item in plan['run']]
    if plan['decision'] == 'full':
        line = 'full run' + (' of {} suites'.format(len(ran)) if ran else '')
    elif plan['decision'] == 'none':
        line = 'none ran: no suite\'s inputs changed'
    else:
        line = 'ran {}'.format(names(ran))
    bad = [suite for suite in ran if (results or {}).get(suite) == 'FAIL']
    if bad:
        line += ' (failed: {})'.format(names(bad))
    runs = {}
    for item in plan['carried']:
        runs.setdefault((item['run'], item['link']), []).append(item['suite'])
    for (commit, link), suites in runs.items():
        line += '; carried over from {}: {}'.format(short(commit, link), names(suites))
    table = None
    if plan['carried']:
        rows = ['| Suite carried over | Its last run, at |', '|---|---|']
        rows += ['| `{}` | {} |'.format(item['suite'], short(item['run'], item['link'])) for item in plan['carried']]
        table = '\n'.join(rows)
    return line, table


def make_record(checkout, plan_path, log_path):
    plan = strict_json(read_text(plan_path, 'the plan'), 'the plan')
    if not isinstance(plan, dict) or plan.get('version') != VERSION:
        raise Problem('the plan is not one this tool wrote')
    planned = [item['suite'] for item in plan['run']]
    results, record_line, reason = None, None, None
    try:
        if not plan['record_allowed']:
            raise Problem('the plan allows no record: ' + '; '.join(plan['reasons']))
        if plan['decision'] == 'none':
            if log_path:
                raise Problem('the plan said to run nothing, but there is a log')
            results = {}
        elif not log_path:
            raise Problem('there is no log')
        else:
            results = read_log(read_text(log_path, 'the log'), planned)
        suites, hashes, commit = scan(checkout)
        if hashes != plan['hashes'] or commit != plan['evaluated']:
            raise Problem('the checkout changed after the plan')
        if sorted(planned + [item['suite'] for item in plan['carried']]) != sorted(suites):
            raise Problem("the plan doesn't cover every suite once")
        if plan['decision'] == 'full' and 'FAIL' in results.values():
            raise Problem('a suite failed in the full run')
        entries = {item['suite']: {'hash': item['hash'], 'result': 'ok', 'run': item['run']} for item in plan['carried']}
        entries.update({suite: {'hash': hashes['suites'][suite], 'result': result, 'run': plan['reviewed']}
                        for suite, result in results.items()})
        record = check_record({
            'version': VERSION, 'mode': plan['mode'], 'reviewed': plan['reviewed'], 'evaluated': commit,
            'last_full': plan['last_full'], 'full': hashes['full'], 'tool': hashes['tool'],
            'suites': {suite: entries[suite] for suite in suites}})
        record_line = '<!-- {} {} -->'.format(RECORD_MARKER, json.dumps(record, separators=(',', ':')))
    except Problem as problem:
        reason = str(problem)
    line, table = recap_text(plan, results)
    return {'version': VERSION, 'record_line': record_line, 'reason': reason, 'recap': line, 'carried_table': table}


# --- Command line ------------------------------------------------------------

def write_json(path, data):
    """Whole or not at all, so a half-written file is never read as a plan."""
    handle, temporary = tempfile.mkstemp(dir=str(path.parent), prefix='.suite-inputs-')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            json.dump(data, out, indent=2)
            out.write('\n')
        os.replace(temporary, str(path))
    except BaseException:
        os.unlink(temporary)
        raise


def prepare_out(out, checkout, inputs):
    """The old result goes first, so a failed command never leaves one that looks new."""
    real = out.resolve()
    if real == checkout or checkout in real.parents:
        raise Refused('--out must be outside the checkout')
    if any(path and path.resolve() == real for path in inputs):
        raise Refused('--out is also an input')
    if out.is_symlink() or out.exists():
        out.unlink()
    if not checkout.is_dir():
        raise Refused('--checkout is not a folder')


def parse(arguments):
    parser = argparse.ArgumentParser(description='Which verify suites must a re-review run? (#1088)', allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    plan = commands.add_parser('plan', allow_abbrev=False)
    record = commands.add_parser('record', allow_abbrev=False)
    for command in (plan, record):
        command.add_argument('--checkout', type=Path, required=True)
        command.add_argument('--out', type=Path, required=True)
    plan.add_argument('--reviews', type=Path, required=True)
    plan.add_argument('--login', required=True)
    plan.add_argument('--reviewed', required=True)
    plan.add_argument('--mode', choices=MODES, required=True)
    plan.add_argument('--failed', action='extend', nargs='+', default=[], metavar='SUITE')
    record.add_argument('--plan', type=Path, required=True)
    record.add_argument('--log', type=Path)
    return parser.parse_args(arguments)


def main(arguments=None):
    options = parse(arguments)
    checkout = options.checkout.resolve()
    try:
        if options.command == 'plan':
            prepare_out(options.out, checkout, [options.reviews])
            if not SHA.fullmatch(options.reviewed) or not options.login:
                raise Refused('--reviewed takes a full commit SHA, and --login a name')
            result = make_plan(checkout, options.reviews, options.login, options.reviewed, options.mode, options.failed)
        else:
            prepare_out(options.out, checkout, [options.plan, options.log])
            result = make_record(checkout, options.plan, options.log)
    except Refused as error:
        print('suite_inputs.py: {}'.format(error), file=sys.stderr)
        return 2
    except Problem as error:
        print('suite_inputs.py: no record: {}'.format(error), file=sys.stderr)
        return 1
    write_json(options.out, result)
    if options.command == 'plan':
        print('decision: ' + result['decision'])
        for reason in result['reasons']:
            print('reason: ' + reason)
        print('run: ' + (' '.join(item['suite'] for item in result['run']) or '-'))
        print('carried over: ' + (' '.join(item['suite'] for item in result['carried']) or '-'))
    else:
        print('record: ' + ('written' if result['record_line'] else 'none, ' + result['reason']))
        print('recap: ' + result['recap'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
