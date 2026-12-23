#!/usr/bin/env bash
# SPECIFICATIONS.md §10.2 — Query
cd "$(dirname "$0")" && . ./lib.sh
REPO_ROOT="$(cd ../.. && pwd)"
FIX="${RAG_FIXTURES:-/tmp/rag-verify-fixtures}"
[ -d "$FIX" ] || python3 ./fixtures.py "$FIX" >/dev/null
require_stack
bash ./11_retrieval.sh
check "effective retrieval controls acceptance suite" $?
C="${PREFIX}Query"

section "§10.2 Query"
# A failed metrics write never fails a query, and metrics.jsonl is bounded (#374):
# controlled, in the API image with no network.
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_metrics.py)
check "a failed metrics write keeps the answer; metrics.jsonl is bounded and reloads (#374)" $?
# Citation scores are higher-is-better in every mode, and null when missing (#376):
# controlled in the API image with no network, then on the real Weaviate with each
# distance metric (models controlled, no LLM work).
(cd "$REPO_ROOT" && docker run --rm --network none -v "$REPO_ROOT:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_citation_score.py)
check "citation scores convert each metric's distance, best first; missing reads as null (#376)" $?
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_PREFIX="$PREFIX" api python - < scripts/verify/citation_score.py)
check "real Weaviate: cosine, dot and l2-squared scores, and a recreated collection's new metric (#376)" $?
# hnsw and flat query vectors are the ones Weaviate makes (/api/embed, #936): the
# embedding model is real, the reformulation and answer controlled.
(cd "$REPO_ROOT" && docker compose exec -T -e RAG_TEST_PREFIX="$PREFIX" api python - < scripts/verify/query_embedding.py)
check "hnsw and flat query vectors match Weaviate's (/api/embed): dot and l2-squared collections return their own fixture, scores as semantic's (#936)" $?

drop_collection "$C"; make_collection "$C"
curl -s -m 600 -X POST "$API/ingest/upload" -F "collection=$C" -F "strategy=fixed" \
  -F "chunk_size=150" -F "min_chunk_size=40" -F "files=@$FIX/policies.txt" > /tmp/vfy_q.json
job=$(python3 -c "import json;print(json.load(open('/tmp/vfy_q.json'))['job_id'])")
wait_for_job "/ingest/job/$job" 900 >/dev/null

ask() {  # ask <mode> <format> <citations> -> writes /tmp/vfy_ans.json, and its HTTP status to /tmp/vfy_ans.code
  # curl -o leaves an old file in place when a request fails, so no old answer
  # or status is read after one (#595).
  _rag_require_lock_owner
  rm -f /tmp/vfy_ans.json /tmp/vfy_ans.code
  curl -s -m 600 -o /tmp/vfy_ans.json -w '%{http_code}' -X POST "$API/query" -H 'Content-Type: application/json' \
    -d "{\"question\":\"who approves overtime?\",\"collection\":\"$C\",\"retrieval_mode\":\"$1\",\"top_k\":3,\"alpha\":0.5,\"include_citations\":$3,\"response_format\":\"$2\"}" > /tmp/vfy_ans.code
}

if [ "$SKIP_SLOW" = "1" ]; then
  skip "LLM query assertions" "set RAG_SKIP_SLOW=0 to include model calls"
  summary; exit $?
fi

# ── a question returns an answer, with usable latencies ──────────────────────
ask hnsw end_user true
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_ans.json'))
sys.exit(0 if d.get('answer','').strip() else 1)"
check "a question returns a non-empty answer" $?
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_ans.json'))
sys.exit(0 if d.get('retrieval_latency_ms',0) > 0 and d.get('llm_latency_ms',0) > 0 else 1)"
check "latency fields present and non-zero" $? \
  "$(python3 -c "import json;d=json.load(open('/tmp/vfy_ans.json'));print(d.get('retrieval_latency_ms'),d.get('llm_latency_ms'))")"

# ── citations are shaped correctly ───────────────────────────────────────────
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_ans.json'))
c = d.get('citations') or []
ok = bool(c) and all(
    isinstance(x.get('source_file'), str) and x['source_file']
    and (x.get('score') is None or isinstance(x.get('score'), (int, float)))
    and isinstance(x.get('chunk_index'), int)
    and isinstance(x.get('excerpt'), str) for x in c)
sys.exit(0 if ok else 1)"
check "citations carry source_file, chunk_index, score and excerpt" $?

ask hnsw end_user false
python3 -c "
import json,sys; d=json.load(open('/tmp/vfy_ans.json'))
sys.exit(0 if not d.get('citations') else 1)"
check "citations are withheld when not requested" $?

# ── all four retrieval modes ─────────────────────────────────────────────────
for mode in hnsw flat hybrid semantic; do
  ask "$mode" end_user true
  python3 -c "
import json,sys
try: d=json.load(open('/tmp/vfy_ans.json'))
except Exception: sys.exit(1)
sys.exit(0 if 'error' not in d and d.get('chunks_retrieved',0) > 0 and d.get('answer','').strip() else 1)"
  check "retrieval mode '$mode' returns results" $?
  python3 -c "
import json,sys
try: c=json.load(open('/tmp/vfy_ans.json')).get('citations') or []
except Exception: sys.exit(1)
s=[x.get('score') for x in c]
sys.exit(0 if s and all(isinstance(v,(int,float)) for v in s) and s==sorted(s,reverse=True) else 1)"
  check "retrieval mode '$mode' citation scores are numbers, best (highest) first (#376)" $? \
    "$(python3 -c "import json;print([x.get('score') for x in json.load(open('/tmp/vfy_ans.json')).get('citations') or []])" 2>/dev/null)"
done

# ── end_user is shorter than engineer ────────────────────────────────────────
# The end_user prompt asks for a short answer (#109), but a CPU model still
# varies answer to answer, so a single pair is noise. Compare the median length
# across trials: one long answer can swing a mean over a few trials. A pair with
# a failed query is dropped, never counted as a short answer, and more than half
# of the trials must answer (#567). The default is 9 pairs: with 3, the check
# still flipped when the two medians were close (#1188).
answer_length() {  # answer_length <curl exit> -> the last answer's length, or "error: <why>"
  python3 - "$1" <<'ENDPY'
import json, sys
try:
    raw = open("/tmp/vfy_ans.json", "rb").read()
except OSError:
    raw = b""
try:
    code = open("/tmp/vfy_ans.code").read().strip() or "none"
except OSError:
    code = "none"
body = " ".join(raw.decode("utf-8", "replace").split())[:150]
try:
    answer = json.loads(raw).get("answer")
except (ValueError, AttributeError):
    answer = None
if isinstance(answer, str) and answer.strip():
    print(len(answer))
elif body:
    print("error: HTTP %s: %s" % (code, body))
else:
    print("error: no response (curl exit %s, HTTP %s)" % (sys.argv[1], code))
ENDPY
}
trials="${RAG_FORMAT_TRIALS:-9}"
eu_lens=""; en_lens=""; eu_wins=0; answered=0; failures=""
for trial in $(seq 1 "$trials"); do
  ask flat end_user false;  eu=$(answer_length $?)
  ask flat engineer false;  en=$(answer_length $?)
  case "$eu" in error:*) failures="$failures; trial $trial end_user $eu" ;; esac
  case "$en" in error:*) failures="$failures; trial $trial engineer $en" ;; esac
  case "$eu$en" in *error:*) continue ;; esac
  answered=$((answered+1)); eu_lens="$eu_lens $eu"; en_lens="$en_lens $en"
  [ "$eu" -lt "$en" ] && eu_wins=$((eu_wins+1))
done
read -r eu_median en_median shorter <<<"$(python3 -c "
import statistics,sys
eu=[int(x) for x in sys.argv[1].split()]; en=[int(x) for x in sys.argv[2].split()]
if 2*len(eu) <= int(sys.argv[3]): print('- - 0'); sys.exit()
m,n=statistics.median(eu),statistics.median(en)
print(m, n, int(m < n))" "$eu_lens" "$en_lens" "$trials")"
[ "$shorter" = 1 ]
check "end_user answers are shorter than engineer by median length" $? \
  "median end_user=$eu_median engineer=$en_median over $answered/$trials answered pairs; end_user shorter in $eu_wins/$answered${failures:+; failed: ${failures#; }}"

# ── the query metrics reload after an API restart (#374; opt-in: it restarts the api) ──
# The queries above wrote metrics records; a restart goes through the
# lifespan's load_from_disk, so GET /metrics/latency must report the same records.
if [ "${RAG_ALLOW_RESTART:-0}" = "1" ]; then
  restart_refusal=$(restart_refusal_reason)
  if [ -n "$restart_refusal" ]; then
    check "query metrics reload after an API restart (#374)" 1 "$restart_refusal"
  else
    api_get "/metrics/latency?collection=$C&history_limit=500" > /tmp/vfy_metrics_before.json
    project="$COMPOSE_PROJECT_NAME"
    started=$(python3 -c "import time;print(time.time())")
    (cd "$REPO_ROOT" && docker compose -p "$project" restart api >/dev/null 2>&1)
    elapsed=$(wait_healthy_timed "$started" 300)
    api_get "/metrics/latency?collection=$C&history_limit=500" > /tmp/vfy_metrics_after.json
    python3 -c "
import json,sys
b=json.load(open('/tmp/vfy_metrics_before.json')); a=json.load(open('/tmp/vfy_metrics_after.json'))
sys.exit(0 if b['total_records'] > 0 and a['history'] == b['history'] else 1)"
    check "query metrics reload after an API restart (#374)" $? "healthy after ${elapsed:-never}s"
  fi
else
  skip "query metrics reload after an API restart (#374)" "set RAG_ALLOW_RESTART=1 to include it"
fi

drop_collection "$C"
cleanup_prefixed
summary
