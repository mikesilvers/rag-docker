#!/usr/bin/env bash
#
# Run every verification suite against a running stack.
#
#   bash scripts/verify/all.sh              # everything (~20 min, LLM-bound)
#   RAG_SKIP_SLOW=1 bash scripts/verify/all.sh   # skip LLM work (~8 min)
#   RAG_ALLOW_RESTART=1 bash scripts/verify/all.sh  # also restart the stack
#   bash scripts/verify/all.sh 02 04        # only the named suites
#
# Before the suites it checks that the answer LLM isn't degraded (llm_sanity.py,
# #119), only when a selected suite calls the LLM and RAG_SKIP_SLOW isn't 1.
#
# Normally started by scripts/verify/stack.sh run, on the disposable verify
# project. It refuses the live rag-docker stack (#152).
#
# Exits non-zero if any check fails, so it can gate a commit or a release.
#
# These are integration tests: they need the stack up, because the defects this
# project actually produced -- a missing parser dependency, a silent 200 where a
# 422 belonged, vectors that survive a vectorizer -- are all invisible to unit
# tests of the same code.
set -uo pipefail
cd "$(dirname "$0")"
REPO_ROOT="$(cd ../.. && pwd)"
# One run at a time: the fixtures rebuilt below are shared (#95). lib.sh takes
# the lock (lock.sh) and holds the live-stack guard (#152).
. ./lib.sh
live_guard

API="${RAG_API:-http://localhost:8080/api}"
FIX="${RAG_FIXTURES:-/tmp/rag-verify-fixtures}"

code=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$API/health" 2>/dev/null)
if [ "$code" != "200" ]; then
  printf '\nNo healthy API at %s (HTTP %s).\n' "$API" "$code"
  printf 'Start the verify project first:  bash scripts/verify/stack.sh up\n\n'
  exit 2
fi

ALL=(01_infrastructure 02_ingest 03_query 04_goldstandard 05_transfer 06_ui 07_settings 15_telemetry 17_auth 18_lan 19_audit 20_offline_model 21_prepare 22_ui_ingest 23_llm_split 24_query_only 25_weaviate_upgrade 26_external_ollama)
# The suites that make real model calls (#119): the LLM pre-check below runs
# only when one of them is selected. 15_telemetry calls the model only with
# RAG_VERIFY_TELEMETRY=1, so it counts only then (#1100).
LLM_SUITES=(01_infrastructure 02_ingest 03_query 04_goldstandard 05_transfer 21_prepare 22_ui_ingest 23_llm_split 24_query_only 26_external_ollama)
[ "${RAG_VERIFY_TELEMETRY:-0}" = 1 ] && LLM_SUITES+=(15_telemetry)
if [ "$#" -gt 0 ]; then
  SUITES=()
  for want in "$@"; do
    for s in "${ALL[@]}"; do
      case "$s" in "$want"*) SUITES+=("$s") ;; esac
    done
  done
else
  SUITES=("${ALL[@]}")
fi
[ "${#SUITES[@]}" -gt 0 ] || { printf 'No suite matched: %s\n' "$*"; exit 2; }

# A degraded Ollama runner keeps /health ok while every answer is garbage, and
# then every LLM check fails for reasons unrelated to the code (#119). Ask one
# question with a known answer first, when a selected suite calls the LLM and
# LLM work isn't being skipped.
needs_llm=0
for suite in "${SUITES[@]}"; do
  for s in "${LLM_SUITES[@]}"; do
    [ "$suite" = "$s" ] && needs_llm=1
  done
done
if [ "${RAG_SKIP_SLOW:-0}" != "1" ]; then
  if [ "$needs_llm" = 1 ]; then
    if ! sanity=$(cd "$REPO_ROOT" && docker compose exec -T api python - < scripts/verify/llm_sanity.py 2>&1); then
      printf '\nThe answer LLM is not giving usable answers:\n  %s\n' "$sanity"
      if [ "${RAG_VERIFY_EXTERNAL_OLLAMA:-0}" = 1 ]; then
        # External-Ollama mode (#673): the Ollama is the host's own.
        printf 'Restart the Ollama on this host (README "External Ollama (native)") and run again.\n'
      else
        printf 'Restart it and run again:  docker compose restart ollama\n'
      fi
      printf '(with the verify environment that scripts/verify/stack.sh up prints)\n\n'
      exit 2
    fi
    printf '\n%s\n' "$sanity"
  else
    printf '\nLLM pre-check skipped: no selected suite calls the LLM.\n'
  fi
fi

printf '\nBuilding fixtures in %s\n' "$FIX"
rm -rf "$FIX"; python3 ./fixtures.py "$FIX" >/dev/null
export RAG_FIXTURES="$FIX"

started=$(python3 -c "import time;print(time.time())")
declare -a RESULTS
overall=0
for suite in "${SUITES[@]}"; do
  printf '\n──────────────────────────────────────────────────────────────\n'
  printf '  %s\n' "$suite"
  printf '──────────────────────────────────────────────────────────────\n'
  suite_started=$SECONDS
  if bash "./$suite.sh"; then
    status='ok  '
  else
    status=FAIL
    overall=1
  fi
  # Each suite's own time (#1087), as the total: minutes, then two-digit seconds.
  took=$((SECONDS - suite_started))
  RESULTS+=("$(printf '  %s  %s  (%dm%02ds)' "$status" "$suite" "$((took / 60))" "$((took % 60))")")
done
elapsed=$(python3 -c "import time;print(int(time.time()-$started))")

printf '\n══════════════════════════════════════════════════════════════\n'
printf '  Summary  (%dm%02ds)\n' "$((elapsed/60))" "$((elapsed%60))"
printf '══════════════════════════════════════════════════════════════\n'
printf '%s\n' "${RESULTS[@]}"
if [ "$overall" -eq 0 ]; then
  printf '\n  All suites passed.\n\n'
else
  printf '\n  At least one suite failed.\n\n'
fi
exit "$overall"
