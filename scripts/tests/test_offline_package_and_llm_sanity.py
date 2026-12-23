"""IMPLEMENTATION.md's embedded copies of `package-offline.sh` and
`scripts/verify/llm_sanity.py` must match the real files (#270).

The packager copy went stale once (#224) because no test compared it. Every
`### <path>` heading is checked, not only the first: `package-offline.sh` has
two copies. A copy is the text inside the first fence of its language after
the heading. Standard library only; run on the host by suite 01.

Run: python3 scripts/tests/test_offline_package_and_llm_sanity.py
"""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
COPIES = (('package-offline.sh', 'bash'), ('scripts/verify/llm_sanity.py', 'python'))


def embedded_copies(text, name, language):
    """(line number of the heading, copy) for every `### <name>` heading line."""
    heading = '### ' + name + '\n'
    fence = '```' + language + '\n'
    copies = []
    at = text.find(heading)
    while at != -1:
        if at == 0 or text[at - 1] == '\n':
            start = text.index(fence, at + len(heading)) + len(fence)
            end = text.index('\n```\n', start)
            copies.append((text.count('\n', 0, at) + 1, text[start:end]))
        at = text.find(heading, at + 1)
    return copies


class EmbeddedOfflinePackageAndLlmSanityTests(unittest.TestCase):
    def test_every_embedded_copy_matches_the_file(self):
        text = (ROOT / 'IMPLEMENTATION.md').read_text()
        for name, language in COPIES:
            with self.subTest(file=name):
                copies = embedded_copies(text, name, language)
                self.assertTrue(copies, 'IMPLEMENTATION.md has no copy of ' + name)
                real = (ROOT / name).read_text().rstrip('\n')
                for line, copy in copies:
                    with self.subTest(file=name, line=line):
                        self.assertEqual(copy, real, '{}: the copy under line {} differs'.format(name, line))


if __name__ == '__main__':
    unittest.main()
