#!/usr/bin/env bash
# RAG_EXPORT_SPECIFICATIONS.md §13 — export, import and tuning (E5-E20, E23, E26-E40)
cd "$(dirname "$0")" && . ./lib.sh
REPO_ROOT="$(cd ../.. && pwd)"
FIX="${RAG_FIXTURES:-/tmp/rag-verify-fixtures}"
[ -d "$FIX" ] || python3 ./fixtures.py "$FIX" >/dev/null
require_stack
bash ./13_identity.sh
check "imported evaluation identity acceptance suite" $?
bash ./14_reindex.sh
check "exact-record reindex acceptance suite" $?
C="${PREFIX}Transfer"
# The API's /app/exports on the host: the verify project's own folder (#152).
EXPORTS="${RAG_EXPORTS_DIR:-$REPO_ROOT/exports}"

section "Export, import and tuning"

(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - < scripts/tests/test_session_import.py)
check "evaluation import and generated-session regressions" $?
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - < scripts/tests/test_source_index_boundary.py)
check "retained-source index boundary regressions" $?
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - < scripts/tests/test_export_snapshot.py)
check "export holds the writer guard: chunks and sources from one point in time (#509)" $?
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - < scripts/tests/test_retrieval_import.py)
check "retrieval import and generated-script trust-boundary regressions" $?
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - < scripts/tests/test_import_embedding.py)
check "E12 embedding mismatch and post-install Ollama check regressions" $?
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - < scripts/tests/test_import_guard.py)
check "concurrent imports of one package or one target refused (#391)" $?
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - < scripts/tests/test_batch_recovery.py)
check "import and tuning recovery regressions" $?
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_batch_recovery_fixture.py)
check "test_batch_recovery_fixture.py registered regression checks" $?
# Bundled models (#386): install safety, E21 and E22 with a temporary store,
# then the real pulled embedding model copied through a temporary package.
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_model_bundle.py)
check "bundled-model install safety, E21 install and E22 EMBEDDING_MODEL_MISSING" $?
# External-Ollama mode (#959): the api mounts no model store, so the real
# embedding model can't be exported or installed there.
if [ "${RAG_VERIFY_EXTERNAL_OLLAMA:-0}" = 1 ]; then
  skip "real embedding model exported, installed and refused when mismatched" \
    "external-Ollama mode: the api mounts no model store (#673); the before-release container run covers it (#954)"
else
  (cd "$REPO_ROOT" && docker compose exec -T api python - < scripts/verify/model_integrity.py)
  check "real embedding model exported, installed and refused when mismatched" $?
fi
# The package listing reads each manifest without decompressing the package (#383).
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_package_listing.py)
check "the package listing reads only up to each manifest (#383, #451)" $?
# Passphrase encryption (#27): the age module against the CCTV vectors, export,
# import, listing and refusals, with no backend.
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_export_encryption.py)
check "export encryption: age format, encrypted export and import, refusals (#27)" $?
# Downloading a package deletes it; undownloaded exports expire (#677).
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_package_download.py)
check "package download and expiry: delete after a full download, busy, access, sweep (#677)" $?

python3 "$REPO_ROOT/scripts/tests/test_batch_implementation.py"
check "test_batch_implementation.py registered regression checks" $?
python3 "$REPO_ROOT/scripts/tests/test_session_implementation.py"
check "embedded session/import verification sources match" $?

drop_collection "$C"; make_collection "$C"
curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$C" -F "strategy=fixed" \
  -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$FIX/policies.txt" > /tmp/vfy_t.json
job=$(python3 -c "import json;print(json.load(open('/tmp/vfy_t.json'))['job_id'])")
wait_for_job "/ingest/job/$job" 900 >/dev/null
chunks_before=$(api_get "/collections" | python3 -c "
import json,sys; print([c['object_count'] for c in json.load(sys.stdin)['collections'] if c['name']=='$C'][0])")

# Saved ingest settings (the upload's own values) so the package carries
# ingest_config.json and import restores it through settings_store (#189).
api_post "/ingest/config" "{\"collection\":\"$C\",\"chunking_strategy\":\"fixed\",\"chunk_size\":150,\"min_chunk_size\":40}" >/dev/null
# Retrieval settings must exist for the package to carry retrieve.py.
api_post "/retrieval/config" "{\"collection\":\"$C\",\"retrieval_mode\":\"hybrid\",\"top_k\":6,\"alpha\":0.5,\"ef\":null,\"response_format\":\"engineer\"}" >/dev/null

# ── export ───────────────────────────────────────────────────────────────────
api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$C\",\"include_models\":false}" > /tmp/vfy_exp.json
ejob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_exp.json'))['job_id'])")
estatus=$(wait_for_job "/export/job/$ejob" 1800)
check_eq "export completes" "$estatus" "completed"
api_get "/export/job/$ejob" > /tmp/vfy_expjob.json
read -r PKG fidelity script <<<"$(python3 -c "
import json; d=json.load(open('/tmp/vfy_expjob.json'))
print(d['filename'], d['fidelity'], d['retrieve_script'])")"
check_eq "a collection with retained sources exports with-sources" "$fidelity" "with-sources"
check_eq "a tuned collection ships retrieve.py" "$script" "True"
check_eq "a completed export reports no error_code or error_detail" \
  "$(python3 -c "import json; d=json.load(open('/tmp/vfy_expjob.json')); print(d.get('error_code', 'missing'), d.get('error_detail', 'missing'))")" "None None"

python3 ./validate_package.py "$EXPORTS/$PKG" > /tmp/vfy_val.txt 2>&1
check "package satisfies every §4 clause" $? "$(tail -2 /tmp/vfy_val.txt | head -1)"
# A real export, archived manifest first, lists as readable with its metadata (#383).
api_get "/packages" > /tmp/vfy_pkglist.json
python3 - "$PKG" "$C" "$chunks_before" > /tmp/vfy_pkglist.txt 2>&1 <<'ENDPY'
import json, sys
pkg, coll, chunks = sys.argv[1], sys.argv[2], int(sys.argv[3])
entry = next((p for p in json.load(open("/tmp/vfy_pkglist.json"))["packages"] if p["filename"] == pkg), None)
print(entry)
sys.exit(0 if entry and entry["readable"] is True and entry["collection"] == coll
         and entry["chunk_count"] == chunks and entry["fidelity"] == "with-sources" and entry["created_at"] else 1)
ENDPY
check "GET /packages lists the new export as readable with its manifest metadata (#383)" $? "$(tail -1 /tmp/vfy_pkglist.txt)"

# ── encrypted packages (#27) ─────────────────────────────────────────────────
# An encrypted export of the same collection, validated after decryption; a
# wrong passphrase fails DECRYPT_FAILED with nothing touched; the passphrase
# refusals; the right passphrase imports it. The passphrase is test data.
PASS27="vfy-27 correct horse battery"
post_code() {   # path body outfile -> the HTTP status
  _rag_require_lock_owner
  curl -s -m 600 -o "$3" -w '%{http_code}' -X POST "$API$1" -H 'Content-Type: application/json' -d "$2"
}
code=$(post_code "/export" "{\"collection\":\"$C\",\"passphrase\":\"short-pass\"}" /tmp/vfy_enc_short.json)
python3 - "$code" > /tmp/vfy_enc_short.txt 2>&1 <<'ENDPY'
import json, sys
body = open("/tmp/vfy_enc_short.json").read()
print(sys.argv[1], body[:300])
sys.exit(0 if sys.argv[1] == "422" and json.loads(body)["error"]["code"] == "INVALID_PARAMETER"
         and "short-pass" not in body else 1)
ENDPY
check "#27 an 11-character passphrase is refused 422 INVALID_PARAMETER without being echoed" $? "$(tail -1 /tmp/vfy_enc_short.txt)"

api_post "/export" "{\"collection\":\"$C\",\"passphrase\":\"$PASS27\"}" > /tmp/vfy_enc_exp.json
encjob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_enc_exp.json'))['job_id'])")
encstatus=$(wait_for_job "/export/job/$encjob" 1800)
check_eq "#27 an encrypted export completes" "$encstatus" "completed"
api_get "/export/job/$encjob" > /tmp/vfy_enc_expjob.json
ENCPKG=$(python3 -c "import json;print(json.load(open('/tmp/vfy_enc_expjob.json'))['filename'])")
python3 - "$EXPORTS/$ENCPKG" "$PASS27" > /tmp/vfy_enc_file.txt 2>&1 <<'ENDPY'
import json, pathlib, sys
path, phrase = pathlib.Path(sys.argv[1]), sys.argv[2]
job = json.load(open("/tmp/vfy_enc_expjob.json"))
head = path.read_bytes()[:200] if path.is_file() else b""
lines = head.split(b"\n")
print(path.name, job.get("encrypted"), lines[:2])
sys.exit(0 if path.name.endswith(".tar.gz.age") and job.get("encrypted") is True
         and lines[0] == b"age-encryption.org/v1" and lines[1].startswith(b"-> scrypt ")
         and lines[1].endswith(b" 18") and phrase.encode() not in path.read_bytes()
         and phrase not in json.dumps(job) else 1)
ENDPY
check "#27 the job reports encrypted and the file is an age scrypt file (work factor 18) named .tar.gz.age" $? "$(tail -1 /tmp/vfy_enc_file.txt)"
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_PACKAGE_PASSPHRASE="$PASS27" api \
  python - "/app/exports/$ENCPKG" < scripts/verify/validate_package.py) > /tmp/vfy_enc_val.txt 2>&1
check "#27 the decrypted package satisfies every §4 clause" $? "$(tail -2 /tmp/vfy_enc_val.txt | head -1)"
api_get "/packages" > /tmp/vfy_enc_list.json
python3 - "$ENCPKG" > /tmp/vfy_enc_list.txt 2>&1 <<'ENDPY'
import json, sys
entry = next((p for p in json.load(open("/tmp/vfy_enc_list.json"))["packages"] if p["filename"] == sys.argv[1]), None)
print(entry)
sys.exit(0 if entry and entry["encrypted"] is True and entry["readable"] is True
         and all(entry[k] is None for k in ("collection", "chunk_count", "fidelity", "created_at")) else 1)
ENDPY
check "#27 GET /packages lists the encrypted package with encrypted: true and no metadata" $? "$(tail -1 /tmp/vfy_enc_list.txt)"

# Wrong passphrase, on_conflict=replace against the existing collection: nothing touched.
enc_sum() { python3 -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$EXPORTS/$ENCPKG"; }
enc_state() { api_get "/collections" | python3 -c "
import json,sys; c=json.load(sys.stdin)['collections']; print(sorted((x['name'], x['object_count']) for x in c))"; }
enc_workdirs() { (cd "$REPO_ROOT" && docker compose exec -T api sh -c 'ls -d /app/uploads/import-* 2>/dev/null | wc -l') | tr -d ' \r'; }
sum_before=$(enc_sum); state_before=$(enc_state); workdirs_before=$(enc_workdirs)
api_post "/import" "{\"filename\":\"$ENCPKG\",\"on_conflict\":\"replace\",\"passphrase\":\"not the passphrase\"}" > /tmp/vfy_enc_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_enc_imp.json'))['job_id'])")
wait_for_job "/import/job/$ijob" 900 >/dev/null
api_get "/import/job/$ijob" > /tmp/vfy_enc_impjob.json
python3 > /tmp/vfy_enc_wrong.txt 2>&1 <<'ENDPY'
import json, sys
d = json.load(open("/tmp/vfy_enc_impjob.json"))
print(d["status"], d["error_code"], d["error_detail"], d.get("encrypted"))
sys.exit(0 if d["status"] == "failed" and d["error_code"] == "DECRYPT_FAILED"
         and d["error_detail"] == {"reason": "passphrase"} and d.get("encrypted") is True
         and "not the passphrase" not in json.dumps(d) else 1)
ENDPY
check "#27 a wrong passphrase fails the import DECRYPT_FAILED (reason passphrase)" $? "$(tail -1 /tmp/vfy_enc_wrong.txt)"
[ "$(enc_state)" = "$state_before" ] && [ "$(enc_sum)" = "$sum_before" ]
check "#27 ... and touches nothing: collections, their counts and the package file unchanged" $?
check_eq "#27 ... and leaves no import work directory behind" "$(enc_workdirs)" "$workdirs_before"

code=$(post_code "/import" "{\"filename\":\"$ENCPKG\",\"on_conflict\":\"rename\"}" /tmp/vfy_enc_req.json)
check_eq "#27 an encrypted package without a passphrase is refused 400" "$code" "400"
check_eq "#27 ... with PASSPHRASE_REQUIRED" "$(jfield "['error']['code']" < /tmp/vfy_enc_req.json)" "PASSPHRASE_REQUIRED"
code=$(post_code "/import" "{\"filename\":\"$PKG\",\"on_conflict\":\"rename\",\"passphrase\":\"$PASS27\"}" /tmp/vfy_enc_nexp.json)
check_eq "#27 a passphrase for an unencrypted package is refused 400" "$code" "400"
check_eq "#27 ... with PASSPHRASE_NOT_EXPECTED" "$(jfield "['error']['code']" < /tmp/vfy_enc_nexp.json)" "PASSPHRASE_NOT_EXPECTED"
[ "$(enc_state)" = "$state_before" ]
check "#27 ... and neither refusal changed any collection" $?

api_post "/import" "{\"filename\":\"$ENCPKG\",\"on_conflict\":\"rename\",\"passphrase\":\"$PASS27\"}" > /tmp/vfy_enc_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_enc_imp.json'))['job_id'])")
wait_for_job "/import/job/$ijob" 1800 >/dev/null
api_get "/import/job/$ijob" > /tmp/vfy_enc_impjob.json
read -r encstat encname encwritten encflag <<<"$(python3 -c "
import json; d=json.load(open('/tmp/vfy_enc_impjob.json'))
print(d['status'], d['collection'], d['chunks_written'], d.get('encrypted'))")"
check_eq "#27 the right passphrase imports the encrypted package" "$encstat" "completed"
[ "$encname" != "$C" ] && [ "$encwritten" = "$chunks_before" ] && [ "$encflag" = "True" ]
check "#27 ... under a new name with every chunk, and the job reports encrypted" $? "$encname $encwritten/$chunks_before $encflag"
[ -n "$encname" ] && [ "$encname" != "$C" ] && [ "$encname" != "None" ] && drop_collection "$encname"
rm -f "$EXPORTS/$ENCPKG"

# ── E30: vectors are attributed to the collection's stored model (#196) ──────
EMBED_MODEL=$(cd "$REPO_ROOT" && docker compose exec -T api python -c 'from config import settings; print(settings.embed_model)' | tr -d '\r')
python3 - "$EXPORTS/$PKG" "$EMBED_MODEL" > /tmp/vfy_e30_match.txt 2>&1 <<'ENDPY'
import json, sys, tarfile
pkg, model = sys.argv[1], sys.argv[2]
with tarfile.open(pkg) as t:
    def read(name):
        m = next(x for x in t.getmembers() if x.isfile() and x.name.rsplit("/", 1)[-1] == name)
        return json.load(t.extractfile(m))
    coll, man = read("collection.json"), read("manifest.json")
print(f"collection.json={coll.get('embedding_model')!r} manifest={man['embedding']['model']!r} configured={model!r}")
sys.exit(0 if model and coll.get("embedding_model") == model == man["embedding"]["model"] else 1)
ENDPY
check "E30: a matching collection records its stored model in collection.json and the manifest" $? "$(tail -1 /tmp/vfy_e30_match.txt)"

# E30's mismatch exports ask for models, which external-Ollama mode refuses
# before the mismatch check (MODELS_NOT_EXPORTABLE, suite 26), so they skip
# there (#954). The block below is not indented: it holds a heredoc.
if [ "${RAG_VERIFY_EXTERNAL_OLLAMA:-0}" = 1 ]; then
  skip "E30: exports of mismatched collections refuse with the re-embedding remedy and leave nothing behind" \
    "external-Ollama mode: these exports ask for models, which external mode refuses first (MODELS_NOT_EXPORTABLE, checked by suite 26); the before-release container run covers them (#954)"
else
# Collections the API would never create: an equal-width vector from another
# model's name, a named-vector schema, and no vectorizer. Each export must fail
# with the re-embedding remedy and leave nothing in the exports folder.
E30_DRIFT="${PREFIX}E30Drift"; E30_NAMED="${PREFIX}E30Named"; E30_NONE="${PREFIX}E30None"
e30_collections() {   # create | drop
  (cd "$REPO_ROOT" && docker compose exec -T api python - "$1" "$C" "$E30_DRIFT" "$E30_NAMED" "$E30_NONE") <<'ENDPY'
import sys
from weaviate.classes.config import Configure, DataType, Property
from config import settings
from services import weaviate_client as wc
action, source, drift, named, none = sys.argv[1:6]
client = wc.get_client()
for n in (drift, named, none):
    if client.collections.exists(n):
        client.collections.delete(n)
if action == "drop":
    sys.exit(0)
endpoint = f"http://{settings.ollama_host}:{settings.ollama_port}"
props = [Property(name="text", data_type=DataType.TEXT)]
# Same width as the configured model's vectors: provenance can't come from dimensions.
width = len(next(client.collections.get(source).iterator(include_vector=True)).vector["default"])
client.collections.create(drift, properties=props, vectorizer_config=Configure.Vectorizer.text2vec_ollama(
    api_endpoint=endpoint, model=settings.embed_model + "-e30-other", vectorize_collection_name=False))
client.collections.get(drift).data.insert({"text": "e30 drift"}, vector=[0.01] * width)
vectors = getattr(Configure, "Vectors", None)
named_cfg = (vectors.text2vec_ollama(name="default", api_endpoint=endpoint, model=settings.embed_model)
             if vectors else Configure.NamedVectors.text2vec_ollama(name="default", api_endpoint=endpoint, model=settings.embed_model))
client.collections.create(named, properties=props, vector_config=[named_cfg])
client.collections.create(none, properties=props, vectorizer_config=Configure.Vectorizer.none())
print(f"created {drift} (width {width}), {named}, {none}")
ENDPY
}
e30_collections create > /tmp/vfy_e30_setup.txt 2>&1
check "E30: mismatch fixtures created on the verify project" $? "$(tail -1 /tmp/vfy_e30_setup.txt)"
for e30c in "$E30_DRIFT" "$E30_NAMED" "$E30_NONE"; do
  before=$(ls -A "$EXPORTS" | sort)
  api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$e30c\",\"include_models\":true}" > /tmp/vfy_e30_exp.json
  e30job=$(jfield "['job_id']" < /tmp/vfy_e30_exp.json)
  e30status=$(wait_for_job "/export/job/$e30job" 600)
  e30err=$(api_get "/export/job/$e30job" | jfield "['error']")
  [ "$e30status" = "failed" ] && [[ "$e30err" == PackageError:*Re-embed* ]]
  check "E30: export of $e30c refuses with the re-embedding remedy" $? "status '$e30status', error '$e30err'"
  check_eq "E30: refusal exposes EMBEDDING_MISMATCH ($e30c)" "$(api_get "/export/job/$e30job" | jfield "['error_code']")" "EMBEDDING_MISMATCH"
  e30want="None"; [ "$e30c" = "$E30_DRIFT" ] && e30want="${EMBED_MODEL}-e30-other"
  check_eq "E30: refusal error_detail names the collection, stored and configured models ($e30c)" \
    "$(api_get "/export/job/$e30job" | python3 -c "import json,sys; d=json.load(sys.stdin).get('error_detail') or {}; print(d.get('collection'), d.get('stored_model'), d.get('configured_model'))")" \
    "$e30c $e30want $EMBED_MODEL"
  after=$(ls -A "$EXPORTS" | sort)
  [ "$before" = "$after" ]
  check "E30: ... and leaves nothing in the exports folder ($e30c)" $? "$(diff <(echo "$before") <(echo "$after") | tail -3)"
done
e30_collections drop >/dev/null 2>&1
check "E30: mismatch fixtures removed" $?
fi

# ── corruption is detected ───────────────────────────────────────────────────
python3 - "$EXPORTS/$PKG" <<'ENDPY'
import pathlib, shutil, subprocess, sys, tarfile, tempfile
src = pathlib.Path(sys.argv[1])
with tempfile.TemporaryDirectory() as td:
    work = pathlib.Path(td)
    with tarfile.open(src) as t:
        t.extractall(work)
    root = next(p for p in work.iterdir() if p.is_dir())
    chunks = root / "chunks.jsonl"
    chunks.write_bytes(chunks.read_bytes()[: len(chunks.read_bytes()) // 2])
    out = src.parent / (src.name.replace(".tar.gz", "") + "-corrupt.tar.gz")
    # Written under a .part name, then renamed into place: on Docker Desktop
    # the API can read a freshly written bind-mounted file as empty (#184).
    part = out.with_name("." + out.name + ".part")
    try:
        with tarfile.open(part, "w:gz") as t:
            t.add(root, arcname=root.name)
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
ENDPY
CORRUPT=$(python3 - "$EXPORTS/$PKG" <<'ENDPY'
import pathlib, sys
src = pathlib.Path(sys.argv[1])
print(src.name.replace(".tar.gz", "") + "-corrupt.tar.gz")
ENDPY
)
api_post "/import" "{\"filename\":\"$CORRUPT\",\"on_conflict\":\"abort\"}" > /tmp/vfy_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_imp.json'))['job_id'])")
wait_for_job "/import/job/$ijob" 900 >/dev/null
code=$(api_get "/import/job/$ijob" | jfield "['error_code']")
check_eq "a truncated package is refused as PACKAGE_CORRUPT" "$code" "PACKAGE_CORRUPT"
api_get "/import/job/$ijob" | python3 -c "
import json,sys; d=json.load(sys.stdin)
sys.exit(0 if 'chunks.jsonl' in (d.get('error') or '') else 1)"
check "the corruption error names the offending file" $?
rm -f "$EXPORTS/$CORRUPT"

# Digest-valid malformed retrieval settings must fail before every conflict path.
python3 ./retrieval_settings.py "$API" "$C" "$EXPORTS/$PKG"
check "invalid retrieval imports preserve live collections and settings" $?
# Settings saved before PR #108 (#173): a legacy ef exports and imports as null
# with a warning or note; other invalid saved settings fail the export early.
python3 ./legacy_retrieval.py "$API" "$C" "$EXPORTS" "$REPO_ROOT"
check "E28: legacy ef is cleared on export and import; invalid saved settings fail early" $?
# Saved ingest settings the API would refuse to save fail the export before any
# chunk is read, publishing nothing, through the real export job (E52, #919).
python3 ./ingest_settings_export.py "$API" "$C" "$EXPORTS" "$REPO_ROOT"
check "E52: invalid saved ingest settings fail the export early, publishing nothing" $?

# ── evaluation metadata is validated before mutation (E23) ──────────────────
# Add one evaluation sidecar to a copy of the package and re-sign the manifest,
# so the archive is digest-valid and only the session metadata decides.
GS_SID="gs_$(python3 -c 'import uuid;print(uuid.uuid4().hex[:8])')"
make_gs_pkg() {   # make_gs_pkg <session-id> <suffix>; prints the new filename
  python3 - "$EXPORTS/$PKG" "$1" "$2" "$C" <<'ENDPY'
import hashlib, json, pathlib, sys, tarfile, tempfile
src, sid, suffix, coll = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
session = {"session_id": 123 if sid == "__invalid_type__" else sid, "collection": coll, "status": "completed",
           "pairs_total": 1, "pairs_attempted": 1, "pairs_completed": 1, "pairs_failed": 0,
           "pairs": [{"pair_id": "p_0123abcd", "question": "Q?", "answer": "A",
                      "ground_truth": "A", "contexts": ["C"], "source_file": "policies.txt",
                      "chunk_index": 0, "status": "approved"}]}
with tempfile.TemporaryDirectory() as td:
    work = pathlib.Path(td)
    with tarfile.open(src) as t:
        t.extractall(work, filter="data")
    root = next(p for p in work.iterdir() if p.is_dir())
    (root / "goldstandard").mkdir(exist_ok=True)
    side = root / "goldstandard" / "session.json"
    side.write_text(json.dumps(session))
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["files"]["goldstandard/session.json"] = \
        "sha256:" + hashlib.sha256(side.read_bytes()).hexdigest()
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
    out = src.parent / (src.name.replace(".tar.gz", "") + f"-{suffix}.tar.gz")
    # Written under a .part name, then renamed into place: on Docker Desktop
    # the API can read a freshly written bind-mounted file as empty (#184).
    part = out.with_name("." + out.name + ".part")
    try:
        with tarfile.open(part, "w:gz") as t:
            t.add(root, arcname=root.name)
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
    print(out.name)
ENDPY
}
count_of() { api_get "/collections" | python3 -c "
import json,sys; print([c['object_count'] for c in json.load(sys.stdin)['collections'] if c['name']=='$1'][0])"; }

BADGS=$(make_gs_pkg "__invalid_type__" badgs)
api_post "/import" "{\"filename\":\"$BADGS\",\"on_conflict\":\"replace\"}" > /tmp/vfy_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_imp.json'))['job_id'])")
wait_for_job "/import/job/$ijob" 900 >/dev/null
api_get "/import/job/$ijob" > /tmp/vfy_gsjob.json
check_eq "E23: malformed evaluation metadata is refused as PACKAGE_CORRUPT" \
  "$(jfield "['error_code']" < /tmp/vfy_gsjob.json)" "PACKAGE_CORRUPT"
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_gsjob.json'))
sys.exit(0 if 'goldstandard/session.json' in json.dumps(d) else 1)"
check "E23: the refusal names the offending sidecar" $?
check_eq "E23: replace left the existing collection untouched" "$(count_of "$C")" "$chunks_before"
check_eq "E23: no session was restored from the refused package" \
  "$(jfield "['restored_sessions']" < /tmp/vfy_gsjob.json)" "[]"
rm -f "$EXPORTS/$BADGS"

# A refused package must change no live state at all. A replace from this
# package would restore the same chunks, so the count above can't tell; the
# retrieval setting and the earlier, valid sidecar can.
MIX_SID="gs_$(python3 -c 'import uuid;print(uuid.uuid4().hex[:8])')"
api_post "/retrieval/config" "{\"collection\":\"$C\",\"retrieval_mode\":\"hybrid\",\"top_k\":7,\"alpha\":0.5,\"ef\":null,\"response_format\":\"engineer\"}" >/dev/null
MIXGS=$(python3 - "$EXPORTS/$PKG" "$MIX_SID" "$C" <<'ENDPY'
import hashlib, json, pathlib, sys, tarfile, tempfile
src, sid, coll = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def session(i, **over):
    s = {"session_id": i, "collection": coll, "status": "completed",
         "pairs_total": 1, "pairs_attempted": 1, "pairs_completed": 1, "pairs_failed": 0,
         "pairs": [{"pair_id": "p_0123abcd", "question": "Q?", "answer": "A",
                    "ground_truth": "A", "contexts": ["C"], "source_file": "policies.txt",
                    "chunk_index": 0, "status": "approved"}]}
    s.update(over); return s
with tempfile.TemporaryDirectory() as td:
    work = pathlib.Path(td)
    with tarfile.open(src) as t:
        t.extractall(work, filter="data")
    root = next(p for p in work.iterdir() if p.is_dir())
    gold = root / "goldstandard"; gold.mkdir(exist_ok=True)
    manifest = json.loads((root / "manifest.json").read_text())
    # a_valid sorts first: a restore that isn't preflighted writes it before
    # it reaches the bad one.
    for name, body in (("a_valid.json", session(sid)),
                       ("b_bad.json", session("gs_0000beef", pairs_total="many"))):
        (gold / name).write_text(json.dumps(body))
        manifest["files"][f"goldstandard/{name}"] = \
            "sha256:" + hashlib.sha256((gold / name).read_bytes()).hexdigest()
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
    out = src.parent / (src.name.replace(".tar.gz", "") + "-mixgs.tar.gz")
    # Written under a .part name, then renamed into place: on Docker Desktop
    # the API can read a freshly written bind-mounted file as empty (#184).
    part = out.with_name("." + out.name + ".part")
    try:
        with tarfile.open(part, "w:gz") as t:
            t.add(root, arcname=root.name)
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
    print(out.name)
ENDPY
)
api_post "/import" "{\"filename\":\"$MIXGS\",\"on_conflict\":\"replace\"}" > /tmp/vfy_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_imp.json'))['job_id'])")
wait_for_job "/import/job/$ijob" 900 >/dev/null
api_get "/import/job/$ijob" > /tmp/vfy_gsjob.json
check_eq "E23: a schema-invalid sidecar after a valid one is refused as PACKAGE_CORRUPT" \
  "$(jfield "['error_code']" < /tmp/vfy_gsjob.json)" "PACKAGE_CORRUPT"
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_gsjob.json'))
sys.exit(0 if 'goldstandard/b_bad.json' in json.dumps(d) else 1)"
check "E23: the refusal names the invalid sidecar, not the valid one" $?
code=$(api_code "$API/goldstandard/session/$MIX_SID")
check_eq "E23: the valid sidecar in a refused package is not restored" "$code" "404"
topk=$(api_get "/retrieval/config/$C" | jfield "['top_k']")
check_eq "E23: a refused replace leaves the live retrieval settings alone" "$topk" "7"
check_eq "E23: ... and the collection's chunk count" "$(count_of "$C")" "$chunks_before"
api_post "/retrieval/config" "{\"collection\":\"$C\",\"retrieval_mode\":\"hybrid\",\"top_k\":6,\"alpha\":0.5,\"ef\":null,\"response_format\":\"engineer\"}" >/dev/null
rm -f "$EXPORTS/$MIXGS"
(cd "$REPO_ROOT" && docker compose exec -T api rm -f \
  "/app/uploads/goldstandard_sessions/$MIX_SID.json" \
  "/app/uploads/goldstandard_sessions/gs_0000beef.json") >/dev/null 2>&1 || true

GOODGS=$(make_gs_pkg "$GS_SID" goodgs)
api_post "/import" "{\"filename\":\"$GOODGS\",\"on_conflict\":\"rename\"}" > /tmp/vfy_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_imp.json'))['job_id'])")
wait_for_job "/import/job/$ijob" 1800 >/dev/null
api_get "/import/job/$ijob" > /tmp/vfy_gsjob.json
read -r gstat gname <<<"$(python3 -c "
import json; d=json.load(open('/tmp/vfy_gsjob.json')); print(d['status'], d['collection'])")"
check_eq "E23: a package with valid evaluation metadata still imports" "$gstat" "completed"
api_get "/goldstandard/session/$GS_SID" | python3 -c "
import json,sys; d=json.load(sys.stdin)
sys.exit(0 if d['collection']=='$gname' and d['pairs'][0]['status']=='approved' else 1)"
check "E23: the valid session is restored against the imported collection" $? "session $GS_SID -> $gname"
rm -f "$EXPORTS/$GOODGS"
drop_collection "$gname"
# The restored session file outlives its collection by design (spec §8 rule 4).
(cd "$REPO_ROOT" && docker compose exec -T api \
  rm -f "/app/uploads/goldstandard_sessions/$GS_SID.json") >/dev/null 2>&1 || true

# ── retained-source identities never select outside files (E29, #138) ───────
# A crafted, digest-valid package names an outside sentinel file in the API
# container through sources/index.json. Import must refuse it before any live
# mutation, and nothing exported afterwards may carry the sentinel's bytes.
E29_TAG="$(python3 -c 'import uuid;print(uuid.uuid4().hex[:12])')"
E29_SENT="/tmp/e29-sentinel-$E29_TAG"
E29_TEXT="E29-OUTSIDE-SENTINEL-$E29_TAG"
(cd "$REPO_ROOT" && docker compose exec -T api sh -c "printf '%s' '$E29_TEXT' > '$E29_SENT'")
check "E29: the outside sentinel exists in the API container" $?
make_src_pkg() {   # make_src_pkg <abs|trav|mismatch> <suffix>; prints the new filename
  python3 - "$EXPORTS/$PKG" "$1" "$2" "$E29_SENT" <<'ENDPY'
import hashlib, json, pathlib, sys, tarfile, tempfile
src, mode, suffix, sent = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
sha = lambda b: hashlib.sha256(b).hexdigest()
with tempfile.TemporaryDirectory() as td:
    work = pathlib.Path(td)
    with tarfile.open(src) as t:
        t.extractall(work, filter="data")
    root = next(p for p in work.iterdir() if p.is_dir())
    manifest = json.loads((root / "manifest.json").read_text())
    idx_path = root / "sources" / "index.json"
    index = json.loads(idx_path.read_text())
    digest, entry = next(iter(index["documents"].items()))   # the valid in-directory source
    if mode == "abs":
        key = sent
    elif mode == "trav":
        key = "../../.." + sent        # /app/sources/<collection>/../../.. is /
    else:                              # a digest-shaped key whose blob doesn't match it
        key = "0" * 64
        blob = root / "sources" / key
        blob.write_bytes(b"bytes that do not hash to the key")
        manifest["files"]["sources/" + key] = "sha256:" + sha(blob.read_bytes())
    index["documents"][key] = dict(entry, filenames=["leak.txt"])
    idx_path.write_text(json.dumps(index))
    assert "sources/index.json" in manifest["files"]
    manifest["files"]["sources/index.json"] = "sha256:" + sha(idx_path.read_bytes())
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
    out = src.parent / (src.name.replace(".tar.gz", "") + f"-{suffix}.tar.gz")
    # Written under a .part name, then renamed into place: on Docker Desktop
    # the API can read a freshly written bind-mounted file as empty (#184).
    part = out.with_name("." + out.name + ".part")
    try:
        with tarfile.open(part, "w:gz") as t:
            t.add(root, arcname=root.name)
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
    print(out.name)
ENDPY
}
no_sentinel_in_exports() {   # exit 0 when no file or archive member in exports holds the sentinel
  python3 - "$EXPORTS" "$E29_TEXT" <<'ENDPY'
import pathlib, sys, tarfile
root, needle = pathlib.Path(sys.argv[1]), sys.argv[2].encode()
hits = []
for p in root.rglob("*"):
    if not p.is_file():
        continue
    if needle in p.read_bytes():
        hits.append(str(p))
    if p.name.endswith(".tar.gz"):
        try:
            with tarfile.open(p) as t:
                for m in t.getmembers():
                    f = t.extractfile(m) if m.isfile() else None
                    if f is not None and needle in f.read():
                        hits.append(f"{p.name}:{m.name}")
        except tarfile.TarError:
            pass
print("\n".join(hits) or "no sentinel bytes in exports")
sys.exit(1 if hits else 0)
ENDPY
}
src_index_hash() {   # sha256 of the collection's retained index inside the API container
  (cd "$REPO_ROOT" && docker compose exec -T api python - "$1" <<'ENDPY'
import hashlib, sys
from services import sources
p = sources.collection_dir(sys.argv[1]) / "index.json"
print(hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "missing")
ENDPY
  )
}
collection_names() { api_get "/collections" | python3 -c "
import json,sys; print(' '.join(sorted(c['name'] for c in json.load(sys.stdin)['collections'])))"; }
run_import() {   # run_import <file> <on_conflict>; leaves the job in /tmp/vfy_e29job.json
  api_post "/import" "{\"filename\":\"$1\",\"on_conflict\":\"$2\"}" > /tmp/vfy_imp.json
  local j; j=$(python3 -c "import json;print(json.load(open('/tmp/vfy_imp.json'))['job_id'])")
  wait_for_job "/import/job/$j" 1800 >/dev/null
  api_get "/import/job/$j" > /tmp/vfy_e29job.json
}

# Import → export, rename: the PR's controlled regression in one chain on the
# live stack. If the import is (wrongly) accepted, export what it created and
# look for the sentinel there.
names_before=$(collection_names)
ABSPKG=$(make_src_pkg abs srcabs)
run_import "$ABSPKG" rename
check_eq "E29: an absolute source-index key is refused as PACKAGE_CORRUPT" \
  "$(jfield "['error_code']" < /tmp/vfy_e29job.json)" "PACKAGE_CORRUPT"
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_e29job.json'))
sys.exit(0 if 'sources/index.json' in json.dumps(d) else 1)"
check "E29: the refusal names sources/index.json" $?
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_e29job.json'))
sys.exit(1 if '$E29_SENT' in json.dumps(d) or '$E29_TEXT' in json.dumps(d) else 0)"
check "E29: the refusal doesn't echo the outside path or its contents" $?
read -r e29stat e29name <<<"$(python3 -c "
import json; d=json.load(open('/tmp/vfy_e29job.json')); print(d['status'], d.get('collection') or '-')")"
if [ "$e29stat" = "completed" ] && [ "$e29name" != "-" ]; then
  api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$e29name\",\"include_models\":false}" > /tmp/vfy_e29exp.json
  wait_for_job "/export/job/$(jfield "['job_id']" < /tmp/vfy_e29exp.json)" 1800 >/dev/null
fi
check_eq "E29: a refused rename import creates no collection" "$(collection_names)" "$names_before"
leak=$(no_sentinel_in_exports); check "E29: import → export never archives the outside sentinel" $? "$leak"
[ "$e29stat" = "completed" ] && [ "$e29name" != "-" ] && drop_collection "$e29name"

# Replace: refused before any live mutation, for every unsafe identity.
api_post "/retrieval/config" "{\"collection\":\"$C\",\"retrieval_mode\":\"hybrid\",\"top_k\":7,\"alpha\":0.5,\"ef\":null,\"response_format\":\"engineer\"}" >/dev/null
idx_before=$(src_index_hash "$C")
for mode in abs trav mismatch; do
  [ "$mode" = abs ] && P="$ABSPKG" || P=$(make_src_pkg "$mode" "src$mode")
  run_import "$P" replace
  check_eq "E29: replace with a $mode source identity is refused as PACKAGE_CORRUPT" \
    "$(jfield "['error_code']" < /tmp/vfy_e29job.json)" "PACKAGE_CORRUPT"
  check_eq "E29: ... leaves the chunk count alone ($mode)" "$(count_of "$C")" "$chunks_before"
  check_eq "E29: ... and the live retrieval settings ($mode)" \
    "$(api_get "/retrieval/config/$C" | jfield "['top_k']")" "7"
  check_eq "E29: ... and the retained source index ($mode)" "$(src_index_hash "$C")" "$idx_before"
  rm -f "$EXPORTS/$P"
done
api_post "/retrieval/config" "{\"collection\":\"$C\",\"retrieval_mode\":\"hybrid\",\"top_k\":6,\"alpha\":0.5,\"ef\":null,\"response_format\":\"engineer\"}" >/dev/null

# ── manifest files keys never hash outside the package (E33, #371) ──────────
# An otherwise valid package lists the outside sentinel in manifest.json's
# files map, by absolute path and by ../ path, with its real digest and with a
# wrong one. Import must refuse it naming manifest.json, never report the
# sentinel's digest, and create no collection.
E371_HEX=$(python3 -c "import hashlib,sys;print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" "$E29_TEXT")
make_files_pkg() {   # make_files_pkg <abs|trav> <real|wrong> <suffix>; prints the new filename
  python3 - "$EXPORTS/$PKG" "$1" "$2" "$3" "$E29_SENT" "$E371_HEX" <<'ENDPY'
import json, pathlib, sys, tarfile, tempfile
src, mode, dig, suffix, sent, hexd = pathlib.Path(sys.argv[1]), *sys.argv[2:]
with tempfile.TemporaryDirectory() as td:
    work = pathlib.Path(td)
    with tarfile.open(src) as t:
        t.extractall(work, filter="data")
    root = next(p for p in work.iterdir() if p.is_dir())
    manifest = json.loads((root / "manifest.json").read_text())
    key = sent if mode == "abs" else "../" * 12 + sent.lstrip("/")
    manifest["files"][key] = "sha256:" + (hexd if dig == "real" else "0" * 64)
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
    out = src.parent / (src.name.replace(".tar.gz", "") + f"-{suffix}.tar.gz")
    part = out.with_name("." + out.name + ".part")
    try:
        with tarfile.open(part, "w:gz") as t:
            t.add(root, arcname=root.name)
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
    print(out.name)
ENDPY
}
for mode in abs trav; do
  for dig in wrong real; do
    names_before=$(collection_names)
    P=$(make_files_pkg "$mode" "$dig" "files$mode$dig")
    run_import "$P" rename
    check_eq "E33: a $mode manifest files key ($dig digest) is refused as PACKAGE_CORRUPT" \
      "$(jfield "['error_code']" < /tmp/vfy_e29job.json)" "PACKAGE_CORRUPT"
    check_eq "E33: ... naming manifest.json ($mode, $dig)" \
      "$(jfield "['error_detail']" < /tmp/vfy_e29job.json)" "{'file': 'manifest.json'}"
    python3 -c "
import json,sys; d=json.dumps(json.load(open('/tmp/vfy_e29job.json')))
sys.exit(1 if '$E371_HEX' in d or '$E29_SENT' in d else 0)"
    check "E33: ... with no outside digest or path in the job ($mode, $dig)" $?
    read -r fstat fname <<<"$(python3 -c "
import json; d=json.load(open('/tmp/vfy_e29job.json')); print(d['status'], d.get('collection') or '-')")"
    names_after=$(collection_names)
    [ "$fstat" = "completed" ] && [ "$fname" != "-" ] && drop_collection "$fname"
    check_eq "E33: ... and creates no collection ($mode, $dig)" "$names_after" "$names_before"
    rm -f "$EXPORTS/$P"
  done
done

# The valid in-directory source still round-trips after the refusals.
api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$C\",\"include_models\":false}" > /tmp/vfy_e29exp.json
e29job=$(jfield "['job_id']" < /tmp/vfy_e29exp.json)
check_eq "E29: the collection still exports after refused imports" \
  "$(wait_for_job "/export/job/$e29job" 1800)" "completed"
E29PKG=$(api_get "/export/job/$e29job" | jfield "['filename']")
python3 - "$EXPORTS/$E29PKG" <<'ENDPY'
import hashlib, json, re, sys, tarfile
with tarfile.open(sys.argv[1]) as t:
    names = {m.name.split("/", 1)[1]: m for m in t.getmembers() if "/" in m.name}
    index = json.load(t.extractfile(names["sources/index.json"]))
    docs = index["documents"]
    ok = bool(docs) and all(re.fullmatch(r"[0-9a-f]{64}", k) for k in docs)
    for k in docs:
        ok = ok and hashlib.sha256(t.extractfile(names[f"sources/{k}"]).read()).hexdigest() == k
sys.exit(0 if ok else 1)
ENDPY
check "E29: its package carries the valid source under its digest, and nothing else" $?
rm -f "$EXPORTS/$E29PKG"

# tune_wait <job-id> <timeout>: a missing job id fails at once rather than
# polling /tune/job/ for the whole timeout (#580).
tune_wait() { if [ -n "$1" ]; then wait_for_job "/tune/job/$1" "$2"; else printf 'no job id'; fi; }

# Read boundaries: an unsafe index already on disk (as a pre-fix import would
# have left it) must not let export or re-chunking read the sentinel.
plant() {   # plant <abs|link|restore>
  (cd "$REPO_ROOT" && docker compose exec -T api python - "$C" "$E29_SENT" "$1" <<'ENDPY'
import hashlib, json, os, sys
from services import sources
d = sources.collection_dir(sys.argv[1]); sent, mode = sys.argv[2], sys.argv[3]
idx, bak = d / "index.json", d / "index.json.e29bak"
if mode == "restore":
    keep = json.loads(bak.read_text())["documents"]
    for p in d.iterdir():
        if p.is_symlink():
            p.unlink()
    os.replace(bak, idx)
    sys.exit(0)
if not bak.exists():
    bak.write_bytes(idx.read_bytes())
index = json.loads(bak.read_text())
entry = next(iter(index["documents"].values()))
if mode == "abs":
    key = sent
else:
    key = hashlib.sha256(open(sent, "rb").read()).hexdigest()
    os.symlink(sent, d / key)
index["documents"][key] = dict(entry, filenames=["leak.txt"])
idx.write_text(json.dumps(index))
ENDPY
  )
}
for mode in abs link; do
  plant "$mode"
  check "E29: planted a $mode source entry on disk" $?
  api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$C\",\"include_models\":false}" > /tmp/vfy_e29exp.json
  check_eq "E29: export refuses an on-disk $mode source entry" \
    "$(wait_for_job "/export/job/$(jfield "['job_id']" < /tmp/vfy_e29exp.json)" 1800)" "failed"
  leak=$(no_sentinel_in_exports); check "E29: ... and archives no outside bytes ($mode)" $? "$leak"
  RECHUNK="{\"collection\":\"$C\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80,\"min_chunk_size\":30}"
  if [ "$mode" = abs ]; then
    # An index that fails validation refuses the source-dependent starts with
    # the typed 409, before any job is created (#389).
    for route in rechunk reembed; do
      check_eq "E29: $route with chunking on an on-disk abs entry is HTTP 409" \
        "$(api_post_code "/tune/$route" "$RECHUNK")" "409"
      api_post "/tune/$route" "$RECHUNK" > /tmp/vfy_tj.json
      check_eq "E29: ... with error code SOURCE_INDEX_INVALID and no job ($route)" \
        "$(jfield "['error']['code']" < /tmp/vfy_tj.json) $(jfield ".get('job_id')" < /tmp/vfy_tj.json)" \
        "SOURCE_INDEX_INVALID None"
    done
  else
    api_post "/tune/rechunk" "$RECHUNK" > /tmp/vfy_tj.json
    check_eq "E29: re-chunking refuses an on-disk $mode source entry" \
      "$(wait_for_job "/tune/job/$(jfield "['job_id']" < /tmp/vfy_tj.json)" 1800)" "failed"
  fi
  check_eq "E29: ... and leaves the chunk count alone ($mode)" "$(count_of "$C")" "$chunks_before"
  # An index that fails validation, or a retained original that is a link
  # (the re-chunk check reads every blob path, #258), is a typed 409, not a
  # 500, and doesn't block tuning that never reads sources.
  check_eq "E29: GET /tune reports an on-disk $mode entry as HTTP 409" "$(api_code "$API/tune/$C")" "409"
  check_eq "E29: ... with error code SOURCE_INDEX_INVALID ($mode)" \
    "$(api_get "/tune/$C" | jfield "['error']['code']")" "SOURCE_INDEX_INVALID"
  if [ "$mode" = abs ]; then
    # Re-indexing copies stored records.
    api_post "/tune/reindex" "{\"collection\":\"$C\"}" > /tmp/vfy_tj.json
    e29rijob=$(jfield "['job_id']" < /tmp/vfy_tj.json)
    check_eq "E29: re-indexing from stored records still completes with an on-disk abs entry" \
      "$(tune_wait "$e29rijob" 1800)" "completed"
    check_eq "E29: ... and keeps the chunk count (abs)" "$(count_of "$C")" "$chunks_before"
    leak=$(no_sentinel_in_exports); check "E29: ... and nothing in exports holds outside bytes after it (abs)" $? "$leak"
  fi
  # Re-embedding from stored chunk text never reads the sources either, so
  # without chunking fields it still starts a job (#389), in both modes (#580).
  api_post "/tune/reembed" "{\"collection\":\"$C\"}" > /tmp/vfy_tj.json
  e29rejob=$(jfield "['job_id']" < /tmp/vfy_tj.json)
  check_eq "E29: re-embedding without chunking fields still starts a job with an on-disk $mode entry" \
    "$(jfield "['status']" < /tmp/vfy_tj.json) $([ -n "$e29rejob" ] && echo job)" "queued job"
  check_eq "E29: ... and completes (re-embed, $mode)" "$(tune_wait "$e29rejob" 1800)" "completed"
  check_eq "E29: ... and keeps the chunk count (re-embed, $mode)" "$(count_of "$C")" "$chunks_before"
  plant restore
  check "E29: restored the collection's own source index ($mode)" $?
done
check_eq "E29: the restored index is the original" "$(src_index_hash "$C")" "$idx_before"
(cd "$REPO_ROOT" && docker compose exec -T api rm -f "$E29_SENT") >/dev/null 2>&1 || true

# ── unindexed package blobs are never retained (E29, #179) ───────────────────
# A digest-valid package carries an extra sources/ file named after the SHA-256
# of a document not yet ingested, holding other bytes. Import must not retain
# it, so a later ingest of that document keeps the document's own bytes.
E29_FUTURE="$FIX/e29-future-$E29_TAG.txt"
printf 'E29 future document %s: the bytes a later ingest must retain.\n' "$E29_TAG" > "$E29_FUTURE"
E29_FDIG=$(python3 -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$E29_FUTURE")
UNIDX=$(python3 - "$EXPORTS/$PKG" "$E29_FDIG" <<'ENDPY'
import hashlib, json, pathlib, sys, tarfile, tempfile
src, fdig = pathlib.Path(sys.argv[1]), sys.argv[2]
with tempfile.TemporaryDirectory() as td:
    work = pathlib.Path(td)
    with tarfile.open(src) as t:
        t.extractall(work, filter="data")
    root = next(p for p in work.iterdir() if p.is_dir())
    manifest = json.loads((root / "manifest.json").read_text())
    index = json.loads((root / "sources" / "index.json").read_text())
    assert index["documents"] and fdig not in index["documents"]
    planted = root / "sources" / fdig
    planted.write_bytes(b"E29 planted unindexed bytes")
    manifest["files"]["sources/" + fdig] = "sha256:" + hashlib.sha256(planted.read_bytes()).hexdigest()
    (root / "manifest.json").write_text(json.dumps(manifest, indent=2))
    out = src.parent / (src.name.replace(".tar.gz", "") + "-unindexed.tar.gz")
    part = out.with_name("." + out.name + ".part")
    try:
        with tarfile.open(part, "w:gz") as t:
            t.add(root, arcname=root.name)
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
    print(out.name)
ENDPY
)
run_import "$UNIDX" rename
read -r ustat uname <<<"$(python3 -c "
import json; d=json.load(open('/tmp/vfy_e29job.json')); print(d['status'], d.get('collection') or '-')")"
check_eq "E29: a digest-valid package with an unindexed source blob imports (rename)" "$ustat" "completed"
(cd "$REPO_ROOT" && docker compose exec -T api python - "$uname" "$E29_FDIG" <<'ENDPY'
import json, sys
from services import sources
d, fdig = sources.collection_dir(sys.argv[1]), sys.argv[2]
names = {p.name for p in d.iterdir()} if d.is_dir() else set()
docs = set(json.loads((d / "index.json").read_text())["documents"]) if (d / "index.json").is_file() else set()
print("    retained:", sorted(names))
sys.exit(0 if docs and names == docs | {"index.json"} and fdig not in names else 1)
ENDPY
)
check "E29: import retains only the indexed blobs and index.json, not the unindexed one" $?
curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$uname" -F "strategy=fixed" \
  -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$E29_FUTURE" > /tmp/vfy_e29ing.json
check_eq "E29: ingesting the document the planted name targets completes" \
  "$(wait_for_job "/ingest/job/$(jfield "['job_id']" < /tmp/vfy_e29ing.json)" 900)" "completed"
(cd "$REPO_ROOT" && docker compose exec -T api python - "$uname" "$E29_FDIG" <<'ENDPY'
import hashlib, sys
from services import sources
name, fdig = sys.argv[1], sys.argv[2]
p = sources.blob_path(name, fdig)
got = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "missing"
print("    retained blob hashes to", got)
sys.exit(0 if got == fdig and fdig in sources.load_index(name)["documents"] else 1)
ENDPY
)
check "E29: ... and its retained blob holds the document's own bytes" $?
[ "$uname" != "-" ] && [ "$uname" != "$C" ] && drop_collection "$uname"
rm -f "$EXPORTS/$UNIDX" "$E29_FUTURE"

# ── conflict handling ────────────────────────────────────────────────────────
api_post "/import" "{\"filename\":\"$PKG\",\"on_conflict\":\"abort\"}" > /tmp/vfy_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_imp.json'))['job_id'])")
wait_for_job "/import/job/$ijob" 900 >/dev/null
code=$(api_get "/import/job/$ijob" | jfield "['error_code']")
check_eq "abort refuses an existing collection" "$code" "COLLECTION_EXISTS"

api_post "/import" "{\"filename\":\"$PKG\",\"on_conflict\":\"rename\"}" > /tmp/vfy_imp.json
ijob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_imp.json'))['job_id'])")
istatus=$(wait_for_job "/import/job/$ijob" 1800)
api_get "/import/job/$ijob" > /tmp/vfy_impjob.json
read -r istat iname irenamed iwritten <<<"$(python3 -c "
import json; d=json.load(open('/tmp/vfy_impjob.json'))
print(d['status'], d['collection'], d['renamed'], d['chunks_written'])")"
check_eq "rename imports alongside the original" "$istat" "completed"
[ "$irenamed" = "True" ] && [ "$iname" != "$C" ]
check "the renamed collection has a new name" $? "imported as $iname"
check_eq "every chunk is imported" "$iwritten" "$chunks_before"
api_get "/retrieval/config/$iname" | python3 -c '
import json,sys
config=json.load(sys.stdin)
expected={"retrieval_mode":"hybrid","top_k":6,"alpha":0.5,"ef":None,"response_format":"engineer"}
sys.exit(0 if all(config[k] == v for k,v in expected.items()) and not config["is_default"] else 1)'
check "renamed import preserves every saved retrieval setting" $?
api_get "/ingest/config/$iname" | python3 -c '
import json,sys
config=json.load(sys.stdin)
expected={"collection":sys.argv[1],"chunking_strategy":"fixed","chunk_size":150,"min_chunk_size":40}
sys.exit(0 if all(config[k] == v for k,v in expected.items()) and not config["is_default"] else 1)' "$iname"
check "renamed import restores the package's saved ingest settings (#189)" $?

# A successful destructive replace must be exercised as well as abort/rename.
api_post "/import" "{\"filename\":\"$PKG\",\"on_conflict\":\"replace\"}" > /tmp/vfy_replace.json
rjob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_replace.json'))['job_id'])")
rstatus=$(wait_for_job "/import/job/$rjob" 1800)
check_eq "replace completes after verified final writes" "$rstatus" "completed"
check_eq "replace reports confirmed target objects" "$(api_get "/import/job/$rjob" | jfield "['chunks_written']")" "$chunks_before"
api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$C\"}" > /tmp/vfy_replace_exp.json
rejob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_replace_exp.json'))['job_id'])")
wait_for_job "/export/job/$rejob" 1800 >/dev/null
RPKG=$(api_get "/export/job/$rejob" | jfield "['filename']")
[ "$RPKG" != "$PKG" ]
check "replace fidelity compares an independent re-export" $?

# ── import is lossless ───────────────────────────────────────────────────────
api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$iname\"}" > /tmp/vfy_exp2.json
ejob2=$(python3 -c "import json;print(json.load(open('/tmp/vfy_exp2.json'))['job_id'])")
wait_for_job "/export/job/$ejob2" 1800 >/dev/null
PKG2=$(api_get "/export/job/$ejob2" | jfield "['filename']")
python3 - "$EXPORTS/$PKG" "$EXPORTS/$PKG2" "$EXPORTS/$RPKG" <<'ENDPY'
import json, sys, tarfile, tempfile, pathlib
def chunks(path):
    with tempfile.TemporaryDirectory() as td:
        with tarfile.open(path) as t:
            t.extractall(td)
        root = next(p for p in pathlib.Path(td).iterdir() if p.is_dir())
        return {r["id"]: r for r in
                (json.loads(l) for l in (root / "chunks.jsonl").read_text().splitlines() if l.strip())}
a = chunks(sys.argv[1])
comparisons = [chunks(path) for path in sys.argv[2:]]
same = all(set(a) == set(b) and all(a[k]["vector"] == b[k]["vector"]
                                and a[k]["properties"] == b[k]["properties"] for k in a)
           for b in comparisons)
sys.exit(0 if same else 1)
ENDPY
check "rename and replace preserve exported uuids, vectors and properties" $?
rm -f "$EXPORTS/$PKG2" "$EXPORTS/$RPKG"
drop_collection "$iname"

# ── models on import: damaged and namespaced (E26, E27) ──────────────────────
# Runs the importer inside the API process with its settings patched. E26 copies
# the embedding model into a temporary store and damages the copy; the live
# model store is only read. E27 uses the live store and a namespaced answer LLM name.
# External-Ollama mode (#959): the api mounts no model store to copy or read.
# The block below is not indented: it holds a heredoc.
if [ "${RAG_VERIFY_EXTERNAL_OLLAMA:-0}" = 1 ]; then
  skip "E26, E27: models on import, damaged and namespaced" \
    "external-Ollama mode: the api mounts no model store (#673); the before-release container run covers them (#954)"
else
(cd "$REPO_ROOT" && docker compose exec -T api python - "$PKG") > /tmp/vfy_models.json 2>/tmp/vfy_models.err <<'ENDPY'
import json, shutil, sys, tempfile, uuid
from pathlib import Path
from unittest.mock import patch
from config import settings
from services import importer, model_bundle as models
pkg, out = sys.argv[1], {}

def run(conflict):
    jid = "vfy" + uuid.uuid4().hex[:6]
    importer._jobs[jid] = {"job_id": jid, "status": "queued", "filename": pkg,
                           "on_conflict": conflict, "collection": None,
                           "original_collection": None, "chunks_written": 0,
                           "fidelity": None, "renamed": False, "notes": [],
                           "error": None, "error_code": None, "error_detail": None}
    importer._active.add(pkg)
    importer._run(jid, pkg, conflict)
    return importer._jobs.pop(jid)

model = settings.embed_model
name = models.split_ref(model)[0]
out["live_intact"] = models.is_installed(model)
live_manifest = models.manifest_path(model)
digests = models._digests(json.loads(live_manifest.read_text()))
live_blobs = {d: models.blob_path(d) for d in digests}
live_stamps = {p: p.stat().st_mtime_ns for p in [live_manifest, *live_blobs.values()]}

# E26: installed but damaged -> MODEL_INTEGRITY_FAILED, the copy left as it was
with tempfile.TemporaryDirectory(prefix="vfy-model-", dir=settings.upload_dir) as td:
    with patch.object(settings, "ollama_models_dir", str(Path(td) / "store")):
        mp = models.manifest_path(model)
        mp.parent.mkdir(parents=True)
        shutil.copyfile(live_manifest, mp)
        for d, src in live_blobs.items():
            models.blob_path(d).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, models.blob_path(d))
        out["copy_present"] = models.is_installed(model)
        smallest = min(digests, key=lambda d: live_blobs[d].stat().st_size)
        damaged = models.blob_path(smallest)
        damaged.write_bytes(b"ordinary damaged review bytes")
        manifest_before = mp.read_bytes()
        job = run("rename")
        out["e26_status"] = job["status"]
        out["e26_code"] = job["error_code"]
        out["e26_message"] = job["error"] or ""
        out["e26_untouched"] = (damaged.read_bytes() == b"ordinary damaged review bytes"
                                and mp.read_bytes() == manifest_before)

# E27: a namespaced answer LLM that Ollama doesn't report -> import completes with a note
ns = "vfy-namespace/absent-llm"
reports = getattr(importer, "_ollama_reports", None)
if reports:                                              # real /api/tags; tag defaults to latest
    out["tags_have_embed"], out["ns_reported"] = reports(name), reports(ns)
with patch.object(settings, "llm_model", ns):
    job = run("rename")
out["e27_status"] = job["status"]
out["e27_error"] = f"{job['error_code']}: {job['error']}"
out["e27_collection"] = job["collection"]
out["e27_note"] = any(ns in n for n in job["notes"])
out["live_untouched"] = all(p.stat().st_mtime_ns == s for p, s in live_stamps.items())
print(json.dumps(out))
ENDPY
m() { python3 -c "import json,sys;print(json.load(open('/tmp/vfy_models.json'))[sys.argv[1]])" "$1" 2>/dev/null; }
check_eq "the live embedding model's files match their checksums" "$(m live_intact)" "True"
check_eq "the temporary copy of the embedding model starts intact" "$(m copy_present)" "True"
check_eq "E26 a damaged installed embedding model fails the import" "$(m e26_status)" "failed"
check_eq "E26 ... as MODEL_INTEGRITY_FAILED, not EMBEDDING_MODEL_MISSING" "$(m e26_code)" "MODEL_INTEGRITY_FAILED"
m e26_message | grep -qi "re-pull"
check "E26 the message says to restore or re-pull the model" $? "$(m e26_message)"
check_eq "E26 the damaged model's files are left untouched" "$(m e26_untouched)" "True"
check_eq "Ollama's /api/tags reports the embedding model by name (tag defaults to latest)" "$(m tags_have_embed)" "True"
check_eq "a namespaced model Ollama doesn't have is not reported" "$(m ns_reported)" "False"
check_eq "E27 with a namespaced LLM_MODEL, an import without bundled models completes" "$(m e27_status)" "completed"
[ "$(m e27_status)" = completed ] || printf '      %s\n' "$(m e27_error)"
check_eq "E27 the import notes the namespaced model" "$(m e27_note)" "True"
check_eq "the live model store was only read" "$(m live_untouched)" "True"
[ -s /tmp/vfy_models.json ] || sed 's/^/      /' /tmp/vfy_models.err | tail -5
e27c=$(m e27_collection); [ -n "$e27c" ] && [ "$e27c" != "None" ] && [ "$e27c" != "$C" ] && drop_collection "$e27c"
fi

# ── a model installed from a bundle is reported by Ollama (#452) ─────────────
# The only suite step that writes to the verify model copy. It installs the
# embedding model's own manifest and blobs under a throwaway name, asks
# Ollama's real /api/tags for that name, and removes the manifest in a
# `finally`, before any result is read. The blobs are already there, so only
# that one manifest is written. It runs only when both the api and ollama
# containers mount rag-verify-ollama-models, never the live volume; stack.sh's
# copy sync removes anything left behind on the next `up`.
# External-Ollama mode (#954): there is no ollama container or model copy to
# install into. The block below is not indented: it holds a heredoc.
if [ "${RAG_VERIFY_EXTERNAL_OLLAMA:-0}" = 1 ]; then
  skip "a model installed from a bundle is reported by Ollama's /api/tags (#452)" \
    "external-Ollama mode: no ollama container mounts the verify model copy, and rag-docker never writes a model in an external Ollama (#673); the before-release container run covers it (#954)"
else
alias_mounts=$(cd "$REPO_ROOT" && for mount in api:/ollama ollama:/root/.ollama; do
  docker inspect -f "{{range .Mounts}}{{if eq .Destination \"${mount#*:}\"}}{{.Name}}{{end}}{{end}}" \
    "$(docker compose ps -q "${mount%%:*}")" 2>/dev/null
done | tr '\n' ' ')
if [ "$alias_mounts" = "rag-verify-ollama-models rag-verify-ollama-models " ]; then
  (cd "$REPO_ROOT" && docker compose exec -T api python -) > /tmp/vfy_alias.json 2>/tmp/vfy_alias.err <<'ENDPY'
import json, shutil, tempfile
from pathlib import Path
from config import settings
from services import importer, model_bundle as models
alias, name = "vfy-install-alias:latest", "vfy-install-alias"
out = {"error": None}
if Path(settings.ollama_models_dir) != Path("/ollama"):  # the api mount the guard above inspected (#582)
    out["error"] = (f"OLLAMA_MODELS_DIR is {settings.ollama_models_dir!r}, not /ollama, "
                    "the path the mount guard checked; nothing was written")
    print(json.dumps(out))
    raise SystemExit(0)
target = models.manifest_path(alias)
try:
    own = models.manifest_path(settings.embed_model)
    digests = models._digests(json.loads(own.read_bytes()))
    stamps = {p: p.stat().st_mtime_ns for p in [own, *map(models.blob_path, digests)]}
    target.unlink(missing_ok=True)                   # left by an interrupted run
    out["reported_before"] = importer._ollama_reports(name)
    with tempfile.TemporaryDirectory(prefix="vfy-alias-", dir=settings.upload_dir) as td:
        bundle = Path(td) / "models" / name / "latest"
        (bundle / "blobs").mkdir(parents=True)
        shutil.copyfile(own, bundle / "manifest.json")
        for digest in digests:
            shutil.copyfile(models.blob_path(digest), bundle / "blobs" / digest.replace(":", "-"))
        models.install_model(Path(td), alias)
        out["reported_after"] = importer._ollama_reports(name)
    out["bundle_removed"] = not Path(td).exists()
    out["embed_untouched"] = all(p.stat().st_mtime_ns == s for p, s in stamps.items())
except Exception as exc:                             # noqa: BLE001
    out["error"] = f"{type(exc).__name__}: {exc}"
finally:
    target.unlink(missing_ok=True)
    try:
        target.parent.rmdir()                        # the alias folder, when empty
    except OSError:
        pass
    out["removed"] = not target.exists()
print(json.dumps(out))
ENDPY
  al() { python3 -c "import json,sys;print(json.load(open('/tmp/vfy_alias.json')).get(sys.argv[1]))" "$1" 2>/dev/null; }
  [ "$(al error)" = None ] || printf '      %s\n' "$(al error)"
  check_eq "the throwaway model name isn't reported before it is installed" "$(al reported_before)" "False"
  check_eq "a model installed from a bundle into the verify model copy is reported by Ollama's /api/tags" "$(al reported_after)" "True"
  check_eq "the throwaway model's manifest is removed afterwards" "$(al removed)" "True"
  check_eq "the embedding model's own files are left unchanged" "$(al embed_untouched)" "True"
  check_eq "the temporary bundle folder is removed" "$(al bundle_removed)" "True"
  [ -s /tmp/vfy_alias.json ] || sed 's/^/      /' /tmp/vfy_alias.err | tail -5
else
  check "the install-then-report check runs only on the verify model copy" 1 \
    "api and ollama must both mount rag-verify-ollama-models; found: '${alias_mounts}'"
fi
fi

# ── tuning ───────────────────────────────────────────────────────────────────
api_get "/tune/$C" > /tmp/vfy_tune.json
check_eq "tune options report with-sources" "$(jfield "['fidelity']" < /tmp/vfy_tune.json)" "with-sources"
check_eq "re-chunking is offered" "$(jfield "['can_rechunk']" < /tmp/vfy_tune.json)" "True"

api_post "/tune/reindex" "{\"collection\":\"$C\",\"index_type\":\"flat\",\"distance_metric\":\"cosine\"}" > /tmp/vfy_tj.json
tjob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_tj.json'))['job_id'])")
tstatus=$(wait_for_job "/tune/job/$tjob" 1800)
check_eq "re-index completes" "$tstatus" "completed"
api_get "/tune/job/$tjob" | python3 -c "
import json,sys; d=json.load(sys.stdin)
sys.exit(0 if any('unchanged' in n for n in d['notes']) else 1)"
check "re-index leaves gold-standard sessions alone" $?
after_index=$(api_get "/collections" | python3 -c "
import json,sys; print([c['index_type'] for c in json.load(sys.stdin)['collections'] if c['name']=='$C'][0])")
check_eq "the index type actually changed" "$after_index" "flat"

api_post "/tune/rechunk" "{\"collection\":\"$C\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80,\"min_chunk_size\":30}" > /tmp/vfy_tj.json
tjob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_tj.json'))['job_id'])")
tstatus=$(wait_for_job "/tune/job/$tjob" 1800)
check_eq "re-chunk completes" "$tstatus" "completed"
after_chunks=$(api_get "/tune/job/$tjob" | jfield "['chunks_written']")
[ "$after_chunks" -gt "$chunks_before" ]
check "re-chunking with a smaller size yields more chunks" $? "$chunks_before -> $after_chunks"
# A rebuild writes one chunk set per retained (digest, name) pair (#22), so
# the re-chunked collection still meets the coverage rule (#258).
check_eq "re-chunking is still offered after a re-chunk" \
  "$(api_get "/tune/$C" | jfield "['can_rechunk']")" "True"

# ── re-chunking after a replacement (#22, E17, E32) ──────────────────────────
# Re-ingesting replaces a name's chunks and retained original, so a rebuild
# brings back only the new version; a second name for the same content is
# rebuilt under both names (one chunk set per digest and name).
RC="${PREFIX}Rechunk"
RCFIX=$(mktemp -d)
printf '%s\n\n%s\n' \
  "Parking Permits. Facilities issue parking permits each January, and a permit is valid for one named vehicle only." \
  "Visitor Badges. Reception prints a visitor badge on arrival, and badges are returned at the end of the day." \
  > "$RCFIX/policies.txt"
cp "$RCFIX/policies.txt" "$RCFIX/copy.txt"
drop_collection "$RC"; make_collection "$RC"
for f in "$FIX/policies.txt" "$RCFIX/policies.txt" "$RCFIX/copy.txt"; do
  curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$RC" -F "strategy=fixed" \
    -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$f" > /tmp/vfy_rc.json
  rjob=$(jfield "['job_id']" < /tmp/vfy_rc.json)
  wait_for_job "/ingest/job/$rjob" 900 >/dev/null
done
# #311: the retained index can list a name the collection has no chunks for
# (a file that produced none, or a crafted package); rechunk must skip it.
(cd "$REPO_ROOT" && docker compose exec -T api python - "$RC") <<'ENDPY'
import sys
from services import sources
c = sys.argv[1]
docs = sources.load_index(c)["documents"]
digest = next(d for d, e in docs.items() if "copy.txt" in e["filenames"])
sources.store(c, "ghost.txt", sources.blob_path(c, digest).read_bytes(), replace=True)
sys.exit(0 if "ghost.txt" in sources.load_index(c)["documents"][digest]["filenames"] else 1)
ENDPY
check "E17: a name with no stored chunks is added to the retained index" $?
check_eq "E32: re-chunking is offered after a replacement and a second name" \
  "$(api_get "/tune/$RC" | jfield "['can_rechunk']")" "True"
api_post "/tune/rechunk" "{\"collection\":\"$RC\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80,\"min_chunk_size\":30}" > /tmp/vfy_tj.json
tjob=$(jfield "['job_id']" < /tmp/vfy_tj.json)
check_eq "E32: the re-chunk completes" "$(wait_for_job "/tune/job/$tjob" 1800)" "completed"
(cd "$REPO_ROOT" && docker compose exec -T api python - "$RC") > /tmp/vfy_rc_chunks.json <<'ENDPY'
import json, sys
from services import weaviate_client as wc
try:
    coll = wc.get_client().collections.get(sys.argv[1])
    print(json.dumps([[o.properties["source_file"], o.properties["content"]] for o in coll.iterator()]))
finally:
    wc.close_client()
ENDPY
python3 - <<'ENDPY'
import json, sys
chunks = json.load(open('/tmp/vfy_rc_chunks.json'))
texts = " ".join(c for _, c in chunks)
names = {n for n, _ in chunks}
print(sorted(names), "Travel Booking" in texts)
sys.exit(0 if names == {"policies.txt", "copy.txt"} and "Travel Booking" not in texts
         and "Parking Permits" in texts else 1)
ENDPY
check "E32: the rebuild holds only the new version, under both of its names" $?
rc_index=$( (cd "$REPO_ROOT" && docker compose exec -T api python - "$RC") <<'ENDPY'
import sys
from services import sources
print(sorted(n for e in sources.load_index(sys.argv[1])["documents"].values() for n in e["filenames"]))
ENDPY
)
python3 - "$rc_index" <<'ENDPY'
import json, sys
names = {n for n, _ in json.load(open('/tmp/vfy_rc_chunks.json'))}
sys.exit(0 if "ghost.txt" not in names and "'ghost.txt'" in sys.argv[1] else 1)
ENDPY
check "E17: a listed name with no stored chunks is not rebuilt, and the index still lists it" $? \
  "index: $rc_index"
drop_collection "$RC"
rm -rf "$RCFIX"

# ── chunks-only refuses re-chunking ──────────────────────────────────────────
SRCLESS="${PREFIX}Chunksonly"
drop_collection "$SRCLESS"; make_collection "$SRCLESS"
curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$SRCLESS" -F "strategy=fixed" \
  -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$FIX/policies.txt" > /tmp/vfy_s.json
sjob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_s.json'))['job_id'])")
wait_for_job "/ingest/job/$sjob" 900 >/dev/null
(cd "$REPO_ROOT" && docker compose exec -T api sh -c "rm -rf /app/sources/$SRCLESS") >/dev/null 2>&1
check_eq "a source-less collection reports chunks-only" \
  "$(api_get "/tune/$SRCLESS" | jfield "['fidelity']")" "chunks-only"
api_post "/tune/rechunk" "{\"collection\":\"$SRCLESS\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80}" > /tmp/vfy_tj.json
tjob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_tj.json'))['job_id'])")
wait_for_job "/tune/job/$tjob" 900 >/dev/null
check_eq "re-chunking a chunks-only collection is refused" \
  "$(api_get "/tune/job/$tjob" | jfield "['error_code']")" "SOURCES_REQUIRED"
# Use valid fixed settings so this tests source eligibility, not overlap validation.
api_post "/tune/reembed" "{\"collection\":\"$SRCLESS\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80}" > /tmp/vfy_tj.json
tjob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_tj.json'))['job_id'])")
wait_for_job "/tune/job/$tjob" 900 >/dev/null
check_eq "re-embedding a chunks-only collection with new chunking is refused" \
  "$(api_get "/tune/job/$tjob" | jfield "['error_code']")" "SOURCES_REQUIRED"
drop_collection "$SRCLESS"

# ── a partially retained collection refuses re-chunking (#190, #208) ─────────
# Chunks from policies.txt with no retained original, then a normal upload of
# policies.md that is retained. Re-chunking from the retained subset alone
# would drop every policies.txt chunk, so it must be refused before staging.
MIXED="${PREFIX}Mixedsources"
drop_collection "$MIXED"; make_collection "$MIXED"
mixed_ingest() {
  curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$MIXED" -F "strategy=fixed" \
    -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$FIX/$1" > /tmp/vfy_m.json
  wait_for_job "/ingest/job/$(jfield "['job_id']" < /tmp/vfy_m.json)" 900 >/dev/null
}
mixed_count() { api_get "/collections" | python3 -c "
import json,sys; print([c['object_count'] for c in json.load(sys.stdin)['collections'] if c['name']=='$MIXED'][0])"; }
mixed_names() { api_get "/collections" | python3 -c "
import json,sys; print(sorted(c['name'] for c in json.load(sys.stdin)['collections']))"; }
mixed_files() { (cd "$REPO_ROOT" && docker compose exec -T api python - "$MIXED") <<'ENDPY'
import sys
from services import weaviate_client as wc
try:
    coll = wc.get_client().collections.get(sys.argv[1])
    print(sorted({o.properties.get("source_file") for o in coll.iterator()}))
finally:
    wc.close_client()
ENDPY
}
mixed_ingest policies.txt
(cd "$REPO_ROOT" && docker compose exec -T api sh -c "rm -rf /app/sources/$MIXED") >/dev/null 2>&1
mixed_ingest policies.md
mixed_before=$(mixed_count); names_before=$(mixed_names); files_before=$(mixed_files)
check_eq "the mixed collection holds chunks from both files" "$files_before" "['policies.md', 'policies.txt']"
for op in rechunk reembed; do
  api_post "/tune/$op" "{\"collection\":\"$MIXED\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80,\"min_chunk_size\":30}" > /tmp/vfy_tj.json
  tjob=$(jfield "['job_id']" < /tmp/vfy_tj.json)
  tune_wait "$tjob" 900 >/dev/null
  api_get "/tune/job/$tjob" > /tmp/vfy_tjs.json
  check_eq "#190 $op with new chunking on a partially retained collection is refused" \
    "$(jfield "['error_code']" < /tmp/vfy_tjs.json)" "SOURCES_REQUIRED"
  check_eq "#190 ... and names the source file with no retained original" \
    "$(jfield "['error_detail']['uncovered_source_files']" < /tmp/vfy_tjs.json)" "['policies.txt']"
  check_eq "#190 ... and omits none" \
    "$(jfield "['error_detail']['uncovered_source_files_omitted']" < /tmp/vfy_tjs.json)" "0"
  check_eq "#190 ... and leaves every stored chunk in place" "$(mixed_count)" "$mixed_before"
  check_eq "#190 ... and leaves both source files' chunks in place" "$(mixed_files)" "$files_before"
  check_eq "#190 ... and leaves no staging or recovery collection behind" "$(mixed_names)" "$names_before"
done
api_post "/tune/reembed" "{\"collection\":\"$MIXED\"}" > /tmp/vfy_tj.json
tjob=$(jfield "['job_id']" < /tmp/vfy_tj.json)
check_eq "#190 re-embedding the existing chunk text still completes" \
  "$(tune_wait "$tjob" 1800)" "completed"
check_eq "#190 ... and keeps every chunk" "$(mixed_count)" "$mixed_before"
api_post "/tune/reindex" "{\"collection\":\"$MIXED\",\"index_type\":\"flat\",\"distance_metric\":\"cosine\"}" > /tmp/vfy_tj.json
tjob=$(jfield "['job_id']" < /tmp/vfy_tj.json)
check_eq "#190 re-indexing a partially retained collection still completes" \
  "$(tune_wait "$tjob" 1800)" "completed"
check_eq "#190 ... and keeps both source files' chunks" "$(mixed_files)" "$files_before"
drop_collection "$MIXED"

# ── #328 (reviewer): retained originals with no stored chunks ────────────────
# A file that produces no chunks is still retained at ingest. With nothing to
# rebuild, re-chunking isn't offered and is refused up front: no job is made.
NOCH="${PREFIX}Nochunks"
NOCHFIX=$(mktemp -d)
printf '   \n\n   \n' > "$NOCHFIX/blank.txt"
drop_collection "$NOCH"; make_collection "$NOCH"
curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$NOCH" -F "strategy=fixed" \
  -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$NOCHFIX/blank.txt" > /tmp/vfy_nc.json
njob=$(jfield "['job_id']" < /tmp/vfy_nc.json)
[ -n "$njob" ] && wait_for_job "/ingest/job/$njob" 900 >/dev/null
nc_state=$( (cd "$REPO_ROOT" && docker compose exec -T api python - "$NOCH") <<'ENDPY'
import sys
from services import sources
from services import weaviate_client as wc
c = sys.argv[1]
try:
    stored = sum(1 for _ in wc.get_client().collections.get(c).iterator())
finally:
    wc.close_client()
names = sorted(n for e in sources.load_index(c)["documents"].values() for n in e["filenames"])
print(f"{stored} {names}")
ENDPY
)
check_eq "#328: a file that produced no chunks is retained, and the collection holds none" \
  "$nc_state" "0 ['blank.txt']"
api_get "/tune/$NOCH" > /tmp/vfy_nc_tune.json
check_eq "#328: GET /tune doesn't offer re-chunking with nothing to rebuild" \
  "$(jfield "['can_rechunk']" < /tmp/vfy_nc_tune.json)" "False"
check_eq "#328: GET /tune gives the nothing-to-rebuild reason" \
  "$(jfield "['note']" < /tmp/vfy_nc_tune.json | cut -c1-48)" "No retained original file has stored chunks, so "
for op in rechunk reembed; do
  code=$(curl -s -o /tmp/vfy_nc_start.json -m 120 -w '%{http_code}' -X POST "$API/tune/$op" \
    -H 'Content-Type: application/json' \
    -d "{\"collection\":\"$NOCH\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80}")
  check_eq "#328: POST /tune/$op with chunking answers 409" "$code" "409"
  check_eq "#328: POST /tune/$op with chunking is SOURCES_REQUIRED" \
    "$(jfield "['error']['code']" < /tmp/vfy_nc_start.json)" "SOURCES_REQUIRED"
  check_eq "#328: POST /tune/$op with chunking returns no job" \
    "$(jfield ".get('job_id')" < /tmp/vfy_nc_start.json)" "None"
done
drop_collection "$NOCH"
rm -rf "$NOCHFIX"

# ── the help page and the package README share a source ──────────────────────
api_get "/help/transfer" > /tmp/vfy_help.json
python3 - "$EXPORTS/$PKG" <<'ENDPY'
import json, pathlib, sys, tarfile, tempfile
help_md = json.load(open('/tmp/vfy_help.json'))['markdown']
partials = pathlib.Path('../../api/templates/partials')
with tempfile.TemporaryDirectory() as td:
    with tarfile.open(sys.argv[1]) as t:
        t.extractall(td)
    root = next(p for p in pathlib.Path(td).iterdir() if p.is_dir())
    readme = (root / "README.md").read_text()
missing = []
for part in sorted(partials.glob("*.md")):
    probe = max(part.read_text().split("\n"), key=len).strip()
    if "@@" in probe:
        probe = probe.split("@@")[0].strip()
    if not probe:
        continue
    if probe not in help_md:
        missing.append(f"{part.stem}: absent from help page")
    # retrieve_usage only appears in a README when that package ships a script
    elif probe not in readme and part.stem != "retrieve_usage":
        missing.append(f"{part.stem}: absent from package README")
sys.exit(0 if not missing else 1)
ENDPY
check "help page and package README render from the same partials" $?
python3 -c "
import json,re,sys
m=json.load(open('/tmp/vfy_help.json'))['markdown']
sys.exit(0 if not re.search(r'@@[A-Z_0-9]+@@', m) else 1)"
check "the help page has no unsubstituted placeholders" $?

# ── export job status survives an API restart (#23; opt-in: restarts the API) ──
# The export from the top of this suite must read back unchanged, and an export
# killed part-way must read `failed` with INTERRUPTED and its progress, not 404;
# so must an import killed part-way (#309). A synthetic
# 30,000-chunk collection (supplied vectors, no embedding) exports for about
# 40 s, so the restart lands early in it. `--timeout 0`: with the default 10 s
# stop timeout the worker could finish the export during shutdown.
XR="${PREFIX}ExportRestart"
# Never the live rag-docker project, whatever RAG_VERIFY_LIVE says (#152).
if [ "${RAG_ALLOW_RESTART:-0}" = "1" ]; then restart_refusal=$(restart_refusal_reason); fi
if [ "${RAG_ALLOW_RESTART:-0}" != "1" ]; then
  skip "export job status across an API restart" "set RAG_ALLOW_RESTART=1 to include it"
elif [ -n "$restart_refusal" ]; then
  check "export job status across an API restart" 1 "$restart_refusal"
else
  api_get "/export/job/$ejob" > /tmp/vfy_xrestart_done.json
  drop_collection "$XR"
  (cd "$REPO_ROOT" && docker compose exec -T api python - "$XR" 30000 <<'ENDPY'
import random, sys
from datetime import datetime, timezone
from services import batch_write
from services import weaviate_client as wc
name, count = sys.argv[1], int(sys.argv[2])
try:
    wc._create_collection_sync(name, "hnsw", "cosine",
                               {"efConstruction": 128, "maxConnections": 64, "ef": 64})
    collection = wc.get_client().collections.get(name)
    rng, now = random.Random(23), datetime.now(timezone.utc).isoformat()
    for base in range(0, count, 2000):
        records = [{"properties": {"content": f"Synthetic chunk {i}. " + "lorem ipsum dolor " * 30,
                                   "source_file": f"synthetic_{i // 100}.txt", "source_type": "txt",
                                   "chunk_index": i % 100, "chunk_strategy": "fixed",
                                   "chunk_size": 1000, "chunk_overlap": 0, "created_at": now},
                    "vector": [rng.uniform(-1, 1) for _ in range(768)]}
                   for i in range(base, min(count, base + 2000))]
        batch_write.insert(collection, lambda r=records: iter(r), exact=False, cleanup_owned=True)
finally:
    wc.close_client()
ENDPY
  ) >/tmp/vfy_xrestart_prepare.log 2>&1
  check "a 30,000-chunk collection is built for the interrupted export" $? \
    "$(grep -E 'Error' /tmp/vfy_xrestart_prepare.log | tail -1)"
  builds_before=$(cd "$REPO_ROOT" && docker compose exec -T api sh -c 'ls -d /app/uploads/export-* 2>/dev/null' | sort)
  api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$XR\",\"include_models\":false}" > /tmp/vfy_xrestart_start.json
  xjob=$(jfield "['job_id']" < /tmp/vfy_xrestart_start.json)
  state=""
  for _ in $(seq 1 600); do
    api_get "/export/job/$xjob" > /tmp/vfy_xrestart_before.json
    state=$(python3 -c "
import json; d=json.load(open('/tmp/vfy_xrestart_before.json'))
print(d['status'] + ('-writing' if d['chunks_written'] > 0 else ''))" 2>/dev/null)
    case "$state" in running-writing|completed*|failed*) break ;; esac
    sleep 0.5
  done
  if [ "$state" != running-writing ]; then
    check "an export is running with chunks written before the restart" 1 "last status '$state'; nothing restarted"
  else
    sleep 2
    # The staging directory this export is writing, in UPLOAD_DIR since #549;
    # the restart kills it there.
    builds_during=$(cd "$REPO_ROOT" && docker compose exec -T api sh -c 'ls -d /app/uploads/export-* 2>/dev/null' | sort)
    killed=$(comm -13 <(printf '%s\n' "$builds_before") <(printf '%s\n' "$builds_during") | grep '^/app/uploads/export-' || true)
    # Reviewer-added (#945): a killed model install's blob copy in the model
    # store, and a look-alike the sweep must keep, for the restart to sweep.
    mcopy=/ollama/models/blobs/sha256-$(printf '0%.0s' $(seq 1 64)).vfy945aa.partial
    mlook=/ollama/models/blobs/sha256-$(printf '0%.0s' $(seq 1 64)).vfy945a.partial
    (cd "$REPO_ROOT" && docker compose exec -T api sh -c 'test -d /ollama/models/blobs && printf x > "$1" && printf x > "$2"' sh "$mcopy" "$mlook")
    mplanted=$?
    _rag_require_lock_owner
    (cd "$REPO_ROOT" && docker compose restart --timeout 0 api) >/dev/null 2>&1
    for _ in $(seq 1 90); do [ "$(api_code "$API/health")" = "200" ] && break; sleep 2; done
    api_get "/export/job/$ejob" > /tmp/vfy_xrestart_done_after.json
    python3 -c "
import json,sys
sys.exit(0 if json.load(open('/tmp/vfy_xrestart_done.json')) == json.load(open('/tmp/vfy_xrestart_done_after.json')) else 1)"
    check "a completed export job reads back unchanged after a restart" $?
    code=$(curl -s -m 120 -o /tmp/vfy_xrestart_after.json -w '%{http_code}' "$API/export/job/$xjob")
    python3 - "$code" <<'ENDPY'
import json, sys
after = json.load(open('/tmp/vfy_xrestart_after.json'))
ok = (sys.argv[1] == "200" and after.get("status") == "failed"
      and after.get("error_code") == "INTERRUPTED"
      and after.get("error") == "Interrupted: the API restarted while this job was running. "
                                "Start the export again."
      and after.get("chunks_written", 0) > 0)
sys.exit(0 if ok else 1)
ENDPY
    check "an interrupted export reads back 200 'failed' with INTERRUPTED and its progress" $? \
      "$(head -c 300 /tmp/vfy_xrestart_after.json)"
    # The killed build's leftovers (root, mode 0700) are the startup sweep's to
    # remove (#377): its staging directory and any temporary archive must be gone,
    # and the completed package from the top of this suite still there.
    check "the interrupted export had a staging directory for the restart to sweep" \
      "$([ -n "$killed" ] && echo 0 || echo 1)" "no new /app/uploads/export-* while the export ran"
    stem=$(printf '%s' "$XR" | tr '[:upper:]' '[:lower:]')
    left=$(cd "$REPO_ROOT" && docker compose exec -T api sh -c '
      for p in "$@" /app/exports/.ragpkg-'"$stem"'-*.tar.gz.partial; do
        if [ -e "$p" ] || [ -L "$p" ]; then echo "$p"; fi
      done; echo checked' sh $killed)
    check "the restart removes the interrupted export's staging directory and temporary archive" \
      "$([ "$left" = checked ] && echo 0 || echo 1)" "still there: $left"
    check "the restart sweep keeps completed packages" "$([ -f "$EXPORTS/$PKG" ] && echo 0 || echo 1)" \
      "$EXPORTS/$PKG is gone"
    mleft=$(cd "$REPO_ROOT" && docker compose exec -T api sh -c \
      'for p in "$@"; do if [ -e "$p" ] || [ -L "$p" ]; then echo "${p##*/}"; fi; done; rm -f "$@"' sh "$mcopy" "$mlook")
    check "the restart removes an interrupted model install's blob copy and keeps a look-alike (#945)" \
      "$([ "$mplanted" = 0 ] && [ "$mleft" = "${mlook##*/}" ] && echo 0 || echo 1)" \
      "planted: $mplanted; still there: ${mleft:-nothing}"
  fi

  # An import killed part-way reads `failed` with INTERRUPTED (#309): the same
  # collection, exported whole, dropped and imported back. The startup sweep
  # removes the half-built collection the killed import leaves.
  api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$XR\",\"include_models\":false}" > /tmp/vfy_irestart_export.json
  xpkg_job=$(jfield "['job_id']" < /tmp/vfy_irestart_export.json)
  xpkg_status=$(wait_for_job "/export/job/$xpkg_job" 1800)
  xpkg=$(api_get "/export/job/$xpkg_job" | jfield "['filename']")
  if [ "$xpkg_status" != completed ] || [ -z "$xpkg" ] || [ "$xpkg" = None ]; then
    check "an import is running before the restart" 1 "the package export ended '$xpkg_status'; nothing restarted"
  else
    drop_collection "$XR"
    api_post "/import" "{\"filename\":\"$xpkg\",\"on_conflict\":\"abort\"}" > /tmp/vfy_irestart_start.json
    ijob_r=$(jfield "['job_id']" < /tmp/vfy_irestart_start.json)
    # Import reports chunks_written once, after its insert, so the restart
    # comes as soon as the job is running: unpacking, checks and the insert
    # of 30,000 chunks still lie ahead of it.
    state=""
    for _ in $(seq 1 600); do
      state=$(api_get "/import/job/$ijob_r" | jfield "['status']")
      case "$state" in running|completed|failed) break ;; esac
      sleep 0.2
    done
    if [ "$state" != running ]; then
      check "an import is running before the restart" 1 "last status '$state'; nothing restarted"
    else
      _rag_require_lock_owner
      (cd "$REPO_ROOT" && docker compose restart --timeout 0 api) >/dev/null 2>&1
      for _ in $(seq 1 90); do [ "$(api_code "$API/health")" = "200" ] && break; sleep 2; done
      code=$(curl -s -m 120 -o /tmp/vfy_irestart_after.json -w '%{http_code}' "$API/import/job/$ijob_r")
      python3 - "$code" <<'ENDPY'
import json, sys
after = json.load(open('/tmp/vfy_irestart_after.json'))
ok = (sys.argv[1] == "200" and after.get("status") == "failed"
      and after.get("error_code") == "INTERRUPTED"
      and after.get("error") == "Interrupted: the API restarted while this job was running. "
                                "Start the import again.")
sys.exit(0 if ok else 1)
ENDPY
      check "an interrupted import reads back 200 'failed' with INTERRUPTED" $? \
        "$(head -c 300 /tmp/vfy_irestart_after.json)"
    fi
    rm -f "$EXPORTS/$xpkg"
  fi
  drop_collection "$XR"
fi

# ── one spelling for per-collection state (#372) ─────────────────────────────
# Weaviate stores a collection with its first letter capitalised. Everything
# below is sent under the lowercase-first spelling; the registry, the retained
# originals, the package and the metrics must all land under the stored name.
SC="$(printf %s "${PREFIX:0:1}" | tr '[:lower:]' '[:upper:]')${PREFIX:1}Spelling"
SL="$(printf %s "${SC:0:1}" | tr '[:upper:]' '[:lower:]')${SC:1}"
spsid=""
drop_collection "$SC"
api_post "/collections" "{\"name\":\"$SL\"}" > /tmp/vfy_sp_create.json
check_eq "#372: creating '$SL' answers the stored name" \
  "$(jfield "['name']" < /tmp/vfy_sp_create.json)" "$SC"
check "#372: the list gives '$SC' its created_at" "$(api_get "/collections" | python3 -c "
import json,sys
c=[c for c in json.load(sys.stdin)['collections'] if c['name']=='$SC']
print(0 if c and c[0]['created_at'] else 1)")"
curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$SL" -F "strategy=fixed" \
  -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$FIX/policies.txt" > /tmp/vfy_sp_up.json
check_eq "#372: an upload to '$SL' answers the stored name" \
  "$(jfield "['collection']" < /tmp/vfy_sp_up.json)" "$SC"
check_eq "#372: the upload completes" \
  "$(wait_for_job "/ingest/job/$(jfield "['job_id']" < /tmp/vfy_sp_up.json)" 900)" "completed"
# Read back under the stored name: an upload under the typed spelling used to
# file its originals where the stored name never looked.
api_get "/tune/$SC" > /tmp/vfy_sp_tune.json
check_eq "#372: '$SC' finds the originals uploaded as '$SL' (re-chunk offered)" \
  "$(jfield "['can_rechunk']" < /tmp/vfy_sp_tune.json)" "True"
api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$SC\",\"include_models\":false}" > /tmp/vfy_sp_exp.json
spjob=$(jfield "['job_id']" < /tmp/vfy_sp_exp.json)
check_eq "#372: the export of '$SC' completes" "$(wait_for_job "/export/job/$spjob" 1800)" "completed"
api_get "/export/job/$spjob" > /tmp/vfy_sp_expjob.json
check_eq "#372: the export of '$SC' carries the originals uploaded as '$SL'" \
  "$(jfield "['fidelity']" < /tmp/vfy_sp_expjob.json)" "with-sources"
sppkg=$(jfield "['filename']" < /tmp/vfy_sp_expjob.json)
api_post "/tune/rechunk" "{\"collection\":\"$SL\",\"chunking_strategy\":\"fixed\",\"chunk_size\":80,\"min_chunk_size\":30}" > /tmp/vfy_sp_tj.json
check_eq "#372: a re-chunk of '$SL' completes" \
  "$(wait_for_job "/tune/job/$(jfield "['job_id']" < /tmp/vfy_sp_tj.json)" 1800)" "completed"
if [ "$SKIP_SLOW" = "1" ]; then
  skip "#372: a query's metrics under both spellings" "set RAG_SKIP_SLOW=0 to include model calls"
else
  # The body goes through a variable: inside "$(...)" its braces would be
  # brace-expanded into three requests.
  spq="{\"question\":\"who approves overtime?\",\"collection\":\"$SL\",\"top_k\":3}"
  spcode=$(api_post_code "/query" "$spq")
  check_eq "#372: a query on '$SL' answers" "$spcode" "200"
  spl=$(api_get "/metrics/latency?collection=$SL&history_limit=0" | jfield "['total_records']")
  spc=$(api_get "/metrics/latency?collection=$SC&history_limit=0" | jfield "['total_records']")
  check "#372: the metrics filter finds the query under both spellings" \
    "$([ -n "$spl" ] && [ "$spl" -ge 1 ] && [ "$spl" = "$spc" ] && echo 0 || echo 1)" "lowercase=$spl stored=$spc"
  # A gold-standard session generated under the lowercase spelling is filed
  # under the stored name, so an export of the stored name carries it (#472).
  api_post "/goldstandard/generate" "{\"collection\":\"$SL\",\"sample_size\":1}" > /tmp/vfy_sp_gen.json
  spsid=$(jfield "['session_id']" < /tmp/vfy_sp_gen.json)
  check "#472: a generation under '$SL' starts" "$([ -n "$spsid" ] && echo 0 || echo 1)" \
    "$(head -c 300 /tmp/vfy_sp_gen.json)"
  if [ -n "$spsid" ]; then
    # The packager exports a session whatever its status, so any terminal
    # status will do: one bad model reply mustn't fail the #472 checks.
    spstatus=$(wait_for_job "/goldstandard/session/$spsid" 900)
    case "$spstatus" in completed|failed|partial|cancelled) spdone=0 ;; *) spdone=1 ;; esac
    check "#472: the generation under '$SL' ends" "$spdone" "status=$spstatus"
    check_eq "#472: the session is recorded under '$SC'" \
      "$(api_get "/goldstandard/session/$spsid" | jfield "['collection']")" "$SC"
    api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$SC\",\"include_models\":false}" > /tmp/vfy_sp_gexp.json
    spgjob=$(jfield "['job_id']" < /tmp/vfy_sp_gexp.json)
    check_eq "#472: the export of '$SC' after the generation completes" \
      "$(wait_for_job "/export/job/$spgjob" 1800)" "completed"
    spgpkg=$(api_get "/export/job/$spgjob" | jfield "['filename']")
    python3 - "$EXPORTS/$spgpkg" "$spsid" "$SC" <<'ENDPY'
import json, sys, tarfile
pkg, sid, stored = sys.argv[1:]
want = "goldstandard/%s.json" % sid          # under the package's top folder
try:
    with tarfile.open(pkg) as t:
        member = next(m for m in t.getmembers()
                      if m.isfile() and (m.name == want or m.name.endswith("/" + want)))
        session = json.load(t.extractfile(member))
except Exception as exc:                      # noqa: BLE001 -- reported as the failure
    print("cannot read %s from %s: %s %s" % (want, pkg, type(exc).__name__, exc)); sys.exit(1)
ok = session.get("session_id") == sid and session.get("collection") == stored
print("session_id=%s collection=%s" % (session.get("session_id"), session.get("collection")))
sys.exit(0 if ok else 1)
ENDPY
    check "#472: the export of '$SC' carries the session generated under '$SL'" $? \
      "package $spgpkg"
    [ -n "$spgpkg" ] && [ "$spgpkg" != "None" ] && rm -f "$EXPORTS/$spgpkg"
  fi
fi
[ -n "$sppkg" ] && rm -f "$EXPORTS/$sppkg"
drop_collection "$SC"
# The session file outlives its collection by design (spec §8 rule 4).
[ -z "$spsid" ] || (cd "$REPO_ROOT" && docker compose exec -T api \
  rm -f "/app/uploads/goldstandard_sessions/$spsid.json") >/dev/null 2>&1 || true

# ── downloading a package, and expiry (#677) ─────────────────────────────────
# A full download through the proxy deletes a package exported here; an
# interrupted one keeps it; a recorded package past EXPORT_RETENTION_HOURS (the
# default, 24) is swept while one copied in is kept; an End User is refused.
# Fixtures come from package_retention_stack.py inside the API container.
retention() { (cd "$REPO_ROOT" && docker compose exec -T api python - "$@" < scripts/verify/package_retention_stack.py); }
audit_has() {   # audit_has <action> <file> <python condition on r>: exit 0 when a record matches
  api_get "/audit?action=$1&limit=1000" | python3 -c "
import json, sys
r = [r for r in json.load(sys.stdin)['records'] if r['details'].get('file') == sys.argv[1]]
sys.exit(0 if r and eval(sys.argv[2], {'r': r[0]}) else 1)" "$2" "$3"
}

api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$C\",\"include_models\":false}" > /tmp/vfy_dl_exp.json
djob=$(python3 -c "import json;print(json.load(open('/tmp/vfy_dl_exp.json'))['job_id'])")
check_eq "#677: an export to download completes" "$(wait_for_job "/export/job/$djob" 1800)" "completed"
DPKG=$(api_get "/export/job/$djob" | jfield "['filename']")
read -r dsize dexp <<<"$(api_get "/packages" | python3 -c "
import json, sys
p = next(p for p in json.load(sys.stdin)['packages'] if p['filename'] == sys.argv[1])
print(p['size_bytes'], p['expires_at'])" "$DPKG")"
[ -n "$dexp" ] && [ "$dexp" != "None" ]
check "#677: GET /packages says when the new export expires ($dexp)" $?
dcode=$(curl -s -o /tmp/vfy_dl.bin -m 600 -w '%{http_code}' "$API/packages/$DPKG")
check_eq "#677: GET /packages/{filename} downloads the package" "$dcode" "200"
check_eq "#677: ... every byte of it" "$(wc -c < /tmp/vfy_dl.bin | tr -d ' ')" "$dsize"
[ ! -e "$EXPORTS/$DPKG" ] && ! api_get "/packages" | grep -q "\"$DPKG\""
check "#677: a full download deletes the package from ./exports and the listing" $?
audit_has package.download "$DPKG" "r['details'].get('completed') is True and r['result'] == 'success'"
check "#677: the download is audited as package.download, completed" $?
audit_has package.delete "$DPKG" "r['details'].get('reason') == 'downloaded' and r['actor_kind'] == 'user'"
check "#677: the deletion is audited as package.delete, reason downloaded, by the user" $?
rm -f /tmp/vfy_dl.bin

IPKG="ragpkg-vfy677-int-$$.tar.gz"
retention junk "$IPKG" 64 0 >/dev/null
command curl -s -o /dev/null -b "$RAG_AUTH_JAR" --limit-rate 1M --max-time 2 "$API/packages/$IPKG"
sleep 3
retention exists "$IPKG"
check "#677: an interrupted download keeps the package" $?
audit_has package.download "$IPKG" "r['details'].get('completed') is False"
check "#677: ... and its package.download record says it was incomplete" $?
retention remove "$IPKG"

OPKG="ragpkg-vfy677-old-$$.tar.gz"; NPKG="ragpkg-vfy677-dropin-$$.tar.gz"
retention junk "$OPKG" 1 25 >/dev/null
retention junk "$NPKG" 1 none >/dev/null
retention sweep > /tmp/vfy_sweep.txt
! retention exists "$OPKG" && grep -qx "$OPKG" /tmp/vfy_sweep.txt
check "#677: the sweep deletes a package recorded more than EXPORT_RETENTION_HOURS ago" $? "$(cat /tmp/vfy_sweep.txt)"
retention exists "$NPKG"
check "#677: ... and keeps a package copied in, which isn't recorded" $?
audit_has package.delete "$OPKG" "r['details'].get('reason') == 'expired' and r['actor'] == 'system'"
check "#677: the expiry is audited as package.delete, reason expired, by the system" $?

EUJAR=$(auth_jar end_user) || EUJAR=""
check_eq "#677: an End User is refused GET /packages/{filename}" \
  "$(command curl -s -o /dev/null -m 60 -b "$EUJAR" -w '%{http_code}' "$API/packages/$NPKG")" "403"
retention exists "$NPKG"
check "#677: ... and the package stays" $?
retention remove "$NPKG"

# ── a key export: encrypted by default, a new key each time (#676) ───────────
# A default export writes <package>.tar.gz.age and <package>.key (0600) and
# never a plain archive; each export has its own key; import needs the key
# file's text; a full download of the key deletes the key and keeps the package.
key_export() {   # key_export <outfile>: start a default export, print its job id
  api_post "/export" "{\"collection\":\"$C\",\"include_models\":false}" > "$1"
  python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['job_id'])" "$1"
}
kjob=$(key_export /tmp/vfy_key_exp.json)
check_eq "#676: a default export completes" "$(wait_for_job "/export/job/$kjob" 1800)" "completed"
api_get "/export/job/$kjob" > /tmp/vfy_key_job.json
KPKG=$(jfield "['filename']" < /tmp/vfy_key_job.json)
KKEY=$(jfield "['key_filename']" < /tmp/vfy_key_job.json)
check_eq "#676: ... encrypted with a new key" "$(jfield "['encryption']" < /tmp/vfy_key_job.json)" "key"
check_eq "#676: ... its key file is <package>.key" "$KKEY" "$KPKG.key"
check_eq "#676: ./exports holds exactly the package and its key file for it" \
  "$(ls -A "$EXPORTS" | grep -F "${KPKG%.tar.gz.age}" | sort | tr '\n' ' ')" "$KPKG $KKEY "
check_eq "#676: the key file's mode is 600" \
  "$(cd "$REPO_ROOT" && docker compose exec -T api stat -c %a "/app/exports/$KKEY" | tr -d '\r')" "600"
kpub=$(cd "$REPO_ROOT" && docker compose exec -T api grep '^# public key: ' "/app/exports/$KKEY" | tr -d '\r')

# Two key builds of one collection in the same second (#860), run in the API
# container with the build's clock fixed to a past second no export uses: the
# second gets `-2` (RAG_EXPORT_SPECIFICATIONS.md §4.1) and all four files are
# kept. The collision is forced, so the check doesn't depend on two builds
# getting the same <id8>: both builds are given the first build's plain stem
# through a wrapped package_stem. Only
# these builds are patched; export output is unchanged. Every file the builds open for writing in ./exports is recorded through
# Python's `open` audit event, so "no unencrypted archive" is checked on each
# write instead of by sampling the folder (#860): only the encrypted package's
# and the key's temporaries are written, and each package is an age file.
(cd "$REPO_ROOT" && docker compose exec -T api python - "$C") > /tmp/vfy_same_second.txt 2>&1 <<'ENDPY'
import hashlib, os, sys
sys.path.insert(0, "/app")
from datetime import datetime, timezone
from unittest.mock import patch
from services import age_stream, packager

exports = packager.exports_dir()
root = os.path.abspath(exports)
writes, recording = [], [False]
WRITE = os.O_WRONLY | os.O_RDWR | os.O_CREAT


def hook(event, args):
    if recording[0] and event == "open" and isinstance(args[0], str) and isinstance(args[2], int) \
            and args[2] & WRITE and os.path.dirname(os.path.abspath(args[0])) == root:
        writes.append(os.path.basename(args[0]))


def check(ok, name, detail=""):
    print(f"{0 if ok else 1}|{name}|{detail}".replace("\n", " "))


def digest(name):
    return hashlib.sha256((exports / name).read_bytes()).hexdigest()


real_stem, stems = packager.package_stem, []


def forced_stem(collection, when, id8):
    # Every build gets the first build's <id8>, so the second's plain stem is taken.
    stems.append(real_stem(collection, when, stems[0].rsplit("-", 1)[1] if stems else id8))
    return stems[-1]


sys.addaudithook(hook)
built = []
try:
    with patch.object(packager, "_now", return_value=datetime(2001, 1, 1, tzinfo=timezone.utc)), \
         patch.object(packager, "package_stem", forced_stem):
        recording[0] = True
        built.append(packager.build(sys.argv[1], key=True))
        kept = {built[0][k]: digest(built[0][k]) for k in ("filename", "key_filename")}
        built.append(packager.build(sys.argv[1], key=True))
        recording[0] = False
    first, second = built
    stem = first["filename"][:-len(age_stream.ENCRYPTED_SUFFIX)]
    check(second["filename"] == stem + "-2" + age_stream.ENCRYPTED_SUFFIX,
          "#860: two exports of one collection in the same second get distinct names, the second -2",
          f'{first["filename"]} / {second["filename"]}')
    check(len(stems) == 2 and stems == [stem, stem],
          "#860: ... the second build was given the first build's name, which was taken", " / ".join(stems))
    check(all(digest(n) == d for n, d in kept.items()),
          "#860: ... and the first build's package and key file are unchanged", " ".join(kept))
    names = [r[k] for r in built for k in ("filename", "key_filename")]
    check(all((exports / n).is_file() for n in names),
          "#860: ... and both packages and both key files are kept", " ".join(names))
    texts = [(exports / r["key_filename"]).read_text() for r in built]
    publics = [next(l for l in t.splitlines() if l.startswith("# public key: ")) for t in texts]
    check(publics[0] != publics[1] and all(r["filename"] in t for r, t in zip(built, texts)),
          "#860: ... each key file holds its own key and names its own package", " / ".join(publics))
    temps = {f".{n}.partial" for n in names}
    check(bool(writes) and set(writes) <= temps,
          "#676: a key build writes only the package's and the key's temporaries in ./exports",
          " ".join(writes))
    check(not any(w.endswith(".tar.gz") or w.endswith(".tar.gz.partial") for w in writes),
          "#676: ... and never an unencrypted archive", " ".join(writes))
    heads = []
    for r in built:
        with (exports / r["filename"]).open("rb") as fh:
            heads.append(fh.read(len(age_stream.VERSION_LINE)))
    check(all(h == age_stream.VERSION_LINE for h in heads),
          "#676: ... and each placed package is an age file", repr(heads))
finally:
    for r in built:
        for k in ("filename", "key_filename"):
            if r.get(k):
                (exports / r[k]).unlink(missing_ok=True)
ENDPY
[ "$(grep -c '^[01]|' /tmp/vfy_same_second.txt)" = "8" ]
check "#860: the same-second check ran all eight of its checks" $? "$(tail -5 /tmp/vfy_same_second.txt | tr '\n' ' ')"
while IFS='|' read -r rc name detail; do
  check "$name" "$rc" "$detail"
done < <(grep '^[01]|' /tmp/vfy_same_second.txt)

kjob2=$(key_export /tmp/vfy_key_exp2.json)
check_eq "#676: a second default export completes" "$(wait_for_job "/export/job/$kjob2" 1800)" "completed"
api_get "/export/job/$kjob2" > /tmp/vfy_key_job2.json
KPKG2=$(jfield "['filename']" < /tmp/vfy_key_job2.json); KKEY2=$(jfield "['key_filename']" < /tmp/vfy_key_job2.json)
check_eq "#676: the two exports are two packages (different names)" "$([ "$KPKG2" != "$KPKG" ] && echo different || echo "same: $KPKG")" "different"
kpub2=$(cd "$REPO_ROOT" && docker compose exec -T api grep '^# public key: ' "/app/exports/$KKEY2" | tr -d '\r')
[ -n "$kpub" ] && [ -n "$kpub2" ] && [ "$kpub" != "$kpub2" ]
check "#676: each export has its own key" $? "$kpub / $kpub2"

code=$(post_code "/import" "{\"filename\":\"$KPKG\",\"on_conflict\":\"rename\"}" /tmp/vfy_key_nokey.json)
check_eq "#676: import without the key is refused 400" "$code" "400"
check_eq "#676: ... KEY_FILE_REQUIRED" "$(jfield "['error']['code']" < /tmp/vfy_key_nokey.json)" "KEY_FILE_REQUIRED"

kcode=$(curl -s -o /tmp/vfy_key.txt -m 120 -w '%{http_code}' "$API/packages/$KKEY")
check_eq "#676: GET /packages/<package>.key downloads the key file" "$kcode" "200"
grep -q '^AGE-SECRET-KEY-1' /tmp/vfy_key.txt
check "#676: ... an age key file" $?
[ ! -e "$EXPORTS/$KKEY" ] && [ -e "$EXPORTS/$KPKG" ]
check "#676: the key's full download deletes the key and keeps the package" $?
api_get "/packages" | python3 -c "
import json, sys
p = next(p for p in json.load(sys.stdin)['packages'] if p['filename'] == sys.argv[1])
sys.exit(0 if p['encryption'] == 'key' and p['key_on_server'] is False else 1)" "$KPKG"
check "#676: GET /packages says the package is a key package whose key is no longer on the server" $?

python3 - "$KPKG" /tmp/vfy_key.txt > /tmp/vfy_key_import_body.json <<'ENDPY'
import json, sys
print(json.dumps({"filename": sys.argv[1], "on_conflict": "rename", "key": open(sys.argv[2]).read()}))
ENDPY
api_post "/import" "@/tmp/vfy_key_import_body.json" > /tmp/vfy_key_imp.json
kimp=$(jfield "['job_id']" < /tmp/vfy_key_imp.json)
check_eq "#676: import with the key file completes" "$(wait_for_job "/import/job/$kimp" 1800)" "completed"
kcoll=$(api_get "/import/job/$kimp" | jfield "['collection']")
[ -n "$kcoll" ] && [ "$kcoll" != "None" ] && drop_collection "$kcoll"
# A wrong key (reviewer, #676): the first package's key on the second package
# fails the job DECRYPT_FAILED (reason key), names no key, and touches nothing.
state_before=$(enc_state)
ksum() { python3 -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" "$EXPORTS/$KPKG2"; }
ksum_before=$(ksum)
python3 - "$KPKG2" /tmp/vfy_key.txt > /tmp/vfy_key_wrong_body.json <<'ENDPY'
import json, sys
print(json.dumps({"filename": sys.argv[1], "on_conflict": "replace", "key": open(sys.argv[2]).read()}))
ENDPY
api_post "/import" "@/tmp/vfy_key_wrong_body.json" > /tmp/vfy_key_wrong.json
kwjob=$(jfield "['job_id']" < /tmp/vfy_key_wrong.json)
wait_for_job "/import/job/$kwjob" 900 >/dev/null
api_get "/import/job/$kwjob" > /tmp/vfy_key_wrong_job.json
python3 - /tmp/vfy_key_wrong_job.json > /tmp/vfy_key_wrong.txt 2>&1 <<'ENDPY'
import json, sys
d = json.load(open(sys.argv[1]))
print(d["status"], d["error_code"], d["error_detail"], d.get("encryption"))
sys.exit(0 if d["status"] == "failed" and d["error_code"] == "DECRYPT_FAILED"
         and d["error_detail"] == {"reason": "key"} and d.get("encryption") == "key"
         and "AGE-SECRET-KEY" not in json.dumps(d) else 1)
ENDPY
check "#676: a wrong key fails the import DECRYPT_FAILED (reason key) and the job names no key" $? "$(tail -1 /tmp/vfy_key_wrong.txt)"
[ "$(enc_state)" = "$state_before" ] && [ "$(ksum)" = "$ksum_before" ]
check "#676: ... and touches nothing: collections, their counts and the package file unchanged" $?
rm -f /tmp/vfy_key_wrong_body.json

# The package's full download leaves its key (reviewer, #676): each file is
# deleted by its own download, so downloading the package first never loses the key.
check_eq "#676: the second package downloads" "$(curl -s -o /dev/null -m 600 -w '%{http_code}' "$API/packages/$KPKG2")" "200"
[ ! -e "$EXPORTS/$KPKG2" ] && [ -e "$EXPORTS/$KKEY2" ]
check "#676: the package's full download deletes the package and keeps its key file" $?
check_eq "#676: ... and the export job still says its key is on the server" \
  "$(api_get "/export/job/$kjob2" | jfield "['key_on_server']")" "True"
check_eq "#676: the key file still downloads after its package" \
  "$(curl -s -o /dev/null -m 120 -w '%{http_code}' "$API/packages/$KKEY2")" "200"
[ ! -e "$EXPORTS/$KKEY2" ]
check "#676: ... and its full download deletes it" $?
rm -f /tmp/vfy_key.txt /tmp/vfy_key_import_body.json
# A full download deletes each remaining file (#677, #676): that is the clean-up.
curl -s -o /dev/null -m 600 "$API/packages/$KPKG"

# ── verified recovery across an API restart (#43, #44; opt-in: restarts the API) ──
RP="${PREFIX}BatchRecovery"
# Never the live rag-docker project, whatever RAG_VERIFY_LIVE says (#152).
if [ "${RAG_ALLOW_RESTART:-0}" = "1" ]; then restart_refusal=$(restart_refusal_reason); fi
if [ "${RAG_ALLOW_RESTART:-0}" != "1" ]; then
  skip "batch recovery across an API restart" "set RAG_ALLOW_RESTART=1 to include it"
elif [ -n "$restart_refusal" ]; then
  check "batch recovery across an API restart" 1 "$restart_refusal"
elif ! [[ "$RP" =~ ^Vfy[A-Za-z0-9_]+$ ]]; then
  # batch_recovery.py refuses any other prefix, as a guard on its destructive phases.
  skip "batch recovery across an API restart" "batch_recovery.py accepts only Vfy… prefixes; RAG_TEST_PREFIX='$PREFIX' gives '$RP'"
else
  (cd "$REPO_ROOT" && docker compose exec -T api python - prepare --prefix "$RP" \
    < scripts/verify/batch_recovery.py) > /tmp/vfy_recovery_prepare.log 2>&1
  check "batch faults fail truthfully and retain verified recovery" $? \
    "$(grep -E 'Error|AssertionError' /tmp/vfy_recovery_prepare.log | tail -1)"
  (cd "$REPO_ROOT" && docker compose restart api) >/dev/null 2>&1
  for _ in $(seq 1 90); do [ "$(api_code "$API/health")" = "200" ] && break; sleep 2; done
  (cd "$REPO_ROOT" && docker compose exec -T api python - check --prefix "$RP" \
    < scripts/verify/batch_recovery.py) > /tmp/vfy_recovery_check.log 2>&1
  check "recovery survives restart; owned scratch swept, unowned names kept" $? \
    "$(grep -E 'Error|AssertionError' /tmp/vfy_recovery_check.log | tail -1)"
  (cd "$REPO_ROOT" && docker compose exec -T api python - cleanup --prefix "$RP" \
    < scripts/verify/batch_recovery.py) > /tmp/vfy_recovery_cleanup.log 2>&1
  check "recovery acceptance fixtures are removed" $?
fi

rm -f "$EXPORTS/$PKG"
drop_collection "$C"
cleanup_prefixed
bash ./10_validity.sh
check "retained-session validity acceptance suite" $?

# -- transfer and tuning paths with no check before (#387) --------------------
# Import refusals, on_conflict, unknown job ids, /packages, export without the
# model store, retrieve.py (E8-E10), E11 and the distribution scripts; its own
# collection and packages, removed again.
bash ./15_transfer_paths.sh
check "transfer and tuning paths suite (#387)" $?
summary
