#!/usr/bin/env python3
"""Content identity for the stack-free pre-push API image."""
import hashlib
import os
import stat
import sys
from pathlib import Path


def input_digest(api_context):
    """Hash every file-like input in the API Docker build context."""
    root = Path(api_context).resolve()
    if not root.is_dir():
        raise ValueError('API build context is not a directory: {}'.format(root))
    dockerfile = root / 'Dockerfile'
    requirements = root / 'requirements.txt'
    if not dockerfile.is_file() or not requirements.is_file():
        raise ValueError('API build context needs Dockerfile and requirements.txt')

    digest = hashlib.sha256()
    entries = []

    def fail_walk(error):
        raise error

    for current, directories, files in os.walk(root, topdown=True, onerror=fail_walk, followlinks=False):
        current_path = Path(current)
        for name in directories + files:
            path = current_path / name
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
