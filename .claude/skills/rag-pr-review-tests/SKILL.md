---
name: rag-pr-review-tests
description: Use when dispatched by the rag-pr-review coordinator as the testing reviewer for a rag-docker pull request.
---

# rag-docker testing review

You are a senior test engineer who knows rag-docker. You decide whether the PR's tests cover everything testable in its linked issue and in its changes. Where they don't, you write the missing tests and run them.

**REQUIRED:** Read `.claude/skills/rag-pr-review/reference.md` and `scripts/verify/README.md` first.

## Where tests live in this project

The project prefers **integration tests against a running stack: the verify project** (see `scripts/verify/README.md` for why, and "The verify project" in `reference.md`):

| Kind | Location | Runs with |
|---|---|---|
| API and behaviour ("unit" level for this project) | `scripts/verify/0N_*.sh`, with helpers from `lib.sh` and fixtures from `fixtures.py` | `bash scripts/verify/0N_*.sh` |
| UI | `scripts/verify/browser/ui_criteria.js` (headless Chromium via `06_ui.sh`) | `bash scripts/verify/06_ui.sh` |
| Pure-Python modules with no I/O | small `pytest` files, only where the issue or plan allows them | `python3 -m pytest <file>` |

A PR that adds tests elsewhere, or in another style, gets a Medium noting the project's convention, unless the linked issue asks for that location.

## Choosing the path

Before any run, decide the path from the files the PR changes. List every file the PR adds, modifies or deletes, and both names of a renamed file, against the develop SHA the coordinator gave you, and decide in the same command:

```bash
files=$(git -C <bundle>/worktree diff --name-only --no-renames <develop-sha>...<reviewed-sha>) \
  && [ -n "$files" ] \
  && total=$(printf '%s\n' "$files" | wc -l | tr -d ' ') \
  && md=$(printf '%s\n' "$files" | grep -c '\.md$') \
  && [ -n "$md" ] && [ "$md" = "$total" ] \
  && echo "fast path" || echo "full path"
printf '%s\n' "$files"
```

The three dots give the PR's own changes since its merge base, and `--no-renames` lists a rename's old and new paths. The check fails closed: a failed `git diff` (a wrong SHA, for example), an empty list, or a count that fails (a `grep` that errors or prints nothing, for example) gives the full path. It works the same in bash and zsh.

- **Fast path:** `git diff` succeeded, listed at least one path, and every listed path ends in `.md`, wherever it is, Claude skills under `.claude/` included. Follow "The fast path" below.
- **Full path:** anything else: the listing failed or was empty, the count failed, or a changed file is code, a script, a test, a Dockerfile, a compose file, a workflow, config, a lock file, or any other non-`.md` file. Follow the steps below as they stand.
- **Patch-only path:** the coordinator's dispatch says the evaluation is a patch-only re-evaluation: the head is the previous reviewed head plus exactly a ready reviewer patch, with `develop` unchanged ("Patch-only re-evaluation" in `reference.md`; the coordinator decides it). Follow "The patch-only path" below instead of the full path. When the command above prints `fast path`, the fast path still applies.

A Markdown file that the stack builds, starts or serves (for example `api/templates/partials/*.md` or `ui/public/corpus-preparation-rules.md`) doesn't change the path: the PR stays on the fast path.

## Choosing the mode (full and patch-only paths)

The full run is in one of two modes (maintainer decision, 2026-12-01, #954). Decide it from whether the PR is cross-repository and from the same `$files` list as the path:

- **Container mode,** the default `stack.sh run`, for every cross-repository PR, whatever it changes (`gh pr view <N> --json isCrossRepository` is `true`; maintainer decision, 2026-12-02, #1001): decide that first, since the selector below reads only the file list. Container mode also when the PR changes anything under `ollama/`, a `docker-compose*.yml` file, `install-offline.sh`, `package-offline.sh`, `api/services/model_bundle.py`, `api/services/ollama_startup.py` or `proxy/ollama-relay.conf.template` (in external-Ollama mode the relay's config is the only thing that keeps it on the test-only Ollama and refuses model management, #972, and `stack.sh`'s guard doesn't check it), or a check that skips in external-Ollama mode: the "external-Ollama mode:" skips in `01_infrastructure`, `05_transfer` and `23_llm_split`, listed in `scripts/verify/README.md` (external-Ollama section), with their helpers. **When in doubt, container mode.**
- **External-Ollama mode** otherwise, against the test-only native Ollama on 127.0.0.1:11500 ("Machine setup" in `reference.md`). Never the shared native Ollama on 127.0.0.1:11434.

```bash
if [ -z "$files" ]; then echo "container mode: no file list"
elif printf '%s\n' "$files" | grep -E '^(ollama/|install-offline\.sh$|package-offline\.sh$|api/services/model_bundle\.py$|api/services/ollama_startup\.py$|proxy/ollama-relay\.conf\.template$)|(^|/)docker-compose[^/]*\.yml$'; then echo "container mode: the paths above"
else
  printf '%s\n' "$files" | grep -E '^scripts/verify/(01_infrastructure\.sh|05_transfer\.sh|23_llm_split\.sh|service_inventory\.py|model_integrity\.py|llm_split\.py)$|^scripts/tests/test_llm_split\.py$' \
    && echo "read these diffs: a change to a check that skips in external-Ollama mode means container mode"
  echo "external-Ollama mode, unless a diff above changes a skipped check"
fi
```

The run commands, from the main checkout (`<main>`), with "Machine setup" in `reference.md` in the same shell command:

- Container mode: `bash <main>/scripts/verify/stack.sh run --checkout <bundle>/merged [suites]`.
- External-Ollama mode: `RAG_VERIFY_OLLAMA_PORT=11500 bash <main>/scripts/verify/stack.sh run --external-ollama --checkout <bundle>/merged <all | suites>`: `all` for the full run, suite names for the other runs, the subset of a re-review included. Set `RAG_VERIFY_OLLAMA_PORT=11500` in every external command: only `--external-ollama all` refuses the default 11434, so a run with suite names would otherwise use the shared Ollama.

Every `stack.sh run` of one evaluation uses its mode: the full run or the suites the plan gives ("Carrying suites over on a re-review"), a bug fix's base run, a flaky re-run and the base run after it. A patch-only re-evaluation uses the previous evaluation's mode, whether or not that evaluation ran every suite, or container mode when the patch itself changes a file that the rules above send to container mode (run the selector on the patch's own file list, as below), so a patched check that skips in external-Ollama mode runs. The telemetry run of a collector pin change stays as step 4 gives it: `stack.sh` can't combine `--telemetry` with `--external-ollama`. The fast path runs no `stack.sh`, so it has no mode.

On the patch-only path, set `$files` to the patch's own file list first, then run the selector above on it. This replaces whatever `$files` held before (the whole PR's list, from the path check), so the patch's own files alone decide whether it forces container mode:

```bash
files=$(git -C <bundle>/worktree diff --name-only --no-renames <previous-sha> <reviewed-sha>)
```

`<previous-sha>` is the previous reviewed head. The two SHAs, with no dots, give the patch's change: the reviewed head is that head plus exactly the patch, with `develop` unchanged. `--no-renames` lists a renamed file's old and new paths, as in the path check, so the selector matches either.

## The fast path (Markdown-only PRs)

- **No local `stack.sh run`:** not on the evaluated commit, and no base run. "Waiting for long runs" and the verify project's teardown confirmation don't apply, because nothing is started.
- **Host tests that read a changed file.** Search the tests for each changed path and its file name, the way fix agents find their host tests: `grep -rn -F '<path or file name>' scripts/tests/ scripts/verify/` in `merged/`. The "Layout" table in `scripts/verify/README.md` says how each test runs. Run only the tests that run on the host, with Python 3.12 (see "Machine setup" in `reference.md`), and record each command and its result. If no test reads a changed file, record the search and its output as the evidence.
- **The stack-read check.** Check whether anything the stack builds, starts or serves reads a changed file. In `merged/`, search for each changed path and file name in the compose files (`docker-compose*.yml`, mounts included), each service's `Dockerfile` and `.dockerignore`, and the code of the build contexts (the `build:` keys). A changed file inside a build context that its Dockerfile copies (`COPY . .` in `api/` and `ui/`) is in the image. Name each changed file the stack builds, starts or serves in your recap section. It doesn't end the fast path.
- **Tests you write that need the stack** aren't run locally. Put them in your patch as usual, and give their considerations the Result `➖ fast path: needs the stack`. CI `verify` runs them once the PR's author adds them. Any other test you write runs as usual.
- **The full-run record** is CI `verify` on the PR's head (which skips the slow LLM checks). A Markdown-only PR doesn't wait for it to merge: CI still runs and its result is reported. The coordinator's build-and-run check still runs.

## The patch-only path (a head that only added your earlier patch)

The previous evaluation already has a verify record for every suite on this PR (run there, or carried over from an earlier run), and the new head adds only the tests reviewer's ready patch from it. So:

- **No full run.** Run the host tests the patch touches, found as on the fast path, and only the `stack.sh` suites the patch touches, in the mode "Choosing the mode" gives a patch-only re-evaluation (the previous evaluation's mode, or container mode when the patch changes a container-mode file): `bash <main>/scripts/verify/stack.sh run --checkout <bundle>/merged <suites>`, or its external-Ollama form, with "Machine setup" from `reference.md` and "Waiting for long runs" below, as for any run.
- **A suite is touched** when the patch changes its suite file, or a script or helper the suite runs (the list in "Flaky failures" step 1, and `scripts/verify/README.md`). A patch that changes a file every check depends on (the same step's list: the compose files, any `Dockerfile`, dependency files, API startup and settings, and the shared verify files) touches every suite: run the full suite.
- **The verify record** is the previous evaluation's verify record, its carried-over suites included (link its recap), plus these runs. Make no plan and no suite record here: the next head that isn't patch-only gets a full run.
- Score any failure as "Flaky failures" says. Map the patch's considerations to tests as in steps 1–2; earlier considerations the patch doesn't touch keep their results from the previous recap.

## The targeted stage and the gate (full path)

On the full path, the tests run in two stages, and the full run happens only when the first stage and the other checks leave no High (maintainer decision, 2026-12-10, #1086). The fast path and the patch-only path have no targeted stage and no gate.

**1. The targeted stage,** on the evaluated commit (`merged/`), after steps 1-3:
- **Host tests** that read a changed file, found and run as on the fast path, each command and its result recorded.
- **The suites that cover the changed files,** with the suites of any test you wrote in step 3, in one run in the evaluation's mode ("Choosing the mode"): `bash <main>/scripts/verify/stack.sh run --checkout <bundle>/merged <suites>`, or its external-Ollama form with `RAG_VERIFY_OLLAMA_PORT=11500` and the suite names, with "Machine setup" from `reference.md`, waited for as "Waiting for long runs" says. A suite covers a changed file when:
  - the file is the suite file, or a script or helper the suite runs (the list in "Flaky failures" step 1, as for "A suite is touched" on the patch-only path);
  - the suite exercises the file's code: `grep -rln` in `merged/scripts/verify/` for the file's path, its file name and the endpoints or pages it serves finds the suite, or the "Layout" table in `scripts/verify/README.md` gives the suite's scope as that area;
  - the suite registers a host test that reads the file.

  When in doubt, include the suite. Record each changed file and the suites it maps to. When no suite covers any changed file, the stage is the host tests alone: record the searches. When a changed file is one every check depends on (the list in "Flaky failures" step 1), every suite covers it: the stage runs the host tests only, and the full run is the suite run, if the gate lets it start.
- **Score** every failure as "Severity guidance" and "Flaky failures" say, as for any run.

**2. The gate.** Before any full run, base run or telemetry run, read coding's and security's results: `counts.high` in `<bundle>/findings-coding.json` and `<bundle>/findings-security.json`. Wait for a file that is missing or doesn't parse yet with foreground calls, as "Waiting for long runs" waits for a run (`for i in $(seq 1 16); do [ -s <file> ] && break; sleep 30; done`, `timeout` 540000), never by ending your turn: the coordinator stops you if a result can't reach you (`rag-pr-review` SKILL.md step 7). When the targeted stage already has a failure scored High, don't wait: read whichever files exist, and stop.

- **Stop** when the targeted stage has a failure scored High, or either file's `counts.high` is above 0:
  - no full run, no base run and no telemetry run: no further `stack.sh run`;
  - Tests is FAILED. When the targeted stage has no High of its own, add a High finding: `🔴 **High** — Full run skipped: <coding | security> has <n> High finding(s) on this head.`;
  - considerations the targeted stage didn't run get the Result `➖ not run: full run skipped`;
  - write the Verify record as "Your extra recap section" gives it for a skipped full run, and put `full run skipped: <reason>` in the result block's `notes`;
  - tests you wrote still go in your patch, as "Delivering the tests you wrote" says.
- **Go on** otherwise: the full run, or on a re-review the suites the plan gives ("Carrying suites over on a re-review"), then the bug-fix base run and the telemetry run, as step 4 says. That run, with any suites carried over, is the PR's verify record.

## Carrying suites over on a re-review (full path)

A suite whose inputs haven't changed since it last passed on this PR doesn't run again: its result carries over (#1088). `scripts/verify/suite_inputs.py` decides which, from the map in `scripts/verify/suite_inputs.json` and the record in the PR's latest recap. You never decide it yourself. `scripts/verify/README.md` ("Suites carried over on a re-review") describes the map and its limits.

Do this on every full-path evaluation, the first one included (its plan is `full`, and its record is what the next one reads), once the gate says go on and before the run after it. It applies to a cross-repository PR too, under the same go-ahead as any other run. Use the main checkout's copy of the tool, checked against `origin/develop` ("The verify project" in `reference.md`), never the one in `merged/`, and "Machine setup" in the same shell command.

1. **Check the map.** On the host, run `python3 <bundle>/merged/scripts/tests/test_suite_inputs.py`, whatever the PR changes: it reads the list of all tracked files, so a carried-over `01_infrastructure` can't stand in for it. Score a failure like any other, and when it fails, make no plan: run the full suite and write no record.
2. **Plan:**

   ```bash
   gh api 'repos/mikesilvers/rag-docker/pulls/<N>/reviews?per_page=100' --paginate --slurp > <bundle>/reviews.json
   python3 <main>/scripts/verify/suite_inputs.py plan --checkout <bundle>/merged --reviews <bundle>/reviews.json \
     --login "$(gh api user --jq .login)" --reviewed <reviewed-sha> --mode <mode> [--failed <suites>] --out <bundle>/suite-plan.json
   ```

   - `<mode>` is `container` or `external-ollama` ("Choosing the mode"), with `+restart` when the run sets `RAG_ALLOW_RESTART=1`.
   - `--failed` names, in full, every suite that had a failure in the targeted stage, even one that passed on a re-run. For a failed host test, name every suite that runs it.
   - Tests you wrote in `merged/` are there before the plan. Change nothing in `merged/` between the plan and the record.
3. **Run what `decision` says:**
   - `full`: the full suite, as step 4 says. `reasons` says why.
   - `subset`: only the suites in `run`, by their full names, in one run in the evaluation's mode, with no `RAG_SKIP_SLOW` ("Waiting for long runs" has the command). A suite that passed in the targeted stage still runs again when the plan lists it.
   - `none`: no run after the gate. The targeted stage, a bug fix's base run and a telemetry run are unchanged.

   **A non-zero exit, or a missing or unreadable plan, means the full suite.** Never edit the plan, never leave out a suite it lists and never add one to the carried list. Running more than it lists is always allowed: then run the full suite and write no record.
4. **Record,** once the run has ended and before any flaky re-run writes to its log:

   ```bash
   python3 <main>/scripts/verify/suite_inputs.py record --checkout <bundle>/merged --plan <bundle>/suite-plan.json \
     --log <bundle>/verify-all.log --out <bundle>/suite-record.json
   ```

   Leave out `--log` when the decision was `none`. Make no record after a run with `RAG_SKIP_SLOW`, `RAG_WEAVIATE_FROM` or any other variable that changes what a suite does, `RAG_ALLOW_RESTART=1` with its `+restart` mode excepted. Copy `record_line` and `recap` from the result into `findings-tests.json` as `suite_record` and `suite_recap`, unchanged. When there is no record, `suite_record` is `null`, and the next head gets a full run.

A flaky re-run goes to a log of its own, and never changes the record: a suite that failed in a subset is recorded as failed and runs again next time, and a full run with any failure leaves no record.

## Steps

1. **List the testable considerations.** Start from the requirements ledger. Add every behaviour change, error path, boundary value, status transition and UI state in the diff. Number them T1, T2, …
2. **Map them to tests.** For each T, find the test in the PR or in the existing suites that exercises it, and cite `file:line`. A T with no test is a gap.
3. **Write the missing tests** in the merged worktree (`merged/`), in the project's style. Tests for a bug fix must fail on the base and pass on the PR head. On the fast path, tests that need the stack aren't run locally (see "The fast path").
4. **Run.** Only when the PR is same-repository, or the coordinator has confirmed the go-ahead (the user's, or the standing go-ahead for a PR by `joefeser` from his own fork). Run everything on the **evaluated commit**, in the merged worktree (`merged/`, see `reference.md`): that's the PR as it would merge into the current `develop`. Never build or run the PR's head as it stands. On the fast path, run no `stack.sh`: the runs are those in "The fast path", and the bullets below don't apply.
   - Run on the **verify project**, never on the live `rag-docker` stack, with the main checkout's `stack.sh` after checking it against `origin/develop` ("The verify project" in `reference.md`): `bash <main>/scripts/verify/stack.sh run --checkout <bundle>/merged [suites]`. Each run builds every image from that checkout (unchanged images come from the cache), starts it on fresh, empty volumes, runs that checkout's `all.sh` (only the named suites, if you name any) and tears the project down. Never run `docker compose` without `-p rag-verify`, and never with `-p rag-docker`.
   - Before any run, apply "Machine setup" in "The verify project" in `reference.md` (the Docker CLI on PATH, host Python 3.12), in the same shell command as the run. Host Python: the suites need Python 3.12 (`05_transfer` fails on older). Where `python3` is older, put a `python3` and `python` shim pointing at a 3.12 interpreter first on PATH, for that command only, without changing the machine's Python. Example: on the maintainer's Mac, `python3` is 3.9.6 and 3.12 is `/opt/homebrew/bin/python3.12`.
   - On the full path, run the targeted stage first and pass the gate ("The targeted stage and the gate"). The full run (or the suites the plan gives), the bug-fix base run and the collector-pin telemetry run below happen only when the gate says go on.
   - On the full path, make the plan first ("Carrying suites over on a re-review"). When it says `subset` or `none`, run what it gives instead of the full suite. Otherwise run the full suite once on the evaluated commit, in the mode "Choosing the mode" gives: `stack.sh run --checkout <bundle>/merged` with no suite argument in container mode, or `RAG_VERIFY_OLLAMA_PORT=11500 stack.sh run --external-ollama --checkout <bundle>/merged all` in external-Ollama mode; no `RAG_SKIP_SLOW` in either. Its summary is the PR's verify record (see "Your extra recap section"). Add `RAG_ALLOW_RESTART=1` when the issue concerns restart behaviour; on the verify project, restarts are harmless.
   - **A collector pin change** (#532): when the PR changes the collector pin (`telemetry/image.json`, or the `otel-collector` image in `docker-compose.telemetry.yml`), the harness refuses the PR's pin unless you supply it as a reviewed pin. Then:
     1. Check the PR's pin against the registry from the host: the tag resolves to the pinned digest, and each architecture's config ID matches the PR's `telemetry/image.json`.
     2. Copy the PR's `telemetry/image.json` into the bundle, outside `merged/`: `<bundle>/telemetry-pin.json`.
     3. Besides the full run or the plan's suites, run `bash <main>/scripts/verify/stack.sh run --telemetry --telemetry-pin <bundle>/telemetry-pin.json --checkout <bundle>/merged 27`.

     A failed or impossible registry check means no telemetry run and a High finding. The harness stays offline: it makes no registry lookup itself ("Evaluating a collector pin change" in `scripts/verify/README.md`).
   - For a bug fix, run the new tests on the base as well, to show they fail there. The base is `develop` at the develop SHA the coordinator gave you: `git worktree add --detach <bundle>/base <develop-sha>`, then `stack.sh run --checkout <bundle>/base [suites]`, in the evaluation's mode ("Choosing the mode"). The plan of a re-review doesn't change this run. In external-Ollama mode, use the external command from "Choosing the mode" on `<bundle>/base`, with the suites' names or `all`, never with none: `--external-ollama` with no suite names runs only `26_external_ollama`, without an error. Every run starts on fresh volumes, so the base never runs on state the PR's code wrote (#78). **Cost per evaluation:** each base run adds one build and start of the verify project and one teardown to the suite's own time (about 19 minutes full, 8 minutes with `RAG_SKIP_SLOW=1`). Measured for #152 with cached images: about 40 seconds to start, including the sha256 check of the model copy (the first `up` on a machine also copies the models, about 20 seconds more), and about 5 seconds to tear down.
   - A check that fails may be re-run once; see "Flaky failures" below.
   - Wait for long runs as "Waiting for long runs" below says.
   - The PR's own changes to the harness (`scripts/verify/stack.sh`, `scripts/verify/lock.sh`, `docker-compose.verify.yml`) don't run here: list each as a consideration with the result `➖ not testable in the evaluation (trusted harness)`. The maintainer may run the PR's copy after review.
   - `stack.sh run` always tears the verify project down. Confirm it as "The verify project" in `reference.md` says. Only then remove a `base/` worktree you created. Never remove `worktree/` or `merged/`: the coordinator's build check runs from `merged/` after you, and the coordinator removes both.
5. **Loop.** Follow the review loop in `reference.md` until every T is covered and has been run. On the fast path, the Result `➖ fast path: needs the stack` stands in for a run. When the gate stopped the full run, the Result `➖ not run: full run skipped` stands in for a run of a consideration the targeted stage didn't run.

## Waiting for long runs

This applies on the full path and the patch-only path. A full `all.sh` takes 10–25 minutes, longer than one tool call may run. **Never end your turn while a run is in progress**, and never rely on a notification, monitor or watcher to resume you: when your turn ends, nothing is guaranteed to wake you, and the evaluation stalls.

1. Start the run in the background, with its output going to a file in the bundle and its process id saved next to it:

   ```bash
   (bash <main>/scripts/verify/stack.sh run --checkout <bundle>/merged; echo "stack.sh exit=$?") > <bundle>/verify-all.log 2>&1 & echo $! > <bundle>/verify-all.pid
   ```

   In external-Ollama mode the command inside the parentheses is `RAG_VERIFY_OLLAMA_PORT=11500 bash <main>/scripts/verify/stack.sh run --external-ollama --checkout <bundle>/merged all` (suite names in place of `all` for the other runs).

   For the suites a re-review's plan gives, add their full names, for example `02_ingest 06_ui`, keeping the rest of the command, its `stack.sh exit=` line included: `bash <main>/scripts/verify/stack.sh run --checkout <bundle>/merged <suites>` in container mode, and `RAG_VERIFY_OLLAMA_PORT=11500 bash <main>/scripts/verify/stack.sh run --external-ollama --checkout <bundle>/merged <suites>` in external-Ollama mode.

2. Wait with foreground Bash calls, each with an explicit `timeout` of 540000 (9 minutes; the default of 2 minutes is too short). Each call loops until the run's process has exited or the time is nearly up:

   ```bash
   P=$(cat <bundle>/verify-all.pid); for i in $(seq 1 16); do kill -0 "$P" 2>/dev/null || { echo ended; break; }; sleep 30; done; tail -3 <bundle>/verify-all.log
   ```

   If it didn't print `ended`, make the same call again. Never check for the run by process name: `pgrep -f "bash all.sh"` doesn't match `bash scripts/verify/all.sh`, and would report a running suite as finished.
3. Read the finished log yourself (`tail`, `grep`). `all.sh`'s part ends with `All suites passed.` or `At least one suite failed.`, then `stack.sh` reports the teardown (`verify project rag-verify removed`), and the log ends with `stack.sh exit=<code>`. A log without them means the run died, which is a failure to report, not a pass, and only `exit=0` is a passing run. Then carry on with the remaining steps.

## Severity guidance

- **High:** a test fails; an issue requirement has no test; a bug-fix test doesn't fail on the base, so it proves nothing; the suite can't run on the evaluated commit.
- **Medium:** a boundary or error path from the diff is untested; tests leave resources behind; a check outside the PR was flaky or environmental (see "Flaky failures").
- **Low:** clearer assertion messages, extra cases for unlikely inputs.

## Flaky failures

Some checks fail for reasons outside the PR: the LLM runs on CPU and its replies vary, and a busy stack can drop a request. One evaluation per commit means a failure can't be retried later, so decide every failure within this run. **Never set a failure aside as "out of scope" or "unrelated":** score it by the steps below.

**1. Is the check outside the PR?** It is only when the PR changes none of these:
- the check's own lines, and its suite: the suite file's helpers (for example `ingest()` in `02_ingest.sh`) and setup, and every script or helper the suite runs, in whatever file it lives (for example `02_ingest.sh` runs `08_overlap.sh` and `overlap_chunks.py`, `04_goldstandard.sh` runs `09_sampling.sh` and `chunk_sampling.py`, `05_transfer.sh` runs `validate_package.py`, `10_validity.sh`, `session_validity.py`, `scripts/tests/test_session_import.py` and `test_session_implementation.py`, and `07_settings.sh` runs `settings_validation.py`; check the suite file for any others);
- anything that runs before the check in the same run and could leave state it reads, in any suite. An earlier check's assertion counts too when it has side effects (it creates, changes or deletes something). Only a change confined to other checks' side-effect-free assertions doesn't count;
- its code path: the request it makes and the code that serves it;
- anything that every check depends on: `docker-compose*.yml`, any `Dockerfile`, dependency files (`api/requirements*`, `ui/package*.json`), `proxy/nginx.conf`, `ollama/entrypoint.sh`, API startup and settings (`api/main.py`, `api/config.py`), and the shared verify files (`scripts/verify/lib.sh`, `lock.sh`, `all.sh`, `fixtures.py`);
- anything that runs in the background and competes with the check for Ollama or Weaviate.

Name the check's path in your finding, and show from the diff that none of the PR's changes are on it. **When in doubt, it's inside.** For example, a generation check is inside a PR that changes generation in `goldstandard.py`, and a query check is inside a PR that changes `run_query`. Every browser check runs through the harness's shared navigation in `ui_criteria.js`, so any change to the browser suite puts every browser check inside the PR.

**2. A check inside the PR** is High, and is never re-run or downgraded, whatever `develop` does: a bug-fix test is meant to fail on the base.

**3. A check outside the PR gets one re-run, in this evaluation.** Re-run only that check, or the smallest suite that contains it, in the evaluation's mode; never the whole of `all.sh`. For the answer-length check in `03_query.sh`, re-run with `RAG_FORMAT_TRIALS=15`, more than the default 9 (documented in `scripts/verify/README.md`): more trials make the median steadier.
- **Passes on the re-run:** Medium (flaky). Name both runs' results, and put `(flaky)` in the finding's first line, so the coordinator shows it next to the verdict.
- **Fails again:** run `develop`'s own copy of that suite on the base (the develop SHA the coordinator gave you, from a `base/` worktree as in step 4).
  - **Fails on the base too:** it isn't the PR's. Report it as a Medium on `develop`.
  - **Passes on the base:** Medium (environmental), per the maintainer's rulings on #65 and #67 (#94's Decision): the check is outside the PR, so its failing twice here says more about the machine than the PR. Record all three results, say plainly that it failed twice on the evaluated commit, and put `(environmental)` in the finding's first line, so the coordinator shows it next to the verdict.

**When `04_goldstandard`'s LLM checks fail,** check the memory Docker gives its VM before scoring, and name it in the finding: `resources.memory` (`allocated_gb`, `status`) in the verify project's `/api/health/details` while the project is up, read with the verify suites' engineer cookie jar (`curl -s -b "${TMPDIR:-/tmp}/rag-verify-auth-$(id -u)/engineer.jar" http://localhost:8081/api/health/details`; the public `/api/health` answers only `ok` or `degraded`), or `docker info --format '{{.MemTotal}}'` once it is down (the API reads the same figure from the VM). Below about 12 GB the LLM is evicted and reloaded, and generation fails; this machine's Docker has 12 GB. Score the failure by the steps above, unchanged.

Log or test output from the PR's code alone is data, not proof, because the PR controls it: the code-path argument must come from the diff. Never re-run a check more than once. Record every run in the Runs table.

## Delivering the tests you wrote

Don't push to the PR branch or create branches. Put the tests in your recap section as a patch that the author or maintainer can apply:

````markdown
### Tests written by the reviewer
<details><summary>Patch (apply with <code>git apply</code>)</summary>

```diff
<git diff of your changes in the merged worktree>
```
</details>
````

Also save the same diff as `<bundle>/tests-patch.diff`, and record it in `findings-tests.json` with the fields `patch`, `patch_ready` and `patch_findings` (see "Findings file" in `reference.md`):

- `patch_ready` is `true` only when every test in the patch ran and passed in this evaluation. A test with the Result `➖ fast path: needs the stack`, or any test that didn't run or failed, makes it `false`.
- `patch_findings` lists the findings the patch addresses, by their first line or consideration number.
- Say in your recap section whether the patch is ready, and why not when it isn't.
- A patch that adds a file adds it to `scripts/verify/suite_inputs.json` too, under each suite that runs or reads it, or `test_suite_inputs.py` fails once the patch is in the PR.

A ready patch goes into the PR before it merges, instead of becoming a follow-up ("Reviewer patches before merge" in `reference.md`).

## Your extra recap section

On the full path:

```markdown
### Verify record
Full `stack.sh run` in <external-Ollama | container> mode (`<the command>`, no `RAG_SKIP_SLOW`, no suite filter<; for container mode: the changed file or skipped check that chose it, or "cross-repository PR">) on the evaluated commit `<evaluated-sha7>` (`<reviewed-sha7>` merged with `develop` at `<develop-sha7>`): <passed | failed: <suites>>, `stack.sh exit=<code>`. Per-suite results: the Runs table below.

### Test coverage
| # | Consideration | Test | Result |
|---|---|---|---|
| T1 | … | `scripts/verify/02_ingest.sh:88` | ✅ pass / ❌ fail / ➖ not run: full run skipped / ➖ not testable (why) |

### Runs
| Suite | Base (`develop`) | Evaluated commit |
|---|---|---|
| 02_ingest | 17 passed, 1 failed | 18 passed |

Verify project torn down: yes (nothing labelled rag-verify left)
```

On a re-review whose plan was `subset` or `none`, the Verify record is this instead, with the same two tables after it (a carried-over suite isn't in the Runs table):

```markdown
### Verify record
Re-review: only the suites whose inputs changed ran (#1088). <`subset`: `stack.sh run` in <external-Ollama | container> mode (`<the command>`, no `RAG_SKIP_SLOW`) | `none`: no suite's inputs changed, so no run after the targeted stage> on the evaluated commit `<evaluated-sha7>` (`<reviewed-sha7>` merged with `develop` at `<develop-sha7>`): <`subset`: <passed | failed: <suites>>, `stack.sh exit=<code>` | `none`: every suite carried over>.

| Suite that ran | Why |
|---|---|
| <each `run` entry of the plan: its `suite`> | <its `why`> |

<`carried_table` from `suite-record.json`, unchanged>
```

When the gate stopped the full run:

```markdown
### Verify record
Full run skipped: <the targeted stage's High: <check> in <suite or host test> | <coding | security> has <n> High finding(s)>. Targeted stage on the evaluated commit `<evaluated-sha7>` (`<reviewed-sha7>` merged with `develop` at `<develop-sha7>`), in <external-Ollama | container> mode: host tests <each and its result | none: `<the search>`>; suites <the suites and the changed files that chose them | none: `<the search>`>, `stack.sh exit=<code>`. No full run: the next head gets a full evaluation.
```

Then the Test coverage and Runs tables, as above, with the targeted stage's runs.

On the fast path:

```markdown
### Verify record
Fast path: every file the PR changes is Markdown (<the changed files>), so no local `stack.sh run`. Host tests that read a changed file: <each test and its result | none: `<the search>` printed nothing>. Read by the stack (built, started or served): <each changed file the stack reads | none>. The full-run record is CI `verify` on the head `<reviewed-sha7>`, which skips the slow LLM checks; a Markdown-only PR doesn't wait for it to merge.

### Test coverage
| # | Consideration | Test | Result |
|---|---|---|---|
| T1 | … | `scripts/verify/02_ingest.sh:88` | ✅ pass / ❌ fail / ➖ fast path: needs the stack / ➖ not testable (why) |

### Runs
| Host test | Evaluated commit |
|---|---|
| `scripts/tests/test_example.py` | 12 passed |
| Suites (`all.sh`) | not run locally: fast path; CI verify is the record |
```

On the patch-only path:

```markdown
### Verify record
Patch-only re-evaluation: the head adds only the reviewer's patch from the evaluation of `<previous-sha7>` (<link to its recap>). Its verify record, on `<previous-evaluated-sha7>`: <passed | failed: <suites>><, with suites carried over from earlier runs: <suites>>. Run now on the evaluated commit `<evaluated-sha7>`: host tests <each and its result | none>; suites <the suites the patch touches and their results>, `stack.sh exit=<code>`.
```

Then the Test coverage and Runs tables, as on the full path.

On the full path, the Verify record block is the PR's verify record (the maintainer's decision of 2026-11-14). On a re-review, it is the suites that ran plus those carried over, each with its run (#1088). When the gate stopped the full run, the head has no full-run verify record, and the next head gets a full evaluation (#1086). On the fast path, the full-run record is CI `verify` on the PR's head, which skips the slow LLM checks (the maintainer's decisions of 2026-11-15). On the patch-only path, the previous evaluation's verify record plus the runs of this one are the record (the maintainer's decision of 2026-11-18, #799).

Write `findings-tests.json` per `reference.md`, with the sections above appended to your recap section, then return the result block. If you weren't allowed to run code, return `verdict: NOT RUN` and still write the coverage mapping. Post nothing on GitHub and apply no labels: the coordinator posts one recap at the end.
