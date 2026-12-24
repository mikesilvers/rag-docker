#!/usr/bin/env python3
"""Check a fix agent's dev-doc review loops in the work repository (#1205).

A rag-fix agent writes three dev-docs in the private work repository, each
ending with a review log, and commits each review on its own. This reads the
work repository's history and refuses a loop that was faked: reviews sharing a
commit, a log time later than its commit, a line naming no sources, a review
that records changes its commit doesn't make, "no changes" reviews committed
seconds apart, or a loop without the clean reviews it needs. Agent or session
ids are never read: one fix agent writes every review in its loop.

Run it from the main checkout's develop, never from the branch being checked:

    python3 scripts/check_review_loop.py RD-<n> --clean <1|2>
        [--work-repo <path>] [--ref <ref>] [--no-fetch]

Exit 0 when every rule passes, 1 when any fails, 2 on a usage or git error.
Standard library only, Python 3.9 or newer.
"""
import argparse
import calendar
import os
import re
import subprocess
import sys
import time

DOCUMENTS = ('analysis', 'specifications', 'implementation-plan')
GAP_FLOOR_SECONDS = 60
MAX_REVIEWS = 5
RULE_NAMES = {
    '1': 'own commit',
    '2': 'time',
    '3': 'sources',
    '4': 'change or pause',
    '5': 'loop',
    'format': 'format',
}

LOG_RE = re.compile(r'^- (Review|Restart) ')
REVIEW_RE = re.compile(
    r'^- Review (\d+)( after restart (\d+))? '
    r'\((\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?Z)\): (.*)$')
KEY_RE = re.compile(r'^- Review (\d+)( after restart (\d+))? ')
SOURCES_RE = re.compile(r're-read\s+\S', re.IGNORECASE)
# "No changes" as a review's outcome: a clause of its own, at the start of the
# text or after a sentence or clause break ("re-read X and Y. No changes."),
# never "no changes elsewhere" or "with no changes" inside other text.
CLEAN_RE = re.compile(
    r'(?:^|[.;:]\s+|\(\s*|\u2014\s*)no changes'
    r'(?:\s+(?:needed|made|required))?(?:\s+to\s+(?:this|the)\s+[\w-]+)?'
    r'\s*(?:$|[.;,:()])', re.IGNORECASE)
COMMIT_MARK = '\x00COMMIT '


class GitError(Exception):
    pass


def label(key):
    m, k = key
    return 'Review %d after restart %d' % (k, m) if m else 'Review %d' % k


def key_of(match, restart=0):
    """(restart, k): the line's own `after restart <m>`, else the restart it sits in."""
    return (int(match.group(3)) if match.group(3) else restart, int(match.group(1)))


def parse_time(text):
    """The UTC time as an epoch, or None when it isn't a real time (2026-13-01)."""
    fmt = '%Y-%m-%dT%H:%M:%SZ' if text.count(':') == 2 else '%Y-%m-%dT%H:%MZ'
    try:
        return calendar.timegm(time.strptime(text, fmt))
    except ValueError:
        return None


def utc(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch))


class Repo:
    def __init__(self, path):
        self.path = path
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}

    def git(self, *args, check=True):
        result = subprocess.run(
            ['git', '-C', self.path] + list(args), env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, errors='replace')
        if check and result.returncode != 0:
            raise GitError('git %s: %s' % (args[0], result.stderr.strip() or 'failed'))
        return result


class Commit:
    def __init__(self, sha, epoch, subject):
        self.sha = sha
        self.epoch = epoch
        self.subject = subject
        self.added = []
        self.removed = []
        self.added_keys = []    # (key, line) for each Review line it adds
        self.removed_keys = []  # (key, line) for each Review line it removes


def annotate(commits, current):
    """Give each diff Review line its key.

    A log line after a restart may read `Review <k> after restart <m>` or just
    `Review <k>` below the `Restart` line. A line with no restart number takes
    the key of the same line in the current document, or else the restart its
    commit is in: the `Restart` lines added before it, in earlier commits and
    earlier in the same commit.
    """
    window = 0
    for commit in commits:
        start = window
        for line in commit.added:
            if line.startswith('- Restart '):
                window += 1
                continue
            match = KEY_RE.match(line)
            if match:
                commit.added_keys.append((current.get(line) or key_of(match, window), line))
        for line in commit.removed:
            if line.startswith('- Restart '):
                window -= 1
                continue
            match = KEY_RE.match(line)
            if match:
                commit.removed_keys.append((current.get(line) or key_of(match, start), line))


def read_commits(repo, ref, path):
    out = repo.git('log', '--reverse', '--no-color', '--no-ext-diff', '--no-renames',
                   '--unified=0', '--format=%x00COMMIT %H %ct %s', '-p', ref,
                   '--', path).stdout
    commits = []
    for chunk in out.split(COMMIT_MARK)[1:]:
        lines = chunk.split('\n')
        sha, epoch, subject = (lines[0].split(' ', 2) + [''])[:3]
        commit = Commit(sha, int(epoch), subject)
        for line in lines[1:]:
            if line.startswith('+') and not line.startswith('+++ '):
                commit.added.append(line[1:])
            elif line.startswith('-') and not line.startswith('--- '):
                commit.removed.append(line[1:])
        commits.append(commit)
    return commits


class Review:
    def __init__(self, doc, key, line_time, text):
        self.doc = doc
        self.key = key
        self.time = line_time
        self.text = text
        self.clean = bool(CLEAN_RE.search(text))
        self.own = None
        self.gap = None


def check(ticket, clean_needed, repo, ref):
    """Return (output lines, failure count, review count)."""
    failures = []

    def fail(doc, where, rule, detail):
        failures.append((doc, where, rule, detail))

    folder = ticket
    paths = ['%s/%s.md' % (folder, doc) for doc in DOCUMENTS]
    order = {}
    out = repo.git('log', '--reverse', '--format=%H', '--no-renames', ref, '--', *paths).stdout
    for index, sha in enumerate(out.split()):
        order[sha] = index

    reviews = {}
    histories = {}
    restarts = {}
    for doc, path in zip(DOCUMENTS, paths):
        reviews[doc] = []
        if repo.git('cat-file', '-e', '%s:%s' % (ref, path), check=False).returncode != 0:
            fail(doc, 'loop', '5', '%s is missing at %s' % (path, ref))
            continue
        text = repo.git('show', '%s:%s' % (ref, path)).stdout
        commits = read_commits(repo, ref, path)
        histories[doc] = commits
        current = {}
        seen = set()
        restarts[doc] = 0
        for line in text.split('\n'):
            if line.startswith('- Restart '):
                restarts[doc] += 1
                continue
            if not line.startswith('- Review '):
                continue
            match = REVIEW_RE.match(line)
            if not match:
                fail(doc, line[:40], 'format', 'not "- Review <k>[ after restart <m>] (<UTC>): <text>"')
                continue
            key = key_of(match, restarts[doc])
            if key in seen:
                fail(doc, label(key), 'format', 'the review appears on two lines')
                continue
            seen.add(key)
            line_time = parse_time(match.group(4))
            if line_time is None:
                fail(doc, label(key), 'format', 'time %s is not a valid UTC time' % match.group(4))
                continue
            if key[0] != restarts[doc]:
                fail(doc, label(key), '5', 'names restart %d, but %d Restart line(s) come before it'
                     % (key[0], restarts[doc]))
            current[line] = key
            reviews[doc].append(Review(doc, key, line_time, match.group(5)))

        annotate(commits, current)

        for review in reviews[doc]:
            check_review(ticket, doc, review, commits, fail)

    all_reviews = sorted((r for doc in DOCUMENTS for r in reviews[doc] if r.own is not None),
                         key=lambda r: order.get(r.own.sha, -1))
    for position, review in enumerate(all_reviews):
        index = order.get(review.own.sha, -1)
        before = [r for r in all_reviews[:position] if order.get(r.own.sha, -1) <= index]
        if before:
            review.gap = review.own.epoch - before[-1].own.epoch
        else:
            earlier = [c for c in histories[review.doc] if order.get(c.sha, -1) < index]
            if earlier:
                review.gap = review.own.epoch - earlier[-1].epoch
        if review.clean:
            if review.gap is None:
                fail(review.doc, label(review.key), '4',
                     '"no changes" review with no earlier commit to measure its gap from')
            elif review.gap < GAP_FLOOR_SECONDS:
                fail(review.doc, label(review.key), '4',
                     '"no changes" review committed %d s after the review before it '
                     '(floor %d s)' % (review.gap, GAP_FLOOR_SECONDS))

    for doc in DOCUMENTS:
        if doc not in histories:
            continue
        if not reviews[doc]:
            fail(doc, 'loop', '5', 'no Review lines')
            continue
        # The last loop is the one the last Restart line opened (none: the first).
        last = restarts[doc]
        loop = [r for r in reviews[doc] if r.key[0] == last]
        if not loop:
            fail(doc, 'loop', '5', 'no reviews after restart %d' % last)
            continue
        numbers = [r.key[1] for r in loop]
        if numbers != list(range(1, len(loop) + 1)):
            fail(doc, 'loop', '5', 'the last loop is numbered %s, not 1, 2, ...'
                 % ', '.join(str(n) for n in numbers))
        if len(loop) > MAX_REVIEWS:
            fail(doc, 'loop', '5', '%d reviews in the last loop (at most %d)' % (len(loop), MAX_REVIEWS))
        tail = loop[-clean_needed:]
        if len(loop) < clean_needed or not all(r.clean for r in tail):
            fail(doc, 'loop', '5', 'the last loop does not end with %d review(s) with no changes'
                 % clean_needed)

    lines = []
    count = 0
    for doc in DOCUMENTS:
        own = [f for f in failures if f[0] == doc]
        for review in reviews[doc]:
            count += 1
            mine = [f for f in own if f[1] == label(review.key)]
            if mine:
                lines.extend(format_failure(f) for f in mine)
            else:
                gap = '' if review.gap is None else ' (gap %d s)' % review.gap
                lines.append('ok   %s %s%s' % (doc, label(review.key), gap))
        labels = {label(r.key) for r in reviews[doc]}
        lines.extend(format_failure(f) for f in own if f[1] not in labels)
    return lines, len(failures), count


def format_failure(failure):
    doc, where, rule, detail = failure
    return 'FAIL %s %s: rule %s (%s): %s' % (doc, where, rule, RULE_NAMES[rule], detail)


def check_review(ticket, doc, review, commits, fail):
    where = label(review.key)
    m, k = review.key

    def keys(pairs):
        return {key for key, _ in pairs}

    for commit in commits:
        if review.key in keys(commit.added_keys):
            review.own = commit
            break
    if review.own is None:
        fail(doc, where, '1', 'no commit adds its line')
    else:
        own = review.own
        restart = r' after restart %d' % m if m else ''
        subject_re = r'^%s: %s review %d%s(:.*)?$' % (re.escape(ticket), re.escape(doc), k, restart)
        if not re.match(subject_re, own.subject):
            fail(doc, where, '1', 'its commit %s has the subject "%s"' % (own.sha[:8], own.subject))
        others = keys(own.added_keys) - {review.key} - keys(own.removed_keys)
        if others:
            fail(doc, where, '1', 'its commit %s also adds %s' % (
                own.sha[:8], ', '.join(label(o) for o in sorted(others))))

        versions = [review.time]
        for commit in commits:
            for key, line in commit.added_keys:
                match = REVIEW_RE.match(line)
                if match and key == review.key and parse_time(match.group(4)) is not None:
                    versions.append(parse_time(match.group(4)))
        late = max(versions)
        if late > own.epoch:
            fail(doc, where, '2', 'log time %s is later than its commit %s at %s' % (
                utc(late), own.sha[:8], utc(own.epoch)))

        if not review.clean:
            changed = [line for line in own.added + own.removed
                       if line.strip() and not LOG_RE.match(line)]
            if not changed:
                fail(doc, where, '4', 'records changes, but its commit %s changes only log lines'
                     % own.sha[:8])

    if not SOURCES_RE.search(review.text):
        fail(doc, where, '3', 'names no sources it re-read')


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Check a fix agent's dev-doc review loops in the work repository (#1205).")
    parser.add_argument('ticket', help='RD-<n>, or a PR group\'s lead ticket')
    parser.add_argument('--clean', type=int, choices=(1, 2), required=True,
                        help='reviews with no changes each last loop must end with')
    parser.add_argument('--work-repo', default='~/repo/rag-docker-work')
    parser.add_argument('--ref', default='origin/main')
    parser.add_argument('--no-fetch', action='store_true')
    args = parser.parse_args(argv)
    if not re.match(r'^RD-[0-9]+$', args.ticket):
        parser.error('the ticket must look like RD-<n>, not %r' % args.ticket)

    repo = Repo(os.path.expanduser(args.work_repo))
    try:
        if not args.no_fetch:
            repo.git('fetch', '-q', 'origin')
        found = repo.git('rev-parse', '--verify', '-q', args.ref + '^{commit}', check=False)
        if found.returncode != 0:
            raise GitError('unknown ref %s' % args.ref)
        print('%s at %s %s, --clean %d, gap floor %d s' % (
            args.ticket, args.ref, found.stdout.strip()[:8], args.clean, GAP_FLOOR_SECONDS))
        lines, failed, count = check(args.ticket, args.clean, repo, args.ref)
    except GitError as error:
        print('error: %s' % error, file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    if failed:
        print('FAIL %s: %d failure(s)' % (args.ticket, failed))
        return 1
    print('PASS %s: %d reviews in 3 documents' % (args.ticket, count))
    return 0


if __name__ == '__main__':
    sys.exit(main())
