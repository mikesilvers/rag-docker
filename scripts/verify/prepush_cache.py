#!/usr/bin/env python3
"""Content identity for the stack-free pre-push API image."""
import fnmatch
import hashlib
import os
import stat
import sys
from functools import lru_cache
from pathlib import Path


def _dockerignore_patterns(root):
    """Read Docker-style ignore patterns in their declared order."""
    ignore_file = root / '.dockerignore'
    if not ignore_file.is_file():
        return []
    patterns = []
    for line in ignore_file.read_text().splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith('#'):
            continue
        negated = pattern.startswith('!')
        if negated:
            pattern = pattern[1:]
        pattern = pattern.replace('\\', '/').strip('/')
        if not pattern or pattern == '.':
            continue
        patterns.append((pattern, negated))
    return patterns


def _pattern_matches(path, pattern):
    """Match path components, with Docker's ** extension for any depth."""
    path_parts = tuple(path.split('/'))
    pattern_parts = tuple(pattern.split('/'))

    @lru_cache(maxsize=None)
    def matches(pattern_index, path_index):
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        part = pattern_parts[pattern_index]
        if part == '**':
            if pattern_index + 1 == len(pattern_parts):
                return True
            return any(matches(pattern_index + 1, next_path)
                       for next_path in range(path_index, len(path_parts) + 1))
        return (path_index < len(path_parts)
                and fnmatch.fnmatchcase(path_parts[path_index], part)
                and matches(pattern_index + 1, path_index + 1))

    return matches(0, 0)


def _is_dockerignored(relative, patterns):
    """Apply ordered ignore and exception patterns to a path and its parents."""
    parts = relative.split('/')
    ignored = False
    for pattern, negated in patterns:
        if any(_pattern_matches('/'.join(parts[:end]), pattern)
               for end in range(len(parts), 0, -1)):
            ignored = not negated
    return ignored


def input_digest(api_context):
    """Hash Dockerfile, ignore rules, and the effective API build context."""
    root = Path(api_context).resolve()
    if not root.is_dir():
        raise ValueError('API build context is not a directory: {}'.format(root))
    dockerfile = root / 'Dockerfile'
    requirements = root / 'requirements.txt'
    if not dockerfile.is_file() or not requirements.is_file():
        raise ValueError('API build context needs Dockerfile and requirements.txt')

    digest = hashlib.sha256()
    # Docker sends these control files to the builder separately; they are not
    # COPY inputs, but both affect the image or the effective context.
    for name in ('Dockerfile', '.dockerignore'):
        path = root / name
        data = path.read_bytes() if path.is_file() else b''
        digest.update(b'control\0' + name.encode('utf-8') + b'\0'
                      + str(len(data)).encode('ascii') + b'\0' + data + b'\0')

    patterns = _dockerignore_patterns(root)
    has_negations = any(negated for _, negated in patterns)
    entries = []

    def fail_walk(error):
        raise error

    for current, directories, files in os.walk(root, topdown=True, onerror=fail_walk, followlinks=False):
        current_path = Path(current)
        traversed = []
        for name in directories:
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            ignored = _is_dockerignored(relative, patterns)
            if not ignored:
                entries.append(path)
            if not ignored or has_negations:
                traversed.append(name)
        directories[:] = traversed
        for name in files:
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            if not _is_dockerignored(relative, patterns):
                entries.append(path)

    for path in sorted(entries, key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode('utf-8')
        mode = stat.S_IMODE(path.lstat().st_mode)
        digest.update(relative + b'\0' + oct(mode).encode('ascii') + b'\0')
        if path.is_symlink():
            target = os.readlink(path).encode('utf-8')
            digest.update(b'link\0' + str(len(target)).encode('ascii') + b'\0' + target)
        elif path.is_dir():
            digest.update(b'dir\0')
        elif path.is_file():
            size = path.stat().st_size
            digest.update(b'file\0' + str(size).encode('ascii') + b'\0')
            with path.open('rb') as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    digest.update(chunk)
        else:
            raise ValueError('unsupported API build-context entry: {}'.format(path))
        digest.update(b'\0entry\0')
    return digest.hexdigest()


def image_tag(digest):
    if len(digest) != 64 or any(char not in '0123456789abcdef' for char in digest):
        raise ValueError('expected a lowercase SHA-256 digest')
    return 'rag-prepush-api:{}'.format(digest[:24])


def main(argv):
    if len(argv) != 2:
        print('usage: prepush_cache.py API_BUILD_CONTEXT', file=sys.stderr)
        return 2
    try:
        value = input_digest(argv[1])
    except (OSError, ValueError) as error:
        print('prepush image inputs: {}'.format(error), file=sys.stderr)
        return 2
    print(value)
    print(image_tag(value))
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
