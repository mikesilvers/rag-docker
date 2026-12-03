"""Bundled-model byte integrity and publication boundary, using inert bytes."""
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, os.environ.get('RAG_TEST_API_DIR') or str(Path(__file__).resolve().parents[2] / 'api'))
from config import settings
from services import model_bundle as models

NEEDS_REPOSITORY = 'needs the whole repository mounted (see scripts/verify/README.md)'


def repository_root():
    parents = Path(__file__).resolve().parents
    root = parents[2] if len(parents) > 2 else None
    return root if root is not None and (root / 'IMPLEMENTATION.md').is_file() else None


class BundleFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pkg = self.root / 'package'
        self.store = self.root / 'store'
        self.model = 'review-model:latest'
        self.patch = patch.object(settings, 'ollama_models_dir', str(self.store))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.src = self.pkg / 'models' / 'review-model' / 'latest'  # a folder per name and tag (#487)
        (self.src / 'blobs').mkdir(parents=True)
        self.contents = [b'ordinary config bytes', b'ordinary layer bytes']
        self.digests = ['sha256:' + hashlib.sha256(data).hexdigest() for data in self.contents]
        self.manifest = {'config': {'digest': self.digests[0]}, 'layers': [{'digest': self.digests[1]}]}
        self.manifest_file = self.src / 'manifest.json'
        self.manifest_bytes = json.dumps(self.manifest).encode()
        self.manifest_file.write_bytes(self.manifest_bytes)
        for digest, data in zip(self.digests, self.contents):
            (self.src / 'blobs' / digest.replace(':', '-')).write_bytes(data)

    def assert_unpublished(self):
        self.assertFalse(models.manifest_path(self.model).exists())
        self.assertFalse(list(self.store.rglob('*.partial')))


class ModelBundleTests(BundleFixture):
    def test_valid_install_and_existing_content_are_byte_identical_and_unchanged(self):
        models.install_model(self.pkg, self.model)
        self.assertTrue(models.is_installed(self.model))
        self.assertEqual(models.manifest_path(self.model).read_bytes(), self.manifest_bytes)
        stamps = {models.blob_path(d): models.blob_path(d).stat().st_mtime_ns for d in self.digests}
        models.install_model(self.pkg, self.model)
        for digest, content in zip(self.digests, self.contents):
            path = models.blob_path(digest)
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(path.stat().st_mtime_ns, stamps[path])

    def test_corrupt_package_is_refused_even_when_shared_target_blob_is_healthy(self):
        target = models.blob_path(self.digests[1]); target.parent.mkdir(parents=True)
        target.write_bytes(self.contents[1]); stamp = target.stat().st_mtime_ns
        (self.src / 'blobs' / target.name).write_bytes(b'different inert bytes')
        with self.assertRaisesRegex(ValueError, 'disagree'):
            models.install_model(self.pkg, self.model)
        self.assert_unpublished()
        self.assertEqual(target.read_bytes(), self.contents[1])
        self.assertEqual(target.stat().st_mtime_ns, stamp)
        self.assertFalse(models.blob_path(self.digests[0]).exists())

    def test_corrupt_existing_blob_is_not_overwritten_or_activated(self):
        target = models.blob_path(self.digests[1]); target.parent.mkdir(parents=True)
        target.write_bytes(b'corrupt existing inert bytes')
        with self.assertRaisesRegex(ValueError, 'restore'):
            models.install_model(self.pkg, self.model)
        self.assert_unpublished()
        self.assertEqual(target.read_bytes(), b'corrupt existing inert bytes')

    def test_is_installed_requires_actual_bytes_not_filenames(self):
        models.install_model(self.pkg, self.model)
        models.blob_path(self.digests[1]).write_bytes(b'different bytes')
        self.assertFalse(models.is_installed(self.model))

    def test_invalid_reference_grammar_and_missing_references_are_refused(self):
        for invalid in ('sha256:abc', 'sha512:' + 'a'*64, 'sha256:' + 'A'*64, None, 42):
            with self.subTest(reference=invalid):
                bad = {'config': {'digest': self.digests[0]}, 'layers': [{'digest': invalid}]}
                self.manifest_file.write_text(json.dumps(bad))
                with self.assertRaises(ValueError): models.install_model(self.pkg, self.model)
                self.assert_unpublished()
        for invalid in ({}, {'config': [], 'layers': []}, {'config': {'digest': self.digests[0]}, 'layers': [None]}):
            self.manifest_file.write_text(json.dumps(invalid))
            with self.assertRaises(ValueError): models.install_model(self.pkg, self.model)
            self.assert_unpublished()

    def test_missing_package_blob_does_not_publish_anything(self):
        (self.src / 'blobs' / self.digests[1].replace(':', '-')).unlink()
        with self.assertRaises(FileNotFoundError): models.install_model(self.pkg, self.model)
        self.assert_unpublished()
        self.assertFalse(models.blob_path(self.digests[0]).exists())

    def test_store_and_package_symlinks_are_refused(self):
        outside = self.root / 'outside'; outside.mkdir()
        for source_side in (True, False):
            with self.subTest(package=source_side):
                if source_side:
                    location = self.src / 'blobs' / self.digests[1].replace(':', '-')
                    location.unlink(); destination = outside / 'layer'; destination.write_bytes(self.contents[1])
                else:
                    location = self.store / 'models' / 'blobs'; location.parent.mkdir(parents=True)
                    destination = outside
                location.symlink_to(destination)
                with self.assertRaises(ValueError): models.install_model(self.pkg, self.model)
                self.assertFalse(list(outside.glob('sha256-*')))
                location.unlink()
                if source_side: location.write_bytes(self.contents[1])
        self.assert_unpublished()

    def test_unsafe_model_components_are_refused(self):
        for name in ('review/other', 'review:../tag', '../review', 'review:tag:other'):
            with self.subTest(model=name), self.assertRaises(ValueError): models.install_model(self.pkg, name)
        self.assert_unpublished()

    def test_changed_source_during_copy_cannot_publish_manifest_or_partial_blob(self):
        actual = models._publish
        def change_then_write(path, write, **kwargs):
            if path.name == self.digests[1].replace(':', '-'):
                (self.src / 'blobs' / path.name).write_bytes(b'changed inert bytes')
            return actual(path, write, **kwargs)
        with patch.object(models, '_publish', side_effect=change_then_write):
            with self.assertRaisesRegex(ValueError, 'changed'): models.install_model(self.pkg, self.model)
        self.assert_unpublished()
        self.assertFalse(models.blob_path(self.digests[1]).exists())

    def test_concurrent_valid_blob_publication_is_reused_without_replacement(self):
        actual = models._publish
        def winning_writer(path, write, **kwargs):
            if path.name == self.digests[1].replace(':', '-'):
                path.write_bytes(self.contents[1]); stamp = path.stat().st_mtime_ns
                result = actual(path, write, **kwargs)
                self.assertEqual(path.stat().st_mtime_ns, stamp)
                return result
            return actual(path, write, **kwargs)
        with patch.object(models, '_publish', side_effect=winning_writer): models.install_model(self.pkg, self.model)
        self.assertTrue(models.is_installed(self.model))

    def test_concurrent_corrupt_blob_publication_is_refused(self):
        actual = models._publish
        def winning_writer(path, write, **kwargs):
            if path.name == self.digests[1].replace(':', '-'): path.write_bytes(b'wrong bytes')
            return actual(path, write, **kwargs)
        with patch.object(models, '_publish', side_effect=winning_writer):
            with self.assertRaises(ValueError): models.install_model(self.pkg, self.model)
        self.assert_unpublished()

    def test_captured_manifest_is_published_even_if_package_manifest_changes(self):
        actual = models._publish
        def changing_manifest(path, write, **kwargs):
            self.manifest_file.write_text('{}')
            return actual(path, write, **kwargs)
        with patch.object(models, '_publish', side_effect=changing_manifest): models.install_model(self.pkg, self.model)
        self.assertEqual(models.manifest_path(self.model).read_bytes(), self.manifest_bytes)
        self.assertTrue(models.is_installed(self.model))

    def test_large_blob_is_read_in_bounded_blocks(self):
        data = b'plain inert bytes' * 150000
        digest = 'sha256:' + hashlib.sha256(data).hexdigest()
        self.manifest['layers'] = [{'digest': digest}]
        self.manifest_file.write_text(json.dumps(self.manifest))
        (self.src / 'blobs' / digest.replace(':', '-')).write_bytes(data)
        actual = Path.open
        reads = []
        test = self
        class Reader:
            def __init__(self, file): self.file = file
            def __enter__(self): self.file.__enter__(); return self
            def __exit__(self, *args): return self.file.__exit__(*args)
            def read(self, size=-1):
                test.assertGreater(size, 0)
                test.assertLessEqual(size, 1024 * 1024)
                reads.append(size)
                return self.file.read(size)
        def bounded(path, *args, **kwargs):
            file = actual(path, *args, **kwargs)
            return Reader(file) if path.name.startswith('sha256-') else file
        with patch.object(Path, 'open', bounded): models.install_model(self.pkg, self.model)
        self.assertGreater(len(reads), 6)
        self.assertEqual(models.blob_path(digest).stat().st_size, len(data))

    def test_manifest_publication_failure_preserves_previous_manifest(self):
        destination = models.manifest_path(self.model); destination.parent.mkdir(parents=True)
        prior = json.dumps({**self.manifest, 'schemaVersion': 2}).encode()
        destination.write_bytes(prior)
        actual = Path.replace
        def fail_manifest(path, target):
            if target == destination: raise OSError('publication unavailable')
            return actual(path, target)
        with patch.object(Path, 'replace', fail_manifest):
            with self.assertRaises(OSError): models.install_model(self.pkg, self.model)
        self.assertEqual(destination.read_bytes(), prior)
        self.assertFalse(list(self.store.rglob('*.partial')))

    def test_import_already_present_model_leaves_manifest_and_shared_blobs_untouched(self):
        from services import importer
        models.install_model(self.pkg, self.model)
        paths = [models.manifest_path(self.model), *(models.blob_path(d) for d in self.digests)]
        stamps = {path: path.stat().st_mtime_ns for path in paths}
        with patch.object(settings, 'embed_model', self.model), patch.object(settings, 'llm_model', self.model):
            notes = importer._ensure_models(self.pkg, {'embedding': {'model': self.model}})
        self.assertTrue(all('already present' in note for note in notes))
        self.assertEqual({path: path.stat().st_mtime_ns for path in paths}, stamps)


class ImporterModelIntegrityTests(BundleFixture):
    """The import route's handling of the new refusals (reviewer-added)."""

    def ensure(self, llm_model=None, embed_model=None, ollama_reports=False):
        from services import importer
        (self.store / 'models').mkdir(parents=True, exist_ok=True)  # else: 'store is not mounted'
        embed = embed_model or self.model
        with patch.object(settings, 'embed_model', embed), \
             patch.object(settings, 'llm_model', llm_model or self.model), \
             patch.object(importer, '_ollama_reports',
                          ollama_reports if callable(ollama_reports) else lambda model: ollama_reports):
            return importer._ensure_models(self.pkg, {'embedding': {'model': embed}})

    def install_then_corrupt(self):
        models.install_model(self.pkg, self.model)
        models.blob_path(self.digests[1]).write_bytes(b'corrupt installed inert bytes')

    def test_corrupt_bundled_embedding_model_is_refused_as_missing_without_publishing(self):
        from services.packager import PackageError
        (self.src / 'blobs' / self.digests[1].replace(':', '-')).write_bytes(b'different inert bytes')
        with self.assertRaises(PackageError) as caught: self.ensure()
        self.assertEqual(caught.exception.code, 'EMBEDDING_MODEL_MISSING')
        self.assertIn('disagree', str(caught.exception))
        self.assert_unpublished()

    def test_corrupt_existing_shared_blob_makes_import_report_restore(self):
        from services.packager import PackageError
        target = models.blob_path(self.digests[1]); target.parent.mkdir(parents=True)
        target.write_bytes(b'corrupt existing inert bytes')
        with self.assertRaises(PackageError) as caught: self.ensure()
        self.assertEqual(caught.exception.code, 'EMBEDDING_MODEL_MISSING')
        self.assertIn('restore', str(caught.exception))
        self.assertEqual(target.read_bytes(), b'corrupt existing inert bytes')
        self.assert_unpublished()

    def test_valid_bundled_embedding_model_is_installed_through_the_importer(self):
        notes = self.ensure(ollama_reports=True)  # the install is confirmed through Ollama (#390)
        self.assertTrue(any('installed from the package' in note for note in notes), notes)
        self.assertTrue(models.is_installed(self.model))

    # A namespaced model ('user/model') has no path in the store layout, so the
    # store can't check or install it; import defers to Ollama instead (#81).
    def test_namespaced_optional_llm_does_not_break_import(self):
        notes = self.ensure(llm_model='someone/assistant:latest',
                            ollama_reports=lambda model: model == self.model)
        self.assertTrue(any("'someone/assistant:latest' is absent" in note for note in notes), notes)

    def test_namespaced_embedding_model_reported_by_ollama_is_accepted(self):
        notes = self.ensure(embed_model='someone/embedder', ollama_reports=True)
        self.assertTrue(any("'someone/embedder' reported by Ollama" in note for note in notes), notes)

    def test_namespaced_embedding_model_absent_is_missing_with_a_pull_hint(self):
        from services.packager import PackageError
        with self.assertRaises(PackageError) as caught:
            self.ensure(embed_model='someone/embedder', ollama_reports=False)
        self.assertEqual(caught.exception.code, 'EMBEDDING_MODEL_MISSING')
        self.assertIn('namespaced', str(caught.exception))
        self.assertIn('ollama pull someone/embedder', str(caught.exception))

    # A present model whose bytes disagree with its digests is not "missing":
    # telling the user to pull it would send them the wrong way (#81).
    def test_present_but_corrupt_embedding_model_fails_integrity_not_missing(self):
        from services.packager import PackageError
        self.install_then_corrupt()
        self.assertEqual(models.installed_state(self.model), 'corrupt')
        with self.assertRaises(PackageError) as caught: self.ensure()
        self.assertEqual(caught.exception.code, 'MODEL_INTEGRITY_FAILED')
        self.assertIn("don't match their checksums", str(caught.exception))
        self.assertEqual(models.blob_path(self.digests[1]).read_bytes(), b'corrupt installed inert bytes')

    def test_present_but_corrupt_optional_llm_is_a_note(self):
        from services import importer
        self.install_then_corrupt()
        good = 'good-embedder:latest'
        # Only the LLM is corrupt; the embedding model is reported present.
        real_state = models.installed_state
        state = lambda model: 'present' if model == good else real_state(model)
        (self.store / 'models').mkdir(parents=True, exist_ok=True)
        with patch.object(importer.model_bundle, 'installed_state', state), \
             patch.object(settings, 'embed_model', good), patch.object(settings, 'llm_model', self.model):
            notes = importer._ensure_models(self.pkg, {'embedding': {'model': good}})
        self.assertTrue(any("don't match their checksums" in note for note in notes), notes)

    def test_installed_state_distinguishes_absent_present_and_corrupt(self):
        self.assertEqual(models.installed_state(self.model), 'absent')
        models.install_model(self.pkg, self.model)
        self.assertEqual(models.installed_state(self.model), 'present')
        models.blob_path(self.digests[0]).unlink()
        self.assertEqual(models.installed_state(self.model), 'corrupt')
        self.assertFalse(models.is_installed(self.model))
        self.assertFalse(models.supports_name('someone/model'))
        self.assertTrue(models.supports_name('phi3.5:3.8b'))

    # The two #81 scenarios exactly as the issue states them, patching only what
    # exists on develop too, so each fails there for the reported reason.
    def unbundled_package(self):
        pkg = self.root / 'unbundled'
        pkg.mkdir()
        return pkg

    def ensure_real(self, pkg, llm_model, tags=frozenset(), tags_error=None):
        from services import importer, ollama_client
        (self.store / 'models').mkdir(parents=True, exist_ok=True)

        async def list_models():
            if tags_error:
                raise tags_error
            return set(tags)
        with patch.object(settings, 'embed_model', self.model), \
             patch.object(settings, 'llm_model', llm_model), \
             patch.object(ollama_client, 'list_models', list_models, create=True):
            return importer._ensure_models(pkg, {'embedding': {'model': self.model}})

    def test_namespaced_llm_with_unbundled_package_completes_with_a_note(self):
        models.install_model(self.pkg, self.model)
        notes = self.ensure_real(self.unbundled_package(), 'someone/assistant')
        self.assertTrue(any("'someone/assistant' is absent" in note for note in notes), notes)
        self.assertTrue(any('already present' in note for note in notes), notes)

    def test_corrupt_installed_embedding_with_unbundled_package_is_integrity_failure(self):
        from services.packager import PackageError
        self.install_then_corrupt()
        manifest = models.manifest_path(self.model).read_bytes()
        with self.assertRaises(PackageError) as caught:
            self.ensure_real(self.unbundled_package(), self.model)
        self.assertEqual(caught.exception.code, 'MODEL_INTEGRITY_FAILED')
        self.assertIn('re-pull', str(caught.exception))
        self.assertEqual(caught.exception.detail, {'model': 'review-model'})
        self.assertEqual(models.manifest_path(self.model).read_bytes(), manifest)
        self.assertEqual(models.blob_path(self.digests[1]).read_bytes(), b'corrupt installed inert bytes')

    def test_ollama_reports_defaults_the_tag_and_matches_exactly(self):
        from services import importer, ollama_client
        tags = {'someone/embedder:latest', 'hf.co/org/model:Q4_K_M', 'registry:5000/team/m:latest'}

        async def list_models():
            return tags
        with patch.object(ollama_client, 'list_models', list_models):
            self.assertTrue(importer._ollama_reports('someone/embedder'))
            self.assertTrue(importer._ollama_reports('someone/embedder:latest'))
            self.assertTrue(importer._ollama_reports('hf.co/org/model:Q4_K_M'))
            self.assertTrue(importer._ollama_reports('registry:5000/team/m'))
            self.assertFalse(importer._ollama_reports('someone/embedder:v2'))
            self.assertFalse(importer._ollama_reports('hf.co/org/model'))

    def test_namespaced_embedding_when_ollama_is_unreachable_says_so(self):
        from services.packager import PackageError
        from services import importer
        models.install_model(self.pkg, self.model)
        with self.assertRaises(PackageError) as caught, \
             patch.object(settings, 'embed_model', 'someone/embedder'), \
             patch.object(settings, 'llm_model', self.model):
            from services import ollama_client

            async def down():
                raise OSError('connection refused')
            (self.store / 'models').mkdir(parents=True, exist_ok=True)
            with patch.object(ollama_client, 'list_models', down):
                importer._ensure_models(self.unbundled_package(), {'embedding': {'model': 'someone/embedder'}})
        # Not EMBEDDING_MODEL_MISSING: the model may well be there (#85).
        self.assertEqual(caught.exception.code, 'IMPORT_FAILED')
        self.assertIn("Couldn't reach Ollama", str(caught.exception))
        self.assertIn('someone/embedder', str(caught.exception))

    # A tag shaped like an interrupted install's temporary copy is refused by
    # split_ref() (#982). The importer says so in its own words and never says to
    # pull it: the startup sweep would remove its manifest (#992).
    TEMP_TAG_MODEL = 'review-model:latest.k2x_9q0a.partial'

    def assert_temporary_copy_wording(self, message):
        self.assertIn(self.TEMP_TAG_MODEL, message)
        self.assertIn('temporary copy', message)
        self.assertIn('another tag', message)
        self.assertNotIn('namespaced', message)
        self.assertNotIn('pull', message)

    def test_temporary_copy_tag_reported_by_ollama_is_a_note_in_its_own_words(self):
        self.assertTrue(models.has_temporary_copy_tag(self.TEMP_TAG_MODEL))
        self.assertFalse(models.has_temporary_copy_tag('someone/embedder'))
        self.assertFalse(models.has_temporary_copy_tag('phi3.5:3.8b'))
        notes = self.ensure(embed_model=self.TEMP_TAG_MODEL, ollama_reports=True)
        reported = [note for note in notes if 'reported by Ollama' in note]
        self.assertEqual(len(reported), 1, notes)
        self.assert_temporary_copy_wording(reported[0])

    def test_temporary_copy_tag_embedding_absent_is_missing_without_a_pull_hint(self):
        from services.packager import PackageError
        with self.assertRaises(PackageError) as caught:
            self.ensure(embed_model=self.TEMP_TAG_MODEL, ollama_reports=False)
        self.assertEqual(caught.exception.code, 'EMBEDDING_MODEL_MISSING')
        self.assertEqual(caught.exception.detail['model'], self.TEMP_TAG_MODEL)
        self.assert_temporary_copy_wording(str(caught.exception))

    def test_temporary_copy_tag_optional_llm_absent_is_a_note_in_its_own_words(self):
        notes = self.ensure(llm_model=self.TEMP_TAG_MODEL,
                            ollama_reports=lambda model: model == self.model)
        absent = [note for note in notes if 'is absent' in note]
        self.assertEqual(len(absent), 1, notes)
        self.assert_temporary_copy_wording(absent[0])

    def test_temporary_copy_tag_embedding_when_ollama_is_unreachable_says_so(self):
        from services.packager import PackageError
        with self.assertRaises(PackageError) as caught:
            self.ensure(embed_model=self.TEMP_TAG_MODEL, ollama_reports=None)
        self.assertEqual(caught.exception.code, 'IMPORT_FAILED')
        self.assertEqual(caught.exception.detail, {'model': self.TEMP_TAG_MODEL})
        self.assertIn("Couldn't reach Ollama", str(caught.exception))
        self.assert_temporary_copy_wording(str(caught.exception))

    def test_temporary_copy_tag_optional_llm_when_ollama_is_unreachable_is_a_note_in_its_own_words(self):
        notes = self.ensure(llm_model=self.TEMP_TAG_MODEL,
                            ollama_reports=lambda model: True if model == self.model else None)
        unchecked = [note for note in notes if "wasn't checked" in note]
        self.assertEqual(len(unchecked), 1, notes)
        self.assert_temporary_copy_wording(unchecked[0])

    def test_symlinked_manifest_path_is_corrupt_not_an_import_error(self):
        models.install_model(self.pkg, self.model)
        mp = models.manifest_path(self.model)
        elsewhere = self.root / 'elsewhere'
        mp.rename(elsewhere)
        mp.symlink_to(elsewhere)
        self.assertEqual(models.installed_state(self.model), 'corrupt')
        self.assertFalse(models.is_installed(self.model))

    def test_unreadable_installed_manifest_is_corrupt_not_absent(self):
        models.install_model(self.pkg, self.model)
        models.manifest_path(self.model).write_text('{not json')
        self.assertEqual(models.installed_state(self.model), 'corrupt')
        self.assertFalse(models.is_installed(self.model))


class InterruptedPublicationTests(BundleFixture):
    """A killed installer must not leave copies accumulating in the live blob store."""

    def install_and_kill_before_link(self):
        self.install_and_kill('patch.object(os, "link", die), patch.object(Path, "replace", die)')

    def install_and_kill_at_manifest(self):
        # Blobs are published with os.link and the manifest with Path.replace,
        # so this kill comes after the blobs, with the manifest copy written (#969).
        self.install_and_kill('patch.object(Path, "replace", die)')

    def install_and_kill(self, patches):
        script = (
            'import os, signal, sys\n'
            'from pathlib import Path\n'
            'from unittest.mock import patch\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from config import settings\n'
            'from services import model_bundle as models\n'
            'def die(*args):\n'
            '    os.kill(os.getpid(), signal.SIGKILL)  # the copy is written; stop before it is published\n'
            'with patch.object(settings, "ollama_models_dir", sys.argv[2]), \\\n'
            f'     {patches}:\n'
            '    models.install_model(Path(sys.argv[3]), sys.argv[4])\n')
        api = os.environ.get('RAG_TEST_API_DIR') or str(Path(__file__).resolve().parents[2] / 'api')
        import subprocess
        result = subprocess.run([sys.executable, '-c', script, api, str(self.store), str(self.pkg), self.model])
        self.assertEqual(result.returncode, -9)

    def test_a_kill_at_the_manifest_leaves_a_copy_the_sweep_removes(self):
        self.install_and_kill_at_manifest()
        manifests = self.store / 'models' / 'manifests'
        copies = list(manifests.rglob('*.partial'))
        self.assertEqual(len(copies), 1)
        self.assertRegex(copies[0].name, r'^latest\.[a-z0-9_]{8}\.partial$')
        self.assertEqual(list((self.store / 'models' / 'blobs').glob('*.partial')), [])
        self.assertFalse(models.is_installed(self.model))
        with patch.object(settings, 'rag_external_ollama', False):
            self.assertEqual(models.sweep_interrupted_installs(), [f'review-model/{copies[0].name} (0 MB)'])
        models.install_model(self.pkg, self.model)
        self.assertTrue(models.is_installed(self.model))
        self.assertEqual([p.name for p in self.store.rglob('*.partial')], [])

    def test_killed_install_is_not_activated(self):
        self.install_and_kill_before_link()
        self.assertFalse(models.manifest_path(self.model).exists())
        self.assertFalse(models.is_installed(self.model))

    def test_retry_after_killed_install_leaves_no_partial_copies(self):
        self.install_and_kill_before_link()
        self.install_and_kill_before_link()
        # Each kill skips _publish()'s cleanup and leaves a uniquely named copy;
        # the API's next start sweeps them before any install can run (#945).
        with patch.object(settings, 'rag_external_ollama', False):
            self.assertEqual(len(models.sweep_interrupted_installs()), 2)
        models.install_model(self.pkg, self.model)
        self.assertTrue(models.is_installed(self.model))
        self.assertEqual([p.name for p in self.store.rglob('*.partial')], [])


class InterruptedInstallSweepTests(BundleFixture):
    """The startup sweep of killed installs' blob copies (#945) and manifest copies (#969),
    with inert bytes."""

    def setUp(self):
        super().setUp()
        change = patch.object(settings, 'rag_external_ollama', False)
        change.start()
        self.addCleanup(change.stop)
        self.blob_name = self.digests[1].replace(':', '-')
        self.outside = self.root / 'outside'
        self.outside.mkdir()

    def blobs(self):
        folder = self.store / 'models' / 'blobs'
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def copy_name(self, random='k2x_9q0a'):
        return f'{self.blob_name}.{random}.partial'

    def library(self):
        folder = self.store / 'models' / 'manifests' / models.REGISTRY / models.NAMESPACE
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def manifest_copy_name(self, random='k2x_9q0a', tag='latest'):
        return f'{tag}.{random}.partial'

    def write(self, path, data=b'inert partial bytes', size=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'wb') as output:
            output.write(data)
            if size is not None:
                output.truncate(size)
        return path

    def test_blob_copies_are_removed_and_reported(self):
        blobs = self.blobs()
        small = self.write(blobs / self.copy_name('aaaaaaaa'))
        large = self.write(blobs / self.copy_name('bbbbbbbb'), size=2 * 1024 * 1024)
        real = self.write(blobs / self.blob_name, self.contents[1])
        self.assertEqual(models.sweep_interrupted_installs(),
                         [f'{small.name} (0 MB)', f'{large.name} (2 MB)'])
        self.assertFalse(small.exists())
        self.assertFalse(large.exists())
        self.assertEqual(real.read_bytes(), self.contents[1])

    def test_other_names_are_kept(self):
        blobs = self.blobs()
        hexpart = self.blob_name.split('-', 1)[1]
        kept = [self.write(blobs / name) for name in (
            self.blob_name,                                  # a real blob
            f'{self.blob_name}-partial',                     # other partial spellings
            f'{self.blob_name}-partial-0',
            f'{self.blob_name}.partial',
            f'{self.blob_name}.abcdefg.partial',             # 7 random characters
            f'{self.blob_name}.abcdefghi.partial',           # 9 random characters
            f'sha256-{hexpart.upper()}.abcdefgh.partial',    # upper-case hex
            f'{self.copy_name()}.tmp',
            'sha256-abc123.abcdefgh.partial',                # a short digest
        )]
        directory = blobs / self.copy_name('dddddddd')
        directory.mkdir()
        kept.append(directory)
        kept.append(self.write(blobs / 'sub' / self.copy_name()))
        self.assertEqual(models.sweep_interrupted_installs(), [])
        for path in kept:
            self.assertTrue(path.exists(), path.name)

    def test_a_link_with_a_matching_name_is_kept(self):
        target = self.write(self.outside / 'target.bin', b'keep')
        link = self.blobs() / self.copy_name()
        link.symlink_to(target)
        self.assertEqual(models.sweep_interrupted_installs(), [])
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b'keep')

    def test_a_linked_blobs_folder_is_refused(self):
        held = self.write(self.outside / self.copy_name())
        (self.store / 'models').mkdir(parents=True)
        (self.store / 'models' / 'blobs').symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            models.sweep_interrupted_installs()
        self.assertTrue(held.exists())

    def test_missing_folders_are_not_created(self):
        self.assertEqual(models.sweep_interrupted_installs(), [])
        self.assertFalse(self.store.exists())
        (self.store / 'models').mkdir(parents=True)
        self.assertEqual(models.sweep_interrupted_installs(), [])
        self.assertFalse((self.store / 'models' / 'blobs').exists())
        # No manifests folder: the blob copies are still removed (#969).
        copy = self.write(self.blobs() / self.copy_name())
        self.assertEqual(models.sweep_interrupted_installs(), [f'{copy.name} (0 MB)'])
        self.assertFalse((self.store / 'models' / 'manifests').exists())
        # A manifests folder without the registry or library folder is not filled in.
        (self.store / 'models' / 'manifests').mkdir()
        self.assertEqual(models.sweep_interrupted_installs(), [])
        self.assertEqual(list((self.store / 'models' / 'manifests').iterdir()), [])

    def test_an_external_ollama_store_is_not_swept(self):
        copy = self.write(self.blobs() / self.copy_name())
        manifest_copy = self.write(self.library() / 'm' / self.manifest_copy_name())
        with patch.object(settings, 'rag_external_ollama', True):
            self.assertEqual(models.sweep_interrupted_installs(), [])
        self.assertTrue(copy.exists())
        self.assertTrue(manifest_copy.exists())

    def test_a_failed_removal_is_logged_and_the_others_are_still_removed(self):
        blobs = self.blobs()
        stuck = self.write(blobs / self.copy_name('aaaaaaaa'))
        other = self.write(blobs / self.copy_name('bbbbbbbb'))
        unlink = Path.unlink
        def refuse(path, *args, **kwargs):
            if path.name == stuck.name:
                raise PermissionError('read-only store')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', refuse), \
             self.assertLogs('services.model_bundle', 'ERROR') as logged:
            removed = models.sweep_interrupted_installs()
        self.assertEqual(removed, [f'{other.name} (0 MB)'])
        self.assertIn('Could not remove', '\n'.join(logged.output))
        self.assertTrue(stuck.exists())
        self.assertFalse(other.exists())

    def test_manifest_copies_are_removed_and_reported(self):
        # #969: a kill as the manifest is published leaves its copy beside it.
        blob_copy = self.write(self.blobs() / self.copy_name())
        library = self.library()
        real = self.write(library / 'm' / 'latest', b'{"real": "manifest"}')
        copy = self.write(library / 'm' / self.manifest_copy_name('aaaaaaaa'))
        dotted = self.write(library / 'phi3.5' / self.manifest_copy_name('b_c9d0e1', tag='3.8b'))
        self.assertEqual(models.sweep_interrupted_installs(), [
            f'{blob_copy.name} (0 MB)',
            f'm/{copy.name} (0 MB)',
            f'phi3.5/{dotted.name} (0 MB)',
        ])
        self.assertFalse(copy.exists())
        self.assertFalse(dotted.exists())
        self.assertEqual(real.read_bytes(), b'{"real": "manifest"}')

    def test_other_manifest_names_and_places_are_kept(self):
        library = self.library()
        manifests = self.store / 'models' / 'manifests'
        kept = [self.write(library / 'm' / name) for name in (
            'latest',                                       # a real manifest
            'latest.partial',
            'latest.abcdefg.partial',                        # 7 random characters
            'latest.abcdefghi.partial',                      # 9 random characters
            'latest.ABCDEFGH.partial',                       # upper-case random part
            f'{self.manifest_copy_name()}.tmp',
            '.abcdefgh.partial',                             # no tag
            '-latest.abcdefgh.partial',                      # not a tag
        )]
        kept.append(self.write(library / self.manifest_copy_name()))             # directly in library/
        kept.append(self.write(library / 'm' / 'sub' / self.manifest_copy_name()))
        kept.append(self.write(manifests / models.REGISTRY / 'other' / 'm' / self.manifest_copy_name()))
        kept.append(self.write(manifests / 'hf.co' / models.NAMESPACE / 'm' / self.manifest_copy_name()))
        kept.append(self.write(manifests / self.manifest_copy_name()))
        directory = library / 'm' / self.manifest_copy_name('dddddddd')
        directory.mkdir()
        kept.append(directory)
        self.assertEqual(models.sweep_interrupted_installs(), [])
        for path in kept:
            self.assertTrue(path.exists(), path)

    def test_a_manifest_link_with_a_matching_name_is_kept(self):
        target = self.write(self.outside / 'target.json', b'keep')
        link = self.library() / 'm' / self.manifest_copy_name()
        link.parent.mkdir()
        link.symlink_to(target)
        self.assertEqual(models.sweep_interrupted_installs(), [])
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b'keep')

    def test_a_linked_model_folder_is_not_entered(self):
        held = self.write(self.outside / 'm' / self.manifest_copy_name())
        (self.library() / 'm').symlink_to(self.outside / 'm', target_is_directory=True)
        self.assertEqual(models.sweep_interrupted_installs(), [])
        self.assertTrue(held.exists())

    def test_a_linked_library_folder_is_refused_before_anything_is_removed(self):
        blob_copy = self.write(self.blobs() / self.copy_name())
        held = self.write(self.outside / 'm' / self.manifest_copy_name())
        registry = self.store / 'models' / 'manifests' / models.REGISTRY
        registry.mkdir(parents=True)
        (registry / models.NAMESPACE).symlink_to(self.outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            models.sweep_interrupted_installs()
        self.assertTrue(blob_copy.exists())
        self.assertTrue(held.exists())

    def test_a_linked_manifests_or_registry_folder_is_refused_before_anything_is_removed(self):
        # #969: the same refusal as a linked library folder, one level and two levels up.
        for linked in (('manifests',), ('manifests', models.REGISTRY)):
            with self.subTest(linked='/'.join(linked)):
                blob_copy = self.write(self.blobs() / self.copy_name())
                outside = self.outside / '-'.join(linked)
                held = self.write(outside.joinpath(*(('manifests', models.REGISTRY)[len(linked):]),
                                                   models.NAMESPACE, 'm', self.manifest_copy_name()))
                link = self.store / 'models' / Path(*linked)
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(outside, target_is_directory=True)
                try:
                    with self.assertRaises(ValueError):
                        models.sweep_interrupted_installs()
                    self.assertTrue(blob_copy.exists())
                    self.assertTrue(held.exists())
                finally:
                    link.unlink()

    def test_a_large_manifest_copy_is_reported_in_mb(self):
        copy = self.write(self.library() / 'm' / self.manifest_copy_name(), size=3 * 1024 * 1024)
        self.assertEqual(models.sweep_interrupted_installs(), [f'm/{copy.name} (3 MB)'])
        self.assertFalse(copy.exists())

    def test_a_failed_manifest_removal_is_logged_and_the_others_are_still_removed(self):
        library = self.library()
        stuck = self.write(library / 'm' / self.manifest_copy_name('aaaaaaaa'))
        other = self.write(library / 'm' / self.manifest_copy_name('bbbbbbbb'))
        unlink = Path.unlink
        def refuse(path, *args, **kwargs):
            if path.name == stuck.name:
                raise PermissionError('read-only store')
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', refuse), \
             self.assertLogs('services.model_bundle', 'ERROR') as logged:
            removed = models.sweep_interrupted_installs()
        self.assertEqual(removed, [f'm/{other.name} (0 MB)'])
        self.assertIn('Could not remove', '\n'.join(logged.output))
        self.assertTrue(stuck.exists())
        self.assertFalse(other.exists())

    def refuse_listing(self, folder):
        """Patch Path.iterdir to raise for `folder` only (#982)."""
        iterdir = Path.iterdir
        def refuse(path):
            if path.resolve() == folder.resolve():
                raise PermissionError('unreadable folder')
            return iterdir(path)
        return patch.object(Path, 'iterdir', refuse)

    def test_an_unreadable_model_folder_is_logged_and_the_others_are_swept(self):
        # #982: an error listing one model folder no longer stops the sweep.
        blob_copy = self.write(self.blobs() / self.copy_name())
        library = self.library()
        held = self.write(library / 'a' / self.manifest_copy_name('aaaaaaaa'))
        other = self.write(library / 'b' / self.manifest_copy_name('bbbbbbbb'))
        with self.refuse_listing(library / 'a'), \
             self.assertLogs('services.model_bundle', 'ERROR') as logged:
            removed = models.sweep_interrupted_installs()
        self.assertEqual(removed, [f'{blob_copy.name} (0 MB)', f'b/{other.name} (0 MB)'])
        self.assertIn('Could not list', '\n'.join(logged.output))
        self.assertTrue(held.exists())
        self.assertFalse(other.exists())
        self.assertFalse(blob_copy.exists())

    def test_an_unreadable_library_folder_is_logged_and_blob_copies_are_reported(self):
        # #982: the blob copies already removed are still returned, so startup logs them.
        blob_copy = self.write(self.blobs() / self.copy_name())
        library = self.library()
        held = self.write(library / 'm' / self.manifest_copy_name())
        with self.refuse_listing(library), \
             self.assertLogs('services.model_bundle', 'ERROR') as logged:
            removed = models.sweep_interrupted_installs()
        self.assertEqual(removed, [f'{blob_copy.name} (0 MB)'])
        self.assertIn('Could not list', '\n'.join(logged.output))
        self.assertTrue(held.exists())
        self.assertFalse(blob_copy.exists())

    def test_a_tag_shaped_like_a_temporary_copy_is_refused(self):
        # #982: the sweep would remove such a manifest, so no model may use the tag.
        for model in ('m:latest.k2x_9q0a.partial', 'phi3.5:3.8b.b_c9d0e1.partial'):
            with self.subTest(model=model):
                with self.assertRaisesRegex(ValueError, 'temporary copy'):
                    models.split_ref(model)
                self.assertFalse(models.supports_name(model))
        for tag in ('latest', '3.8b', 'x.partial', 'x.abcdefg.partial', 'x.abcdefghi.partial'):
            with self.subTest(tag=tag):
                self.assertEqual(models.split_ref(f'm:{tag}'), ('m', tag))
                self.assertTrue(models.supports_name(f'm:{tag}'))

    def test_a_model_folder_that_vanishes_after_listing_is_skipped(self):
        # #982: lstat is inside the same guard as the listing; a folder removed
        # between the listing and its lstat is skipped and the others are swept.
        library = self.library()
        gone = library / 'a'
        self.write(gone / self.manifest_copy_name('aaaaaaaa'))
        other = self.write(library / 'b' / self.manifest_copy_name('bbbbbbbb'))
        lstat = Path.lstat
        def vanish(path, *args, **kwargs):
            if path.name == 'a' and path.parent.name == models.NAMESPACE:
                raise FileNotFoundError('removed after the listing')
            return lstat(path, *args, **kwargs)
        with patch.object(Path, 'lstat', vanish), \
             self.assertLogs('services.model_bundle', 'ERROR') as logged:
            removed = models.sweep_interrupted_installs()
        self.assertEqual(removed, [f'b/{other.name} (0 MB)'])
        self.assertIn('Could not list', '\n'.join(logged.output))
        self.assertTrue((gone / self.manifest_copy_name('aaaaaaaa')).exists())
        self.assertFalse(other.exists())

    def test_a_temporary_shaped_tag_is_never_installed_or_exported(self):
        # #982: every store path for such a tag is refused, so an install from a
        # package that carries one writes nothing the sweep would then remove.
        tag = 'latest.k2x_9q0a.partial'
        model = f'review-model:{tag}'
        shaped = self.pkg / 'models' / 'review-model' / tag
        (shaped / 'blobs').mkdir(parents=True)
        (shaped / 'manifest.json').write_bytes(self.manifest_bytes)
        for digest, data in zip(self.digests, self.contents):
            (shaped / 'blobs' / digest.replace(':', '-')).write_bytes(data)
        self.assertEqual(models.bundled_models(self.pkg),
                         ['review-model:latest', f'review-model:{tag}'])
        calls = {
            'install_model': lambda: models.install_model(self.pkg, model),
            'manifest_path': lambda: models.manifest_path(model),
            'model_ref': lambda: models.model_ref(model),
            'installed_state': lambda: models.installed_state(model),
            'bundled_source': lambda: models.bundled_source(self.pkg, model),
            'export_model': lambda: models.export_model(model, self.root / 'stage'),
        }
        for name, call in calls.items():
            with self.subTest(call=name), self.assertRaisesRegex(ValueError, 'temporary copy'):
                call()
        self.assertFalse(models.is_installed(model))
        self.assertFalse(models.supports_name(model))
        self.assertFalse(self.store.exists() and list(self.store.rglob('*')))
        self.assertFalse((self.root / 'stage').exists())

    def test_every_tag_split_ref_accepts_survives_the_sweep(self):
        # #982: the refusal and the sweep agree. A manifest under any tag that
        # split_ref accepts is kept; only the refused shapes would be removed.
        # The upper-case variants use 'y.' so they don't share a file with a refused
        # name on a case-insensitive file system (macOS).
        accepted = ('latest', '3.8b', 'x.partial', 'x.abcdefg.partial', 'x.abcdefghi.partial',
                    'y.ABCDEFGH.partial', 'x.abc-efgh.partial', 'y.abcdefgh.Partial',
                    'x.abcdefgh.partial.1', 'x.abcdefgh.partials', 'x.abcdefgh_partial',
                    'abcdefgh.partial')
        refused = ('x.abcdefgh.partial', 'a.b.c.abcdefgh.partial', 'x.________.partial',
                   'X-1.00000000.partial', 'latest.k2x_9q0a.partial', 'x..abcdefgh.partial')
        manifests = []
        for tag in accepted:
            with self.subTest(tag=tag):
                path = models.manifest_path(f'm:{tag}')
                manifests.append(self.write(path, b'{"real": "manifest"}'))
        for tag in refused:
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, 'temporary copy'):
                models.split_ref(f'm:{tag}')
            # What the refusal protects against: the sweep removes a file of that name.
            self.write(self.library() / 'm' / tag)
        removed = models.sweep_interrupted_installs()
        self.assertEqual(sorted(removed), sorted(f'm/{tag} (0 MB)' for tag in refused))
        for path in manifests:
            with self.subTest(kept=path.name):
                self.assertEqual(path.read_bytes(), b'{"real": "manifest"}')


class InstallCheckGuardTests(unittest.TestCase):
    """05_transfer.sh's install-then-report check (#452) refuses a models dir other
    than /ollama before it computes or writes anything (#582, #924). The suite's
    own heredoc runs here, not a copy, with the models dir at a temporary path."""

    MARKER = 'alias, name = "vfy-install-alias:latest"'

    def block(self):
        """(the heredoc's Python, the shell lines after it up to the block's `else`)."""
        root = repository_root()
        if root is None: self.skipTest(NEEDS_REPOSITORY)
        script = (root / 'scripts/verify/05_transfer.sh').read_text()
        found = [m for m in re.finditer(r"<<'ENDPY'\n(.*?)\nENDPY\n", script, re.S) if self.MARKER in m.group(1)]
        self.assertEqual(len(found), 1)
        return found[0].group(1), script[found[0].end():script.index('\nelse\n', found[0].end())]

    def test_refusal_writes_nothing_and_stops_the_check(self):
        code, _ = self.block()
        from services import importer
        def reached(*args, **kwargs):
            raise AssertionError('the install check went past the /ollama guard')
        with tempfile.TemporaryDirectory() as temp:
            store = Path(temp) / 'store'
            store.mkdir()
            for models_dir in (store, store / 'missing'):
                with self.subTest(models_dir=str(models_dir)):
                    printed = io.StringIO()
                    with patch.object(settings, 'ollama_models_dir', str(models_dir)), \
                         patch.object(importer, '_ollama_reports', reached), \
                         patch.object(models, 'install_model', reached), \
                         redirect_stdout(printed), self.assertRaises(SystemExit) as stopped:
                        exec(compile(code, '05_transfer.sh (#452 install check)', 'exec'), {'__name__': '__main__'})
                    self.assertEqual(stopped.exception.code, 0)
                    self.assertEqual(json.loads(printed.getvalue()), {'error': (
                        f'OLLAMA_MODELS_DIR is {str(models_dir)!r}, not /ollama, '
                        'the path the mount guard checked; nothing was written')})
                    self.assertEqual(list(store.rglob('*')), [])  # nothing written, `missing` not created

    def test_refusal_message_is_printed_before_the_checks(self):
        _, shell = self.block()
        lines = shell.splitlines()
        printed = [i for i, line in enumerate(lines) if 'printf' in line and '"$(al error)"' in line]
        checks = [i for i, line in enumerate(lines) if line.lstrip().startswith('check_eq ') and '$(al ' in line]
        self.assertEqual(len(printed), 1)
        self.assertEqual(len(checks), 5)
        self.assertLess(printed[0], checks[0])


class ImplementationTests(unittest.TestCase):
    def test_embedded_model_source_matches_runtime(self):
        root = repository_root()
        if root is None: self.skipTest(NEEDS_REPOSITORY)
        text = (root / 'IMPLEMENTATION.md').read_text()
        for name, fence, language in [('api/services/model_bundle.py', '```', 'python'),
                                      ('scripts/verify/model_integrity.py', '```', 'python'),
                                      ('scripts/verify/README.md', '````', 'markdown')]:
            with self.subTest(file=name):
                header = '### ' + name + '\n\n' + fence + language + '\n'
                start = text.index(header) + len(header)
                end = text.index('\n' + fence + '\n', start)
                self.assertEqual(text[start:end], (root / name).read_text().rstrip('\n'))


if __name__ == '__main__': unittest.main()
