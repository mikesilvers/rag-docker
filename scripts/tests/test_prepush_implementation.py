"""Keep the pre-push gate, workflow and contributor instructions copyable."""
from pathlib import Path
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
    fence = '````' if language == 'markdown' else '```'
    opening = fence + language + '\n'
    opening_at = document.index(opening, start)
    content_start = opening_at + len(opening)
    content_end = document.index('\n' + fence + '\n', content_start)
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
