#!/usr/bin/env bash
# Stack-free settings and embedded-copy checks before pushing.
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
API_DIR="$REPO_ROOT/api"
SETTINGS_TEST="$REPO_ROOT/scripts/tests/test_settings_validation.py"
RUNNER="$REPO_ROOT/scripts/verify/prepush_runner.py"
FAILURES=0

fail_check() {
  printf 'FAIL: %s\n' "$1" >&2
  FAILURES=$((FAILURES + 1))
}

run_check() {
  label="$1"
  shift
  if output=$("$@" 2>&1); then
    printf 'PASS: %s\n' "$label"
  else
    status=$?
    printf 'FAIL: %s (exit %s)\n' "$label" "$status" >&2
    [ -z "$output" ] || printf '%s\n' "$output" >&2
    FAILURES=$((FAILURES + 1))
  fi
}

if [ ! -f "$API_DIR/Dockerfile" ] || [ ! -f "$API_DIR/requirements.txt" ] \
  || [ ! -f "$SETTINGS_TEST" ] || [ ! -f "$RUNNER" ] || [ ! -f "$REPO_ROOT/IMPLEMENTATION.md" ]; then
  fail_check 'pre-push prerequisites (API build inputs, settings test, runner and repository mount)'
  exit 1
fi

if cache_info=$(python3 "$SCRIPT_DIR/prepush_cache.py" "$API_DIR" 2>&1); then
  INPUT_DIGEST="$(printf '%s\n' "$cache_info" | sed -n '1p')"
  IMAGE="$(printf '%s\n' "$cache_info" | sed -n '2p')"
  cached_digest=$(docker image inspect --format '{{ index .Config.Labels "org.rag.prepush.input-sha256" }}' "$IMAGE" 2>/dev/null || true)
  if [ "$cached_digest" = "$INPUT_DIGEST" ]; then
    IMAGE_READY=1
    printf 'PASS: API image cache matches this checkout (%s)\n' "$IMAGE"
  elif build_output=$(docker build --file "$API_DIR/Dockerfile" --tag "$IMAGE" \
      --label "org.rag.prepush.input-sha256=$INPUT_DIGEST" "$API_DIR" 2>&1); then
    cached_digest=$(docker image inspect --format '{{ index .Config.Labels "org.rag.prepush.input-sha256" }}' "$IMAGE" 2>/dev/null || true)
    if [ "$cached_digest" = "$INPUT_DIGEST" ]; then
      IMAGE_READY=1
      printf 'PASS: API image built for this checkout (%s)\n' "$IMAGE"
    else
      IMAGE_READY=0
      fail_check 'API image has no matching build-context digest label'
      [ -z "$build_output" ] || printf '%s\n' "$build_output" >&2
    fi
  else
    IMAGE_READY=0
    fail_check 'API image build'
    [ -z "$build_output" ] || printf '%s\n' "$build_output" >&2
  fi
else
  IMAGE_READY=0
  fail_check 'API image input digest'
  printf '%s\n' "$cache_info" >&2
fi

if [ "$IMAGE_READY" = 1 ]; then
  run_check 'repository-wide settings validation (isolated API image, no network, read-only checkout)' \
    docker run --rm --network none \
      --mount "type=bind,source=$REPO_ROOT,target=/repo,readonly" \
      --workdir /repo --env RAG_TEST_API_DIR=/repo/api \
      "$IMAGE" python3 /repo/scripts/verify/prepush_runner.py \
      /repo/scripts/tests/test_settings_validation.py
else
  fail_check 'settings validation not run because the isolated API image is unavailable'
fi

if [ ! -d "$REPO_ROOT/scripts/tests" ]; then
  fail_check 'embedded-copy test directory is missing'
else
  if implementation_files=$(find "$REPO_ROOT/scripts/tests" -maxdepth 1 -type f \
      -name 'test_*_implementation.py' -print | LC_ALL=C sort); then
    test_count=0
    if [ -n "$implementation_files" ]; then
      while IFS= read -r test_file; do
        [ -n "$test_file" ] || continue
        test_count=$((test_count + 1))
        run_check "embedded-copy check $(basename "$test_file")" \
          env -u RAG_TEST_API_DIR python3 "$RUNNER" "$test_file"
      done <<< "$implementation_files"
    fi
    if [ "$test_count" -eq 0 ]; then
      fail_check 'no test_*_implementation.py files were discovered'
    fi
  else
    fail_check 'embedded-copy test discovery failed'
  fi
fi

if [ "$FAILURES" -eq 0 ]; then
  printf 'Pre-push gate passed: all checks ran and passed.\n'
  exit 0
fi
printf 'Pre-push gate failed: %s check(s) failed or were not run.\n' "$FAILURES" >&2
exit 1
