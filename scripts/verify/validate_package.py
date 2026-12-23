"""Validate one export package against RAG_EXPORT_SPECIFICATIONS.md §4.

    python3 validate_package.py <path-to-ragpkg-*.tar.gz>

An encrypted package (`*.tar.gz.age`, #27) is checked the same way after
decryption. That needs the API's age module and its `cryptography`, so it runs
in the API container with the passphrase in RAG_PACKAGE_PASSPHRASE:

    docker compose exec -T -e RAG_PACKAGE_PASSPHRASE=... api \
      python - /app/exports/<package> < scripts/verify/validate_package.py

Exits non-zero if any clause fails. Checks the filename convention, that <id8>
really is the manifest digest, every listed digest, that nothing in the archive
is unlisted, the chunks.jsonl record shape, source content-addressing, and the
generated README and retrieve.py.
"""
import ast, hashlib, json, os, re, sys, tarfile, tempfile
from datetime import datetime
from pathlib import Path

archive = Path(sys.argv[1])
SUFFIX = ".tar.gz.age" if archive.name.endswith(".tar.gz.age") else ".tar.gz"
fails = []
def check(name, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    if not ok: fails.append(name)

def is_time(value):
    """A real time written YYYY-MM-DDTHH:MM:SSZ."""
    try:
        return (re.fullmatch(r"[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z", value) is not None
                and datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ") is not None)
    except (TypeError, ValueError):
        return False

# E5 — filename (§4.1)
NAME_RE = re.compile(r"^ragpkg-([a-z0-9]+(?:-[a-z0-9]+)*)-(\d{8}T\d{6}Z)-([0-9a-f]{8})(?:-([1-9][0-9]*))?\.tar\.gz(?:\.age)?$")
m = NAME_RE.match(archive.name)
check("E5 filename matches the §4.1 pattern", m is not None, archive.name)
if not m:
    sys.exit(1)
slug, ts, id8, _n = m.groups()   # -<n>: a same-second export (#860)

with tempfile.TemporaryDirectory() as td:
    source = archive
    if SUFFIX == ".tar.gz.age":
        # A decrypted copy in the temporary folder is fine for a check; import
        # itself never writes one (#27).
        sys.path.insert(0, os.environ.get("RAG_TEST_API_DIR") or "/app")
        from services import age_stream
        source = Path(td) / "decrypted.tar.gz"
        with archive.open("rb") as fh, source.open("wb") as out:
            decryptor = age_stream.open_decrypt(fh, os.environ["RAG_PACKAGE_PASSPHRASE"])
            while block := decryptor.read(1024 * 1024):
                out.write(block)
        check("#27 the encrypted package decrypts with its passphrase", True)
    with tarfile.open(source, "r:gz") as tar:
        names = tar.getnames()
        tar.extractall(Path(td) / "x")
    root = Path(td) / "x"
    stem = archive.name[:-len(SUFFIX)]
    tops = {n.split("/")[0] for n in names}
    check("archive expands to a single directory", len(tops) == 1, str(tops))
    check(f"that directory is the filename minus {SUFFIX}", tops == {stem}, str(tops))
    # §4.2 — the manifest comes right after the directory entry (#383)
    check("§4.2 manifest.json is the archive's first file",
          names[1:2] == [stem + "/manifest.json"], str(names[:3]))
    pkg = root / stem

    manifest = json.loads((pkg / "manifest.json").read_text())

    # §4.1 — id8 is the manifest digest prefix
    digest = hashlib.sha256((pkg / "manifest.json").read_bytes()).hexdigest()
    check("<id8> is the first 8 hex of the manifest digest",
          digest[:8] == id8, f"manifest={digest[:8]} filename={id8}")

    # §4.1 — slug is derived from the authoritative name
    name = manifest["collection"]["name"]
    expect = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    check("slug derives from manifest collection name", slug == expect,
          f"{name!r} -> {expect!r}, filename has {slug!r}")

    # E6 — every listed digest matches
    bad = []
    for rel, want in manifest["files"].items():
        f = pkg / rel
        if not f.is_file():
            bad.append(f"{rel}: listed but missing"); continue
        got = "sha256:" + hashlib.sha256(f.read_bytes()).hexdigest()
        if got != want: bad.append(f"{rel}: digest mismatch")
    check(f"E6 all {len(manifest['files'])} listed digests verify", not bad, "; ".join(bad[:3]))

    # No file in the package is silently unlisted
    UNDIGESTED = {"manifest.json", "README.md", "retrieve.py"}
    on_disk = {str(p.relative_to(pkg)) for p in pkg.rglob("*") if p.is_file()}
    unlisted = on_disk - set(manifest["files"]) - UNDIGESTED
    check("no file is unlisted and undigested", not unlisted, str(sorted(unlisted)))
    overlap = UNDIGESTED & set(manifest["files"])
    check("generated files are not in the digest map (would be circular)",
          not overlap, str(sorted(overlap)))

    # §4.2 — required layout
    for req in ("manifest.json", "collection.json", "chunks.jsonl",
                "retrieval_config.json", "README.md"):
        check(f"§4.2 contains {req}", (pkg / req).is_file())

    # §4.4 — manifest shape
    for key in ("package_format", "created_at", "produced_by", "collection",
                "embedding", "llm", "chunking", "fidelity", "models_bundled", "files"):
        check(f"§4.4 manifest has {key}", key in manifest)
    # 2 when a chunk has one of the five in CITATION below, else 1 (#1108).
    check("package_format is 1 or 2", manifest.get("package_format") in (1, 2))
    # #671: both LLMs are recorded with llm's shape; llm stays the answer model.
    for key in ("answer_llm", "build_llm"):
        check(f"manifest has {key} as {{'model': name}}",
              isinstance(manifest.get(key), dict) and isinstance(manifest[key].get("model"), str)
              and manifest[key]["model"] != "", str(manifest.get(key)))
    check("manifest llm is the answer model", manifest.get("llm") == manifest.get("answer_llm"),
          f"{manifest.get('llm')} vs {manifest.get('answer_llm')}")
    check("created_at is UTC ISO-8601 with Z",
          bool(re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", manifest["created_at"])),
          manifest["created_at"])
    check("embedding.dimensions is an int", isinstance(manifest["embedding"]["dimensions"], int),
          str(manifest["embedding"]))

    # §4.3 — fidelity
    fid = manifest["fidelity"]
    check("fidelity is one of the two spec values", fid in ("with-sources", "chunks-only"), fid)
    has_sources_dir = (pkg / "sources").is_dir()
    check("sources/ present iff fidelity is with-sources",
          has_sources_dir == (fid == "with-sources"), f"{fid}, dir={has_sources_dir}")

    # §4.5 — chunks.jsonl
    lines = (pkg / "chunks.jsonl").read_text().strip().split("\n")
    lines = [l for l in lines if l]
    check("chunk_count matches chunks.jsonl lines",
          len(lines) == manifest["collection"]["chunk_count"],
          f"{len(lines)} lines vs {manifest['collection']['chunk_count']}")
    EIGHT = {"content","source_file","source_type","chunk_index",
             "chunk_strategy","chunk_size","chunk_overlap","created_at"}
    # Format 2 only: never null, and at least one chunk has one (#1108).
    CITATION = {"source_url","source_date","page","start_seconds","end_seconds"}
    allowed = CITATION if manifest.get("package_format") == 2 else set()
    cited = False
    names = set()
    probs = []
    for i, line in enumerate(lines):
        rec = json.loads(line)
        if set(rec) != {"id","vector","properties","source_sha256"}:
            probs.append(f"line {i+1}: keys {sorted(rec)}")
        elif set(rec["properties"]) - allowed != EIGHT:
            probs.append(f"line {i+1}: properties {sorted(rec['properties'])}")
        elif nulls := sorted(k for k in allowed if rec["properties"].get(k, 0) is None):
            probs.append(f"line {i+1}: null {nulls}")
        elif len(rec["vector"]) != manifest["embedding"]["dimensions"]:
            probs.append(f"line {i+1}: vector len {len(rec['vector'])}")
        elif not all(isinstance(v,(int,float)) for v in rec["vector"]):
            probs.append(f"line {i+1}: vector not all numbers")
        names.add((rec.get("properties") or {}).get("source_file"))
        cited = cited or bool(allowed & set(rec.get("properties") or ()))
    check("§4.5 every chunk has the 4 fields, its properties and a full vector",
          not probs, "; ".join(probs[:3]))
    if allowed:
        check("§4.5 a format 2 package has a chunk with a citation property", cited)

    # §4.2 — the added dates, in either format (#1108)
    if (pkg / "added_dates.json").is_file():
        dates = json.loads((pkg / "added_dates.json").read_text())
        check("§4.2 added_dates.json is an object, not empty", isinstance(dates, dict) and bool(dates))
        dates = dates if isinstance(dates, dict) else {}
        strange = sorted(set(dates) - names)
        check("§4.2 every added date names a chunk's source_file", not strange, str(strange[:3]))
        bad = [name for name, value in dates.items() if not is_time(value)]
        check("§4.2 every added date is a real time in UTC", not bad, str(bad[:3]))

    if fid == "with-sources":
        idx = json.loads((pkg / "sources" / "index.json").read_text())
        stored = {p.name for p in (pkg / "sources").iterdir() if p.name != "index.json"}
        check("every indexed source document is present",
              set(idx["documents"]) == stored,
              f"index={len(idx['documents'])} files={len(stored)}")
        bad = [d for d in stored if hashlib.sha256((pkg/"sources"/d).read_bytes()).hexdigest() != d]
        check("source files are content-addressed correctly", not bad, str(bad[:2]))

    # Generated files
    readme = (pkg / "README.md").read_text()
    check("README has no unsubstituted placeholders",
          not re.search(r"@@[A-Z_0-9]+@@", readme),
          str(set(re.findall(r"@@[A-Z_0-9]+@@", readme))))
    check("E19 README states the collection name", name in readme)
    check("E19 README states the fidelity", fid in readme)
    # The encryption section is shared with /help/transfer, so it describes
    # both forms; the README also names the file as delivered (#27).
    check("E19 README carries the encryption section",
          "## Encryption" in readme and "is not encrypted" in readme and ".tar.gz.age" in readme)
    check("E19 README names the package file as delivered", archive.name in readme)

    if manifest.get("retrieve_script"):
        rp = pkg / "retrieve.py"
        check("retrieve.py present when retrieve_script is true", rp.is_file())
        src = rp.read_text()
        check("retrieve.py has no unsubstituted placeholders",
              not re.search(r"@@[A-Z_0-9]+@@", src),
              str(set(re.findall(r"@@[A-Z_0-9]+@@", src))))
        try:
            ast.parse(src); ok = True; err = ""
        except SyntaxError as e:
            ok = False; err = str(e)
        check("retrieve.py is valid Python", ok, err)
        check("retrieve.py records its provenance (id8 + created_at)",
              id8 in src and manifest["created_at"] in src)
        imports = {n.split(".")[0] for node in ast.walk(ast.parse(src))
                   if isinstance(node, (ast.Import, ast.ImportFrom))
                   for n in ([a.name for a in node.names] if isinstance(node, ast.Import)
                             else [node.module or ""])}
        STDLIB = {"argparse","getpass","json","sys","urllib","os","re"}  # getpass: the login (#25)
        check("retrieve.py imports stdlib only", imports <= STDLIB, str(sorted(imports)))
    else:
        check("retrieve.py absent when retrieve_script is false",
              not (pkg / "retrieve.py").exists())

print(f"\n{'PACKAGE VALID' if not fails else str(len(fails)) + ' CHECK(S) FAILED'}")
sys.exit(1 if fails else 0)
