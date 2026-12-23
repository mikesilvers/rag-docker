"""Keep the pre-push gate, workflow and contributor instructions copyable."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
FILES = (
    ('.github/workflows/verify.yml', 'yaml'),
    ('CONTRIBUTING.md', 'markdown'),
    ('scripts/verify/01_infrastructure.sh', 'bash'),
    ('scripts/verify/README.md', 'markdown'),
    ('scripts/verify/prepush.sh', 'bash'),
    ('scripts/verify/prepush_cache.py', 'python'),
    ('scripts/verify/prepush_runner.py', 'python'),
    ('scripts/tests/test_ci_workflow.py', 'python'),
    ('scripts/tests/test_prepush.py', 'python'),
    ('scripts/tests/test_prepush_implementation.py', 'python'),
)


def embedded_copy(document, name, language):
    header = '### {}\n\n'.format(name)
    start = document.index(header) + len(header)
    if language == 'markdown':
        fence_pattern = r'(?m)^(?P<fence>`{4,}|~{4,})'
    else:
        fence_pattern = r'(?m)^(?P<fence>`{3,}|~{3,})'
    opening = re.search(
        fence_pattern + re.escape(language) + r'[ \t]*\n', document[start:])
    if opening is None:
        raise ValueError('could not find opening fence for {}'.format(name))
    fence = opening.group('fence')
    content_start = start + opening.end()
    closing = re.search(
        r'(?m)^' + re.escape(fence[0]) + r'{' + str(len(fence)) + r',}[ \t]*$',
        document[content_start:])
    if closing is None:
        raise ValueError('could not find closing fence for {}'.format(name))
    content_end = content_start + closing.start()
    if content_end > content_start and document[content_end - 1] == '\n':
        content_end -= 1
    return document[content_start:content_end]


class EmbeddedPrepushTests(unittest.TestCase):
    def test_implementation_copies_match_the_checkout(self):
        document = (ROOT / 'IMPLEMENTATION.md').read_text()
        for name, language in FILES:
            with self.subTest(file=name):
                self.assertEqual(embedded_copy(document, name, language),
                                 (ROOT / name).read_text().rstrip('\n'))


if __name__ == '__main__':
    unittest.main()
