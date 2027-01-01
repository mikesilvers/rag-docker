"""Host-only check that the verify suites run the test files #386 registered.

Each file below used to exist with no suite running it, or (test_corpus_rules.py
and test_corpus_rules_estimates.py, #615; test_offline_ingest.py, #695;
ui_ingest_weaviate.py, #641; test_large_corpus.py, #312;
test_ingest_estimate.py, #614; test_external_ollama.py, #673; query_embedding.py, #936;
test_llm_sanity.py, #119; test_citation_metadata.py and citation_fields.py, #1108; test_retrieval_import.py's Transfer page check, #463)
is run the same way. This reads the suite scripts and checks that a command line runs
the file and that its exit status goes straight to `check`. Standard library
only; no Docker or stack needed.

Run: python3 scripts/tests/test_suite_registration.py
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / 'scripts/verify'

# (file, suite that runs it, run in the isolated container with the checkout mounted)
REGISTERED = (
    ('scripts/tests/test_settings_validation.py', '07_settings.sh', True),
    ('scripts/tests/test_anthropic_answer.py', '07_settings.sh', True),
    ('scripts/tests/test_answer_config.py', '07_settings.sh', True),
    ('scripts/tests/test_reference_lookup.py', '07_settings.sh', True),
    ('scripts/tests/test_model_bundle.py', '05_transfer.sh', True),
    ('scripts/verify/model_integrity.py', '05_transfer.sh', False),
    ('scripts/tests/test_chunk_limits.py', '02_ingest.sh', True),
    ('scripts/tests/test_insert_chunks.py', '02_ingest.sh', True),
    ('scripts/tests/test_citation_metadata.py', '02_ingest.sh', True),
    ('scripts/verify/citation_fields.py', '02_ingest.sh', False),
    ('scripts/tests/test_embed_batching.py', '02_ingest.sh', True),
    ('scripts/tests/test_corpus_rules.py', '02_ingest.sh', True),
    ('scripts/tests/test_corpus_rules_estimates.py', '02_ingest.sh', True),
    ('scripts/tests/test_retrieval_controls.py', '11_retrieval.sh', True),
    ('scripts/tests/test_export_encryption.py', '05_transfer.sh', True),
    ('scripts/tests/test_package_download.py', '05_transfer.sh', True),
    ('scripts/tests/test_prepare.py', '21_prepare.sh', True),
    ('scripts/tests/test_offline_ingest.py', '20_offline_model.sh', True),
    ('scripts/verify/ui_ingest_weaviate.py', '22_ui_ingest.sh', False),
    ('scripts/tests/test_installed_authlib.py', '01_infrastructure.sh', True),
    ('scripts/tests/test_scanned_pdf_ocr.py', '02_ingest.sh', True),
    ('scripts/tests/test_large_corpus.py', '02_ingest.sh', True),
    ('scripts/tests/test_ingest_estimate.py', '02_ingest.sh', True),
    ('scripts/tests/test_external_ollama.py', '26_external_ollama.sh', True),
    ('scripts/verify/query_embedding.py', '03_query.sh', False),
    ('scripts/tests/test_llm_sanity.py', '01_infrastructure.sh', True),
    ('scripts/tests/test_retrieval_import.py', '01_infrastructure.sh', True),
    ('scripts/tests/test_anonymous_qa.py', '17_auth.sh', True),
    ('scripts/tests/test_retrieval_gate.py', '19_audit.sh', True),
)


def command_lines(suite):
    """(command, next non-blank line) for every non-comment line of a suite."""
    lines = (VERIFY / suite).read_text().splitlines()
    pairs = []
    for index, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        following = next((later for later in lines[index + 1:] if later.strip()), '')
        pairs.append((line, following))
    return pairs


class SuiteRegistrationTests(unittest.TestCase):
    def test_each_file_is_run_by_its_suite_and_checked(self):
        for name, suite, isolated in REGISTERED:
            with self.subTest(file=name, suite=suite):
                self.assertTrue((ROOT / name).is_file(), name)
                runs = [(line, following) for line, following in command_lines(suite) if name in line]
                self.assertTrue(runs, '{} does not run {}'.format(suite, name))
                line, following = runs[0]
                self.assertTrue(following.lstrip().startswith('check '),
                                '{}: the line after {} is not a check: {!r}'.format(suite, name, following))
                if isolated:
                    # The checkout's own api/ source, the image's dependencies, the
                    # whole repository for the embedded-source checks, no network.
                    self.assertIn('docker run --rm --network none', line)
                    self.assertIn(':/repo:ro', line)
                    self.assertIn('RAG_TEST_API_DIR=/repo/api', line)
                    self.assertIn('python ' + name, line)
                else:
                    # Environment options (`-e NAME=value`) may come before the service.
                    self.assertRegex(line, r'docker compose exec -T (-e \S+ )*api python - ("\$PREFIX" )?< '
                                     + re.escape(name))


if __name__ == '__main__':
    unittest.main()
