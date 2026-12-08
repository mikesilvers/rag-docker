"""The package listing reads each manifest without decompressing the package (issue #383),
and lists a package whose manifest has wrongly typed fields as unreadable (issue #451).

Runs with the API's dependencies, in the built API image with no network
(`05_transfer.sh`):

    docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api \\
      "$(docker compose images -q api)" python scripts/tests/test_package_listing.py

Each test points the exports folder at a fresh temporary folder and writes its
packages there. `GET /packages` goes through `main.app` with FastAPI's TestClient,
without the lifespan; nothing reaches a backend.
"""
import contextlib
import gzip
import io
import json
import os
import sys
import tarfile
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.environ.get("RAG_TEST_API_DIR") or str(Path(__file__).resolve().parents[2] / "api"))

from fastapi.testclient import TestClient

from config import settings
from main import app
from auth import testing as auth_testing  # a real session in a temporary store (#25)
from services import packager

ROOT = Path(__file__).resolve().parents[2]
STEM = "ragpkg-policies-20260918T153127Z-c5c39e72"
MANIFEST = {
    "package_format": 1,
    "created_at": "2026-09-18T15:31:27Z",
    "collection": {"name": "Policies", "chunk_count": 1842, "source_document_count": 0},
    "fidelity": "chunks-only",
    "files": {},
}
# What reading only the manifest may cost, in bytes read from the file. The
# packages below carry several MiB of incompressible data after it.
READ_BOUND = 1024 * 1024
# The manifest size bound, SPECIFICATIONS.md `GET /packages`.
MANIFEST_LIMIT = 16 * 1024 * 1024
# expires_at is null for a package this instance didn't export (#677).
NULLS = {"collection": None, "chunk_count": None, "fidelity": None, "created_at": None, "expires_at": None}


def write_archive(path, members):
    """Write a .tar.gz of (name, bytes) pairs in the given order; bytes None is a directory."""
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            else:
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
    return path


def manifest_first(path, after=b"", manifest=None):
    body = json.dumps(MANIFEST if manifest is None else manifest).encode()
    return write_archive(path, [(STEM, None), (f"{STEM}/manifest.json", body),
                                (f"{STEM}/chunks.jsonl", after)])


class CountingFile(io.FileIO):
    """A file that counts the bytes read from it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bytes_read = 0

    def read(self, size=-1):
        data = super().read(size)
        self.bytes_read += len(data or b"")
        return data

    def readall(self):
        data = super().readall()
        self.bytes_read += len(data)
        return data

    def readinto(self, buffer):
        count = super().readinto(buffer)
        self.bytes_read += count or 0
        return count


@contextlib.contextmanager
def counting_reads():
    """Route every archive opened by path through a CountingFile; yields the files."""
    real_open = tarfile.open
    opened = []

    def counted(name=None, mode="r", fileobj=None, **kwargs):
        if name is not None and fileobj is None and mode.startswith("r"):
            fileobj = CountingFile(name, "rb")
            opened.append(fileobj)
        return real_open(name, mode, fileobj, **kwargs)

    with patch.object(tarfile, "open", counted):
        try:
            yield opened
        finally:
            for fh in opened:
                fh.close()


class ListingTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.exports = Path(self.tmp.name)
        patcher = patch.object(settings, "exports_dir", str(self.exports))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def listing(self):
        response = TestClient(app, headers=auth_testing.headers(), raise_server_exceptions=False).get("/packages")
        self.assertEqual(response.status_code, 200, response.text)
        return {p["filename"]: p for p in response.json()["packages"]}

    def assert_readable(self, entry):
        self.assertEqual(entry["collection"], "Policies")
        self.assertEqual(entry["chunk_count"], 1842)
        self.assertEqual(entry["fidelity"], "chunks-only")
        self.assertEqual(entry["created_at"], "2026-09-18T15:31:27Z")
        self.assertTrue(entry["readable"])

    def test_package_cut_off_after_its_manifest_still_lists(self):
        path = manifest_first(self.exports / f"{STEM}.tar.gz", after=os.urandom(1024 * 1024))
        with path.open("r+b") as fh:
            fh.truncate(path.stat().st_size // 2)
        self.assertEqual(packager.read_manifest(path), MANIFEST)
        self.assert_readable(self.listing()[path.name])

    def test_listing_reads_only_up_to_the_manifest(self):
        path = manifest_first(self.exports / f"{STEM}.tar.gz", after=os.urandom(8 * 1024 * 1024))
        self.assertGreater(path.stat().st_size, 8 * 1024 * 1024)
        with counting_reads() as opened:
            self.assertEqual(packager.read_manifest(path), MANIFEST)
        self.assertEqual(len(opened), 1)
        self.assertLess(opened[0].bytes_read, READ_BOUND)

    def test_oversized_manifest_is_unreadable_and_not_read(self):
        # Valid JSON, but over the bound; random hex keeps the file several MiB.
        big = dict(MANIFEST, padding=os.urandom(MANIFEST_LIMIT // 2).hex())
        path = manifest_first(self.exports / f"{STEM}.tar.gz", manifest=big)
        with counting_reads() as opened:
            with self.assertRaises(ValueError):
                packager.read_manifest(path)
        self.assertLess(opened[0].bytes_read, READ_BOUND)
        self.assertEqual(self.listing()[path.name], dict(
            filename=path.name, size_bytes=path.stat().st_size, readable=False, encrypted=False, encryption="none", key_on_server=False, **NULLS))

    def test_manifest_size_bound_is_inclusive(self):
        # Boundary of the bound: exactly MANIFEST_LIMIT bytes lists, one byte more does not.
        base = len(json.dumps(dict(MANIFEST, padding="")).encode())
        at_limit = dict(MANIFEST, padding="a" * (MANIFEST_LIMIT - base))
        self.assertEqual(len(json.dumps(at_limit).encode()), MANIFEST_LIMIT)
        path = manifest_first(self.exports / f"{STEM}.tar.gz", manifest=at_limit)
        self.assertEqual(packager.read_manifest(path), at_limit)
        self.assert_readable(self.listing()[path.name])
        over = dict(MANIFEST, padding="a" * (MANIFEST_LIMIT - base + 1))
        path = manifest_first(self.exports / f"{STEM}.tar.gz", manifest=over)
        with self.assertRaises(ValueError):
            packager.read_manifest(path)
        self.assertFalse(self.listing()[path.name]["readable"])

    def test_unreadable_files_are_listed_readable_false(self):
        good = manifest_first(self.exports / f"{STEM}.tar.gz")
        bad = {
            "not-gzip": lambda p: p.write_bytes(b"this is not a package"),
            "empty": lambda p: p.write_bytes(b""),
            "no-manifest": lambda p: write_archive(p, [("x", None), ("x/chunks.jsonl", b"{}\n")]),
            "nested-manifest": lambda p: write_archive(
                p, [("x", None), ("x/sub", None), ("x/sub/manifest.json", json.dumps(MANIFEST).encode())]),
            "invalid-json": lambda p: write_archive(p, [("x", None), ("x/manifest.json", b'{"package_format": 1,')]),
            "not-utf8": lambda p: write_archive(p, [("x", None), ("x/manifest.json", b'{"a": "\xff\xfe"}')]),
            "json-array": lambda p: write_archive(p, [("x", None), ("x/manifest.json", b'["Policies"]')]),
        }
        for name, make in bad.items():
            make(self.exports / f"ragpkg-{name}.tar.gz")
        listed = self.listing()
        self.assertEqual(set(listed), {good.name} | {f"ragpkg-{n}.tar.gz" for n in bad})
        self.assert_readable(listed[good.name])
        for name in bad:
            path = self.exports / f"ragpkg-{name}.tar.gz"
            with self.subTest(file=name):
                self.assertEqual(listed[path.name], dict(
                    filename=path.name, size_bytes=path.stat().st_size, readable=False, encrypted=False, encryption="none", key_on_server=False, **NULLS))

    def test_wrongly_typed_manifest_fields_are_listed_unreadable(self):
        # Each case replaces one listed value with a wrong JSON type (#451).
        good = manifest_first(self.exports / f"{STEM}.tar.gz")
        collection = MANIFEST["collection"]
        bad = {
            "collection-string": dict(MANIFEST, collection="Policies"),
            "name-number": dict(MANIFEST, collection=dict(collection, name=5)),
            "count-string": dict(MANIFEST, collection=dict(collection, chunk_count="12")),
            "count-fraction": dict(MANIFEST, collection=dict(collection, chunk_count=1.5)),
            "count-float": dict(MANIFEST, collection=dict(collection, chunk_count=12.0)),
            "count-boolean": dict(MANIFEST, collection=dict(collection, chunk_count=True)),
            "fidelity-number": dict(MANIFEST, fidelity=1),
            "created-at-number": dict(MANIFEST, created_at=20260918),
        }
        for name, manifest in bad.items():
            manifest_first(self.exports / f"ragpkg-{name}.tar.gz", manifest=manifest)
        listed = self.listing()
        self.assertEqual(set(listed), {good.name} | {f"ragpkg-{n}.tar.gz" for n in bad})
        self.assert_readable(listed[good.name])
        for name in bad:
            path = self.exports / f"ragpkg-{name}.tar.gz"
            with self.subTest(file=name):
                self.assertEqual(listed[path.name], dict(
                    filename=path.name, size_bytes=path.stat().st_size, readable=False, encrypted=False, encryption="none", key_on_server=False, **NULLS))

    def test_structured_values_are_listed_unreadable(self):
        # An array or object where a listed value belongs is a wrong JSON type too (#451).
        good = manifest_first(self.exports / f"{STEM}.tar.gz")
        collection = MANIFEST["collection"]
        bad = {
            "collection-array": dict(MANIFEST, collection=[collection]),
            "name-object": dict(MANIFEST, collection=dict(collection, name={"name": "Policies"})),
            "count-array": dict(MANIFEST, collection=dict(collection, chunk_count=[12])),
            "fidelity-array": dict(MANIFEST, fidelity=["chunks-only"]),
            "created-at-object": dict(MANIFEST, created_at={"at": "2026-09-18T15:31:27Z"}),
        }
        for name, manifest in bad.items():
            manifest_first(self.exports / f"ragpkg-{name}.tar.gz", manifest=manifest)
        listed = self.listing()
        self.assertEqual(set(listed), {good.name} | {f"ragpkg-{n}.tar.gz" for n in bad})
        self.assert_readable(listed[good.name])
        for name in bad:
            path = self.exports / f"ragpkg-{name}.tar.gz"
            with self.subTest(file=name):
                self.assertEqual(listed[path.name], dict(
                    filename=path.name, size_bytes=path.stat().st_size, readable=False, encrypted=False, encryption="none", key_on_server=False, **NULLS))

    def test_well_typed_values_are_listed_unchanged(self):
        # Only JSON types are checked: an int count of any value, and any strings, list as they are.
        collection = MANIFEST["collection"]
        cases = {
            "count-zero": dict(MANIFEST, collection=dict(collection, chunk_count=0)),
            "count-negative": dict(MANIFEST, collection=dict(collection, chunk_count=-1)),
            "empty-strings": dict(MANIFEST, collection=dict(collection, name=""), fidelity="", created_at=""),
        }
        for name, manifest in cases.items():
            manifest_first(self.exports / f"ragpkg-{name}.tar.gz", manifest=manifest)
        listed = self.listing()
        for name, manifest in cases.items():
            path = self.exports / f"ragpkg-{name}.tar.gz"
            with self.subTest(file=name):
                self.assertEqual(listed[path.name], dict(
                    filename=path.name, size_bytes=path.stat().st_size, readable=True,
                    encrypted=False, encryption="none", key_on_server=False,
                    collection=manifest["collection"]["name"],
                    chunk_count=manifest["collection"]["chunk_count"],
                    fidelity=manifest["fidelity"], created_at=manifest["created_at"], expires_at=None))

    def test_null_or_absent_fields_list_as_null(self):
        cases = {
            "collection-null": dict(MANIFEST, collection=None, fidelity=None, created_at=None),
            "fields-absent": {"package_format": 1, "files": {}},
        }
        for name, manifest in cases.items():
            manifest_first(self.exports / f"ragpkg-{name}.tar.gz", manifest=manifest)
        listed = self.listing()
        for name in cases:
            path = self.exports / f"ragpkg-{name}.tar.gz"
            with self.subTest(file=name):
                self.assertEqual(listed[path.name], dict(
                    filename=path.name, size_bytes=path.stat().st_size, readable=True, encrypted=False, encryption="none", key_on_server=False, **NULLS))

    def test_new_archives_put_the_manifest_first(self):
        stage = Path(self.tmp.name) / "stage"
        (stage / "goldstandard").mkdir(parents=True)
        (stage / "sources").mkdir()
        files = {
            "README.md": b"readme", "chunks.jsonl": b"{}\n", "collection.json": b"{}",
            "manifest.json": json.dumps(MANIFEST).encode(), "retrieval_config.json": b"{}",
            "goldstandard/s1.json": b"{}", "sources/index.json": b"{}", "sources/abc": b"raw",
        }
        for rel, data in files.items():
            (stage / rel).write_bytes(data)
        new = Path(self.tmp.name) / "new.tar.gz"
        packager._write_archive(stage, STEM, new)
        old = Path(self.tmp.name) / "old.tar.gz"
        with tarfile.open(old, "w:gz") as tar:
            tar.add(stage, arcname=STEM)
        with tarfile.open(new, "r:gz") as tar:
            names = tar.getnames()
            contents = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
        with tarfile.open(old, "r:gz") as tar:
            old_names = tar.getnames()
        manifest = f"{STEM}/manifest.json"
        self.assertEqual(names[:2], [STEM, manifest])
        self.assertEqual(names[2:], [n for n in old_names if n not in (STEM, manifest)])
        self.assertEqual(contents, {f"{STEM}/{rel}": data for rel, data in files.items()})

    def test_older_member_order_still_lists(self):
        # Before #383, chunks.jsonl (and README.md, collection.json) came first.
        path = write_archive(self.exports / f"{STEM}.tar.gz", [
            (STEM, None), (f"{STEM}/README.md", b"readme"),
            (f"{STEM}/chunks.jsonl", os.urandom(256 * 1024)),
            (f"{STEM}/collection.json", b"{}"),
            (f"{STEM}/manifest.json", json.dumps(MANIFEST).encode()),
            (f"{STEM}/retrieval_config.json", b"{}")])
        self.assertEqual(packager.read_manifest(path), MANIFEST)
        self.assert_readable(self.listing()[path.name])

    def assert_unreadable(self, path):
        self.assertEqual(self.listing()[path.name], dict(
            filename=path.name, size_bytes=path.stat().st_size, readable=False, encrypted=False,
            encryption="none", key_on_server=False, **NULLS))

    def test_a_huge_long_name_record_is_refused_unread(self):
        # The listing reads headers through import's bounded reader (#1050): a GNU long-name
        # record of 200 MiB of zeros, about 200 KB compressed, is refused before it is read.
        path = self.exports / "ragpkg-huge.tar.gz"
        size = 200 * 1024 * 1024
        record = tarfile.TarInfo("././@LongLink")
        record.type, record.size = tarfile.GNUTYPE_LONGNAME, size
        with gzip.open(path, "wb") as out:
            out.write(record.tobuf(format=tarfile.GNU_FORMAT))
            zeros = bytes(1024 * 1024)
            for _ in range(size // len(zeros)):
                out.write(zeros)
            out.write(tarfile.TarInfo(f"{STEM}/manifest.json").tobuf(format=tarfile.GNU_FORMAT))
        self.assertLess(path.stat().st_size, 1024 * 1024)
        tracemalloc.start()
        try:
            with self.assertRaises(packager.PackageError) as caught:
                packager.read_manifest(path)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(caught.exception.code, "PACKAGE_UNREADABLE")
        self.assertEqual(caught.exception.message,
                         "Package contains an entry with more than 65,536 bytes of archive header "
                         "records (long names, PAX records or a sparse map), which is not allowed.")
        self.assertEqual(caught.exception.detail, {"limit": 65536})
        self.assertLess(peak, 16 * 1024 * 1024)
        self.assert_unreadable(path)

    def test_oversized_pax_records_and_global_headers_list_unreadable(self):
        body = json.dumps(MANIFEST).encode()

        def package(name, top_pax=None, global_pax=None):
            path = self.exports / name
            with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT,
                              pax_headers=global_pax) as tar:
                top = tarfile.TarInfo(STEM)
                top.type, top.mode = tarfile.DIRTYPE, 0o755
                top.pax_headers = top_pax or {}
                tar.addfile(top)
                info = tarfile.TarInfo(f"{STEM}/manifest.json")
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
            return path

        cases = {
            "pax-record": (package("ragpkg-pax.tar.gz", top_pax={"comment": "x" * 70000}),
                           "Package contains an entry with more than 65,536 bytes"),
            "global-header": (package("ragpkg-global.tar.gz", global_pax={"comment": "g"}),
                              "Package contains a global PAX header"),
        }
        for case, (path, message) in cases.items():
            with self.subTest(case=case):
                with self.assertRaises(packager.PackageError) as caught:
                    packager.read_manifest(path)
                self.assertEqual(caught.exception.code, "PACKAGE_UNREADABLE")
                self.assertTrue(caught.exception.message.startswith(message),
                                caught.exception.message)
                self.assert_unreadable(path)

    def test_a_writer_package_lists(self):
        # Every member the writer writes has a PAX header (#908); the bounded listing reads it.
        stage = Path(self.tmp.name) / "stage"
        stage.mkdir()
        (stage / "manifest.json").write_bytes(json.dumps(MANIFEST).encode())
        (stage / "README.md").write_bytes(b"readme")
        (stage / "chunks.jsonl").write_bytes(b"{}\n")
        path = self.exports / f"{STEM}.tar.gz"
        packager._write_archive(stage, STEM, path)
        self.assertEqual(packager.read_manifest(path), MANIFEST)
        self.assert_readable(self.listing()[path.name])

    def test_member_names_over_the_bound_list_unreadable(self):
        # Reviewer (#1050): the listing also applies import's bound on member names. With a
        # 5-entry cap (5,120 bytes of names) the top directory and three 1,842-byte names come
        # to 5,567 bytes at the fourth member, 3 entries in, so the name bound refuses before
        # the member cap (#1053); read with a 100-entry cap.
        body = json.dumps(MANIFEST).encode()
        members = [(STEM, None)] + [(f"{STEM}/{k}" + "c" * 1799, b"")
                                    for k in range(3)] + [(f"{STEM}/manifest.json", body)]
        path = write_archive(self.exports / f"{STEM}.tar.gz", members)
        with patch.object(settings, "max_package_members", 5):
            with self.assertRaises(packager.PackageError) as caught:
                packager.read_manifest(path)
            self.assertEqual(caught.exception.code, "PACKAGE_UNREADABLE")
            self.assertEqual(caught.exception.message,
                             f"'{path.name}' has more than 5,120 bytes of member names (1,024 for "
                             f"each entry MAX_PACKAGE_MEMBERS allows), so nothing from it was imported.")
            self.assertEqual(caught.exception.detail, {"limit": 5120})
            self.assert_unreadable(path)
        with patch.object(settings, "max_package_members", 100):
            self.assertEqual(packager.read_manifest(path), MANIFEST)

    def chunks_first(self, name):
        """A package of its top directory, 20 empty files, then the manifest: 22 entries."""
        body = json.dumps(MANIFEST).encode()
        members = [(STEM, None)] + [(f"{STEM}/chunk-{i:02d}", b"") for i in range(20)]
        return write_archive(self.exports / name, members + [(f"{STEM}/manifest.json", body)])

    def assert_too_many(self, path, cap):
        with self.assertRaises(packager.PackageError) as caught:
            packager.read_manifest(path)
        self.assertEqual(caught.exception.code, "PACKAGE_TOO_MANY_MEMBERS")
        self.assertEqual(caught.exception.message,
                         f"'{path.name}' holds more than {cap:,} entries, the most a package may "
                         f"hold (MAX_PACKAGE_MEMBERS), so nothing from it was imported.")
        self.assertEqual(caught.exception.detail, {"limit": cap})
        self.assert_unreadable(path)

    def test_members_over_the_cap_list_unreadable(self):
        # The listing counts entries as import does (#1053): the manifest's own entry counts,
        # and so does each folder a path implies.
        path = self.chunks_first("ragpkg-chunks.tar.gz")
        with patch.object(settings, "max_package_members", 21):
            self.assert_too_many(path, 21)
        with patch.object(settings, "max_package_members", 22):
            self.assertEqual(packager.read_manifest(path), MANIFEST)
            self.assert_readable(self.listing()[path.name])
        body = json.dumps(MANIFEST).encode()
        deep = write_archive(self.exports / "ragpkg-deep.tar.gz",
                             [(f"{STEM}/a/b/c/file", b""), (f"{STEM}/manifest.json", body)])
        with patch.object(settings, "max_package_members", 5):
            self.assert_too_many(deep, 5)
        with patch.object(settings, "max_package_members", 6):
            self.assertEqual(packager.read_manifest(deep), MANIFEST)
            self.assert_readable(self.listing()[deep.name])

    def test_members_read_past_are_not_kept(self):
        # tarfile keeps every member it reads; the listing drops each once read (#1062).
        path = self.chunks_first(f"{STEM}.tar.gz")
        real_next = tarfile.TarFile.next
        held = []

        def counted(tar):
            member = real_next(tar)
            held.append(len(tar.members))
            return member

        with patch.object(tarfile.TarFile, "next", counted):
            self.assertEqual(packager.read_manifest(path), MANIFEST)
        self.assertEqual(len(held), 23)
        self.assertLessEqual(max(held), 1)

    def test_members_after_the_manifest_are_not_counted(self):
        # Reviewer (#1053): the listing counts entries only up to the manifest, since it reads
        # nothing after it (#383). The top directory and the manifest are 2 entries, followed by
        # 30 files: listed at a 2-entry cap, unreadable at 1.
        body = json.dumps(MANIFEST).encode()
        members = [(STEM, None), (f"{STEM}/manifest.json", body)]
        path = write_archive(self.exports / f"{STEM}.tar.gz",
                             members + [(f"{STEM}/chunk-{i:02d}", b"") for i in range(30)])
        with patch.object(settings, "max_package_members", 2):
            self.assertEqual(packager.read_manifest(path), MANIFEST)
            self.assert_readable(self.listing()[path.name])
        with patch.object(settings, "max_package_members", 1):
            self.assert_too_many(path, 1)

    def test_a_folder_already_implied_counts_once(self):
        # Reviewer (#1053): as import counts (#599), a directory member naming a folder an
        # earlier path implied adds nothing, and a repeated directory member counts again.
        # STEM/a/file, then STEM/a and STEM: the file and its two implied folders are 3 entries,
        # the two directory members add none, and the manifest makes 4.
        body = json.dumps(MANIFEST).encode()
        head = [(f"{STEM}/a/file", b""), (f"{STEM}/a", None), (STEM, None)]
        path = write_archive(self.exports / f"{STEM}.tar.gz",
                             head + [(f"{STEM}/manifest.json", body)])
        with patch.object(settings, "max_package_members", 4):
            self.assertEqual(packager.read_manifest(path), MANIFEST)
            self.assert_readable(self.listing()[path.name])
        with patch.object(settings, "max_package_members", 3):
            self.assert_too_many(path, 3)
        repeated = write_archive(self.exports / "ragpkg-repeated.tar.gz",
                                 head + [(f"{STEM}/a", None), (f"{STEM}/manifest.json", body)])
        with patch.object(settings, "max_package_members", 4):
            self.assert_too_many(repeated, 4)
        with patch.object(settings, "max_package_members", 5):
            self.assertEqual(packager.read_manifest(repeated), MANIFEST)

    def test_embedded_copy_matches(self):
        document = (ROOT / "IMPLEMENTATION.md").read_text()
        for name in ("api/services/packager.py", "api/routers/transfer.py"):
            with self.subTest(file=name):
                header = "### " + name + "\n\n```"
                start = document.index("\n", document.index(header) + len(header)) + 1
                end = document.index("\n```\n", start)
                self.assertEqual(document[start:end], (ROOT / name).read_text().rstrip("\n"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
