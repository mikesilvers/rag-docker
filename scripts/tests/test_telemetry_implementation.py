"""Ensure the copyable implementation matches the tested telemetry foundation."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]
FILES = [('api/main.py', 'python'), ('api/services/telemetry.py', 'python'), ('api/requirements.in', 'text'), ('api/requirements.txt', 'text'), ('scripts/tests/test_telemetry.py', 'python'), ('scripts/tests/test_telemetry_implementation.py', 'python'), ('scripts/tests/test_tracing.py', 'python'), ('scripts/tests/test_tracing_review.py', 'python'), ('scripts/tests/test_telemetry_operations.py', 'python'), ('scripts/verify/01_infrastructure.sh', 'bash'), ('scripts/verify/README.md', 'markdown'), ('api/services/batch_write.py', 'python'), ('api/services/chunker.py', 'python'), ('api/services/collection_recovery.py', 'python'), ('api/services/exporter.py', 'python'), ('api/services/goldstandard.py', 'python'), ('api/services/importer.py', 'python'), ('api/services/ingest_pipeline.py', 'python'), ('api/services/ollama_client.py', 'python'), ('api/services/packager.py', 'python'), ('api/services/rag_pipeline.py', 'python'), ('api/services/sources.py', 'python'), ('api/services/tuning.py', 'python'), ('api/services/weaviate_client.py', 'python')]
FILES += [('scripts/verify/stack.sh', 'bash'), ('scripts/verify/service_inventory.py', 'python'), ('scripts/tests/test_service_inventory.py', 'python')]

FILES += [('scripts/verify/telemetry_e2e.py', 'python'), ('scripts/verify/telemetry_guard.py', 'python'), ('scripts/collector_offline.py', 'python'), ('scripts/tests/test_collector.py', 'python'), ('scripts/tests/test_telemetry_capture.py', 'python'), ('docker-compose.telemetry.verify.yml', 'yaml'), ('package-offline.sh', 'bash'), ('install-offline.sh', 'bash')]
FILES += [('docker-compose.telemetry.yml', 'yaml'), ('telemetry/collector.yaml', 'yaml'), ('telemetry/image.json', 'json'), ('scripts/verify/telemetry_capture.py', 'python'), ('scripts/verify/collector.yaml', 'yaml'), ('scripts/verify/27_telemetry.sh', 'bash')]

class EmbeddedTelemetryTests(unittest.TestCase):
    def test_normative_telemetry_dependencies_match_inputs_and_lock(self):
        spec = (ROOT/'SPECIFICATIONS.md').read_text()
        inputs = (ROOT/'api/requirements.in').read_text().splitlines()
        lock = (ROOT/'api/requirements.txt').read_text().splitlines()
        for dependency in ('opentelemetry-sdk==1.45.2', 'opentelemetry-exporter-otlp-proto-http==1.45.2'):
            self.assertIn(dependency, spec)
            self.assertIn(dependency, inputs)
            self.assertIn(dependency, lock)

    def test_embedded_files_match(self):
        document = (ROOT/'IMPLEMENTATION.md').read_text()
        for name, language in FILES:
            with self.subTest(name=name):
                fence = '````' if language == 'markdown' else '```'
                # Existing dependency fences are intentionally plain text.
                header = '### '+name+'\n'
                opening = document.index(fence, document.index(header)+len(header))
                start = document.index('\n', opening)+1
                end = document.index('\n'+fence+'\n', start)
                self.assertEqual(document[start:end], (ROOT/name).read_text().rstrip('\n'))

if __name__ == '__main__':
    unittest.main()
