#!/usr/bin/env bash
# External-Ollama mode (#673): SPECIFICATIONS.md §2.7 and §10.12.
#
# Every run runs test_external_ollama.py in the API image with no network, and
# test_check_external_ollama.py on the host (the helper, with stub tools). The
# external-mode checks need `stack.sh run --external-ollama`, on a host with a
# native Ollama set up as README "External Ollama (native)" says (its models
# pulled): no ollama service runs and the ollama-relay does, the api
# container's check passes, /api/health/details reports the version and what
# the shared Ollama has loaded, ingest proves Weaviate reaches the host's
# Ollama through the ollama-relay (#966), the relay passes only the calls
# SPECIFICATIONS.md §2.7 lists and refuses any other path with 403 (#972),
# export with models is refused and
# one without them imports back, and a reindex is accepted. Outside RAG_SKIP_SLOW, hnsw and semantic
# questions return the fixture. Anywhere else they are skipped. Nothing here
# pulls, loads or unloads a model in the host's Ollama.
cd "$(dirname "$0")" && . ./lib.sh
REPO_ROOT="$(cd ../.. && pwd)"
FIX="${RAG_FIXTURES:-/tmp/rag-verify-fixtures}"
[ -d "$FIX" ] || python3 ./fixtures.py "$FIX" >/dev/null
require_stack
C="${PREFIX}ExtOllama"
OUT="$(mktemp)"
trap 'rm -f "$OUT" /tmp/vfy_eo.json' EXIT

section "External-Ollama units: settings, requests, health, import, export, helper"
API_IMAGE="$(cd "$REPO_ROOT" && docker compose images -q api)"
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$API_IMAGE" python scripts/tests/test_external_ollama.py)
check "test_external_ollama.py registered regression checks" $?

python3 "$REPO_ROOT/scripts/tests/test_check_external_ollama.py"
check "check-external-ollama.sh: the listener check and its exit status, with stub tools (test_check_external_ollama.py)" $?

if [ "${RAG_VERIFY_EXTERNAL_OLLAMA:-0}" != 1 ]; then
  skip "external-Ollama mode on a native Ollama: helper, health, ingest, export, import, reindex" \
    "run stack.sh run --external-ollama"
  summary
  exit $?
fi

section "The stack runs no Ollama of its own"
services=$(cd "$REPO_ROOT" && docker compose ps --services 2>/dev/null | tr '\n' ' ')
case " $services " in
  *" ollama "*) false ;;
  *) true ;;
esac
check "no ollama service runs in the project" $? "services: $services"
running=$(cd "$REPO_ROOT" && docker compose ps --services --filter status=running 2>/dev/null | tr '\n' ' ')
case " $running " in
  *" ollama-relay "*) true ;;
  *) false ;;
esac
check "the ollama-relay runs (the name ollama, forwarding to the host's Ollama, #966)" $? "running: $running"
# #966: the name `ollama` is only the relay's network alias, so the api and
# Weaviate must resolve it to the relay's address and nothing else (a leftover
# ollama container on rag-internal would answer to the same name).
relay_ip=$(cd "$REPO_ROOT" && docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' \
  "$(docker compose ps -q ollama-relay)" 2>/dev/null | tr -s ' ' '\n' | grep . | sort -u | tr '\n' ' ')
for svc in api weaviate; do
  resolved=$(cd "$REPO_ROOT" && docker compose exec -T "$svc" getent ahostsv4 ollama </dev/null 2>/dev/null \
    | awk '{print $1}' | sort -u | tr '\n' ' ')
  [ -n "$relay_ip" ] && [ "$resolved" = "$relay_ip" ]
  check "$svc resolves ollama to the ollama-relay alone" $? "ollama: ${resolved:-nothing}; relay: ${relay_ip:-not found}"
done
_rag_require_lock_owner
(cd "$REPO_ROOT" && docker compose exec -T api python -m ollama_check </dev/null) > "$OUT" 2>&1
check "the api container's check passes (python -m ollama_check)" $? "$(cat "$OUT")"
grep -q "^ollama-check: ok: reached Ollama " "$OUT"
check "... and it reached the host's Ollama through the ollama-relay" $? "$(head -3 "$OUT")"

section "The ollama-relay forwards only the §2.7 calls (#972)"
# From the api container, through the name `ollama`. The refused requests are
# ones the host's Ollama would answer with something other than 403 (GET / is
# 200 "Ollama is running", /api/embeddings and /api/show 200, a delete or copy
# of a missing model 404), sent with methods or names that change nothing if
# the relay forwarded them; the relay's own 403 is nginx's page.
(cd "$REPO_ROOT" && docker compose exec -T api python - <<'PY') > "$OUT" 2>&1
import httpx
from config import settings
from services import ollama_client
base = ollama_client._BASE
missing = "rag-verify-no-such-model:972"
allowed = [("GET", "/api/version", None), ("GET", "/api/tags", None), ("GET", "/api/ps", None)]
refused = [("GET", "/", None),
           ("POST", "/api/embeddings", {"model": settings.embed_model, "prompt": "x"}),
           ("POST", "/api/show", {"model": settings.embed_model}),
           ("DELETE", "/api/delete", {"model": missing}),
           ("POST", "/api/copy", {"source": missing, "destination": missing + "-copy"}),
           ("GET", "/api/pull", None), ("GET", "/api/push", None), ("GET", "/api/create", None),
           ("GET", "/api/generate", None), ("GET", "/api/chat/x", None)]
with httpx.Client(timeout=30) as http:
    for kind, cases in (("allowed", allowed), ("refused", refused)):
        for method, path, body in cases:
            r = http.request(method, base + path, json=body)
            relay = r.status_code == 403 and "nginx" in r.text
            print(kind, method, path, r.status_code, "relay-403" if relay else "-")
PY
sed 's/^/  relay: /' "$OUT"
bad=$(awk '$1 == "allowed" && $4 != 200' "$OUT")
[ -z "$bad" ] && [ "$(grep -c '^allowed ' "$OUT")" = 3 ]
check "GET /api/version, /api/tags and /api/ps pass through the relay (200)" $? "${bad:-$(head -5 "$OUT")}"
bad=$(awk '$1 == "refused" && $5 != "relay-403"' "$OUT")
[ -z "$bad" ] && [ "$(grep -c '^refused ' "$OUT")" = 10 ]
check "every other path, model management included, gets the relay's own 403" $? "${bad:-$(head -5 "$OUT")}"

section "Health in external mode"
check_eq "GET /api/health is 200" "$(api_code "$API/health")" "200"
api_get "/health/details" > /tmp/vfy_eo.json
python3 - /tmp/vfy_eo.json <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
version = d["services"]["ollama"].get("version")
r = d.get("resources") or {}
ok = (isinstance(version, str) and version
      and r.get("memory", {}).get("status") == "external"
      and "recommended_minimum_gb" not in r.get("memory", {})
      and isinstance(r.get("ollama_loaded"), list))
print(version)
sys.exit(0 if ok else 1)
PY
check "/health/details reports the Ollama version, memory 'external' with no advice, and what Ollama has loaded" $? \
  "$(head -c 400 /tmp/vfy_eo.json)"

section "Ingest: Weaviate embeds through the host's Ollama"
drop_collection "$C"; drop_collection "${C}Back"; make_collection "$C"
curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$C" -F "strategy=fixed" \
  -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$FIX/policies.txt" > /tmp/vfy_eo.json
job=$(jfield "['job_id']" < /tmp/vfy_eo.json)
check_eq "the fixture is ingested (Weaviate's text2vec-ollama embedded it)" "$(wait_for_job "/ingest/job/$job" 900)" "completed"
count=$(api_get "/collections" | python3 -c "
import json, sys
print([c['object_count'] for c in json.load(sys.stdin)['collections'] if c['name'] == sys.argv[1]][0])" "$C" 2>/dev/null)
[ -n "$count" ] && [ "$count" -gt 0 ]
check "the collection holds the fixture's chunks" $? "count '$count'"

section "Export and import"
code=$(curl -s -m 120 -o /tmp/vfy_eo.json -w '%{http_code}' -X POST "$API/export" \
  -H 'Content-Type: application/json' -d "{\"encryption\":\"none\",\"collection\":\"$C\",\"include_models\":true}")
check_eq "an export with models is refused (400 MODELS_NOT_EXPORTABLE)" \
  "$code $(jfield "['error']['code']" < /tmp/vfy_eo.json)" "400 MODELS_NOT_EXPORTABLE"
api_post "/export" "{\"encryption\":\"none\",\"collection\":\"$C\",\"include_models\":false}" > /tmp/vfy_eo.json
ejob=$(jfield "['job_id']" < /tmp/vfy_eo.json)
check_eq "an export without models completes" "$(wait_for_job "/export/job/$ejob" 1800)" "completed"
pkg=$(api_get "/export/job/$ejob" | jfield "['filename']")
api_post "/import" "{\"filename\":\"$pkg\",\"on_conflict\":\"rename\"}" > /tmp/vfy_eo.json
ijob=$(jfield "['job_id']" < /tmp/vfy_eo.json)
check_eq "the package imports back under a new name" "$(wait_for_job "/import/job/$ijob" 1800)" "completed"
api_get "/import/job/$ijob" > /tmp/vfy_eo.json
python3 -c "
import json, sys
notes = json.load(open('/tmp/vfy_eo.json')).get('notes') or []
sys.exit(0 if any('reported by the external Ollama' in n for n in notes) else 1)"
check "the import checked the embedding model through the external Ollama" $? "$(head -c 400 /tmp/vfy_eo.json)"
imported=$(jfield "['collection']" < /tmp/vfy_eo.json)

section "Reindex keeps the stored endpoint (http://ollama:${RAG_VERIFY_OLLAMA_PORT:-11434})"
api_post "/tune/reindex" "{\"collection\":\"$C\"}" > /tmp/vfy_eo.json
rjob=$(jfield "['job_id']" < /tmp/vfy_eo.json)
check_eq "a reindex of the collection completes" "$([ -n "$rjob" ] && wait_for_job "/tune/job/$rjob" 1800 || echo "refused: $(head -c 200 /tmp/vfy_eo.json)")" "completed"

if [ "$SKIP_SLOW" = "1" ]; then
  skip "hnsw and semantic questions through the host's Ollama" "set RAG_SKIP_SLOW=0 to include model calls"
else
  section "Questions through the host's Ollama"
  for mode in hnsw semantic; do
    api_post "/query" "{\"question\":\"who approves overtime?\",\"collection\":\"$C\",\"retrieval_mode\":\"$mode\",\"top_k\":3,\"alpha\":0.5,\"include_citations\":true,\"response_format\":\"end_user\"}" > /tmp/vfy_eo.json
    python3 -c "
import json, sys
d = json.load(open('/tmp/vfy_eo.json'))
sys.exit(0 if d.get('answer', '').strip() and any(c.get('source_file') == 'policies.txt' for c in d.get('citations') or []) else 1)"
    check "a $mode question is answered and cites the fixture" $? "$(head -c 300 /tmp/vfy_eo.json)"
  done
fi

drop_collection "$C"
[ -z "${imported:-}" ] || drop_collection "$imported"
[ -z "${pkg:-}" ] || rm -f "${RAG_EXPORTS_DIR:?}/$pkg"
summary
exit $?
