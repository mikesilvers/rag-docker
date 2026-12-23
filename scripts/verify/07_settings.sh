#!/usr/bin/env bash
# Settings validation through the running API; the helper owns its collection.
set -uo pipefail
cd "$(dirname "$0")" && . ./lib.sh
proxy_bindings=$(cd ../.. && docker compose port proxy 80) || exit 2
python3 ./compose_target.py "$API" "$proxy_bindings" || exit 2
require_stack
section "Concurrent settings publication and failed-write preservation"
(cd ../.. && docker compose exec -T -e RAG_TEST_API_DIR=/app api python - SettingsPersistenceTests < scripts/tests/test_settings_persistence.py)
check "controlled retrieval/ingest concurrency and publication failures" $?
(cd ../.. && python3 scripts/tests/test_settings_implementation.py)
check "settings embedded implementation copies match runtime" $?
section "Settings refused before work, backends mocked (#386)"
(cd ../.. && docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_settings_validation.py)
check "test_settings_validation.py registered regression checks" $?
section "Hosted answer model, the API mocked (#1105)"
(cd ../.. && docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_anthropic_answer.py)
check "test_anthropic_answer.py registered regression checks" $?
python3 ./anthropic_config.py "$(cd ../.. && pwd)"
check "docker-compose.anthropic.yml adds only the api's three settings and the key's secret, with each mode file" $?
section "Per-collection answer settings, backends mocked (#1106)"
(cd ../.. && docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_answer_config.py)
check "test_answer_config.py registered regression checks" $?
section "Exact text for references in a question, backends mocked (#1107)"
(cd ../.. && docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e RAG_TEST_API_DIR=/repo/api "$(docker compose images -q api)" python scripts/tests/test_reference_lookup.py)
check "test_reference_lookup.py registered regression checks" $?
section "Damaged answer settings on the running API (#1106)"
ANSWERS="${PREFIX}Answers"
# Also release the verify lock: this trap replaces the one lock.sh set.
trap 'drop_collection "$ANSWERS"; _rag_lock_release 2>/dev/null || true' EXIT
make_collection "$ANSWERS"
# Bodies in variables: bash 3.2 brace-expands one written inside "$(...)".
SAVE="{\"collection\":\"$ANSWERS\",\"rules\":\"Be brief.\"}"
ASK="{\"collection\":\"$ANSWERS\",\"question\":\"inert\"}"
answer_file() {  # answer_file <python statement on p, the saved file>
  (cd ../.. && docker compose exec -T api python -c "from services import answer_config; p = answer_config._path('$ANSWERS'); $1")
}
answer_error() { python3 -c 'import json,sys; print(json.load(sys.stdin)["error"]["code"])' 2>/dev/null; }
check_eq "answer settings are saved" "$(api_post_code /answer/config "$SAVE")" 201
answer_file "assert p.is_file(); p.write_text('{')"
check "the saved file is damaged" $?
check_eq "a question is refused, not answered without the rules" \
  "$(api_post /query "$ASK" | answer_error)" ANSWER_SETTINGS_INVALID
check_eq "reading the damaged settings is refused" "$(api_code "$API/answer/config/$ANSWERS")" 409
check_eq "saving them again repairs them" "$(api_post_code /answer/config "$SAVE")" 201
check_eq "the repaired settings are read back" "$(api_get "/answer/config/$ANSWERS" | jfield "['rules']")" "Be brief."
# Exact references (#1107) in the built image, without docker-compose.references.yml:
# the folder isn't there, so no source can be named or used.
REF_SAVE="{\"collection\":\"$ANSWERS\",\"rules\":\"Other.\",\"reference_source\":\"absent\"}"
check_eq "a save naming a reference source that isn't there is refused (#1107)" \
  "$(api_post /answer/config "$REF_SAVE" | answer_error)" REFERENCE_SOURCE_INVALID
check_eq "the refused save changed nothing (#1107)" \
  "$(api_get "/answer/config/$ANSWERS" | jfield "['rules'], d['reference_source']")" "Be brief. None"
answer_file "import json; d = json.loads(p.read_text()); d['reference_source'] = 'absent'; p.write_text(json.dumps(d))"
check "the saved settings name a reference source that isn't there" $?
check_eq "a question is refused, not answered without the source (#1107)" \
  "$(api_post /query "$ASK" | answer_error)" REFERENCE_SOURCE_INVALID
drop_collection "$ANSWERS"
answer_file "assert not p.exists()"
check "deleting the collection removes its answer settings" $?
section "Settings validation before work"
RAG_API="$API" python3 ./settings_validation.py
check "live settings validation and owned-fixture cleanup" $?
summary
