# How a release is worked

This page describes how rag-docker's releases are worked: where work comes from, how it is planned, what runs in parallel, how each step is marked, and how a pull request is evaluated and merged. It is written for every agent that works on the repository, and for Joe's bots, which read Jira project RD.

It describes the rules and doesn't change them. Each rule names the file that holds it. Those files are the rules; this page is a map of them.

| Short name | File |
| --- | --- |
| `CLAUDE.md` | [CLAUDE.md](../CLAUDE.md) |
| `AGENTS.md` | [AGENTS.md](../AGENTS.md) |
| `rag-jira` | [SKILL.md](../.claude/skills/rag-jira/SKILL.md), [reference.md](../.claude/skills/rag-jira/reference.md) |
| `rag-release-plan` | [SKILL.md](../.claude/skills/rag-release-plan/SKILL.md), [reference.md](../.claude/skills/rag-release-plan/reference.md) |
| `rag-fix` | [SKILL.md](../.claude/skills/rag-fix/SKILL.md), [reference.md](../.claude/skills/rag-fix/reference.md) |
| `rag-pr-review` | [SKILL.md](../.claude/skills/rag-pr-review/SKILL.md), [reference.md](../.claude/skills/rag-pr-review/reference.md) |
| `rag-pr-review-tests` | [SKILL.md](../.claude/skills/rag-pr-review-tests/SKILL.md) |
| work-repo README | the README of the private repository `mikesilvers/rag-docker-work` |

## The flow at a glance

```mermaid
flowchart TD
    A[GitHub issue] --> B[RD ticket under a release epic<br/>To Do]
    B --> C[Release plan: lanes and links]
    C --> D[Fix agent takes the ticket<br/>In Progress]
    D --> E[Three dev-docs, then code]
    E --> F[PR opens<br/>In Review]
    E -. open-PR limit reached .-> P[Branch prepared, no PR<br/>In Progress]
    P -. slot frees: merge develop .-> F
    F --> G[rag-pr-review evaluation]
    G -. ready reviewer patch .-> R[Fix agent applies it<br/>new head]
    R -. patch-only re-evaluation .-> G
    G --> H{READY TO MERGE?}
    H -- yes --> I[Merge into develop]
    I --> J[Done, GitHub issue closed]
    J --> K["Follow-ups from #N issue<br/>for Medium and Low findings<br/>with no ready patch"]
    D -. question .-> M[Needs Mike]
    M -. answer relayed .-> D
```

## 1. Where work comes from

- **GitHub issues are intake. Jira project RD is the source of truth** for releases and work: status, owner (the assignee) and Q&A. Code, PRs and reviews stay on GitHub. (`CLAUDE.md`, `rag-jira`)
- **Each issue is triaged into one RD ticket.** Search Jira first, by the `gh-<N>` label and by text, so no duplicate is made. The ticket's summary ends `(rag-docker #N)`, and its description starts with a `GitHub:` line and a `GitHub labels:` line. (`CLAUDE.md`, `rag-jira` reference.md "Ticket format")
- **A release is an epic and a Fix Version.** The release epic is the theme: its lane table, gate and decisions. The Fix Version (a Jira Release) says when the ticket ships. (`rag-jira` reference.md "Releases")
- **Four fields agree:** the Fix Version, the parent epic, the Jira label `release-v<x.y.z>` and the GitHub label `release: v<x.y.z>`. Moving a ticket to another release changes all four together. (`rag-jira` reference.md "Four things in step", "Moving a ticket to another release")
- **Workflow tickets** with no release go under RD-6. (`CLAUDE.md`, `rag-jira`)
- **New issues we open:** an urgent bug gets the current release's label, and so does a "Follow-ups from #N" issue for a merged PR by `mikesilvers`, not from a fork, in a triaged release (see "Who may merge"), without asking. Anything else gets no release label, and the maintainer is asked which release. Never add `Triage` to an issue we open: it means someone else opened it, and it blocks `rag-pr-review`. (`CLAUDE.md`, `rag-jira` reference.md "New GitHub issues")

## 2. Planning a release

Before a release's work starts, `rag-release-plan` runs on its epic (`/rag-release-plan <epic key>`). (`CLAUDE.md` "Planning a release", `rag-release-plan`)

- **Phase 1 is read-only.** It lists the epic's items, reads each GitHub source in full, checks housekeeping, status, fit and dependencies, groups the lanes, and writes a report. The report is reviewed until two consecutive reviews make no changes, with at most 5 reviews. Then the maintainer answers its decisions, one question at a time. Nothing in Jira or GitHub changes before his approval.
- **Phase 2 applies only what was approved:** the decisions recorded as Q/A comments, moves and housekeeping, closes, folds and splits, lane labels and links, the epic's Lanes section, and the report attached to the epic.
- **After the release ships,** its Jira version is marked released only on the maintainer's go-ahead, with the ship date he gives, after he has said where each unfinished ticket goes.

## 3. Parallel and serial work

All of this is in `rag-release-plan` (SKILL.md steps 7 and 14; reference.md "Lanes and links" and "The epic's Lanes section").

- **Lanes.** A lane is a set of tickets that change the same files. Lanes are grouped by the files the tickets actually change, not by theme. Tickets that share no file go in separate lanes, or are marked independent inside a lane, so they can be worked in parallel.
- **PR groups.** The tickets that ship together as one branch and one PR. By default, each lane's tickets are one group, in lane order. A large or risky ticket (a feature, a security fix, a data-migration change) gets its own PR. A group whose changes are all Markdown is Markdown-only: it takes the fast path and doesn't count against the limit on open PRs. The lead ticket comes first, and the tickets are done in Blocks order. A ticket added mid-release joins its lane's open group only while none of that group's dev-docs has passed its review loop, otherwise the lane's next group.
- **Lane labels** are `lane-<x>-<name>`: a letter and a short name, for example `lane-a-deps`. Every ticket that stays in the release gets one. Filter a lane with `labels = lane-x-...`.
- **Order inside a lane.** In the Order column of the lane table, `→` means "then", `·` separates independent chains, and `+` joins tickets done together.
- **Blocks** links mark a whole ticket that waits. In `createJiraIssueLink`, `inwardIssue` is the blocker and `outwardIssue` is the blocked ticket. (`rag-jira` reference.md "Links and lanes")
- **Relates** links mark a ticket where only part waits. The waiting ticket gets a comment saying which part waits, and for what.
- **Same-file conflicts with no ordering need get no link.** Two tickets may touch the same file with no ordering need. Whichever PR lands second merges the current `develop` into its branch and resolves the conflict (never rebase or force-push). These conflicts are listed in the epic's Lanes section.
- **The longest chain** and **the start-now list** are in the epic's Lanes section too.

### Example: v1.3.0 (RD-1)

The lane table in RD-1's description, as it stood on 2026-11-16:

| Lane (label) | Order | Waits on other lanes |
| --- | --- | --- |
| A `lane-a-deps` | RD-175 · RD-48 (guard fix) → RD-158 · RD-108 · RD-46 · RD-17 · RD-51 | RD-48's UI-dependency test: after RD-157 |
| B `lane-b-ui-toolchain` | RD-156 → RD-157 + RD-159 (Tailwind 4 and Vite 8, together) | none |
| C `lane-c-auth` | RD-11 → RD-88 → RD-117 | RD-117's UI: after B |
| D `lane-d-access` | RD-13 + RD-14 → RD-116 | RD-13's confirm step and RD-116's UI: after B |
| E `lane-e-lan-export` | RD-15 · RD-12 · RD-145 | RD-145: after RD-116 (D); its UI after B |
| F `lane-f-query-only` | RD-139 → RD-138 | RD-138: after RD-145 (E); its UI after B |

Start now: RD-175 first, then RD-48, RD-108, RD-46, RD-17, RD-51 · RD-156 · RD-11 · RD-13, RD-14 · RD-15, RD-12 · RD-139.

Longest chain: RD-13/RD-14 → RD-116 → RD-145 → RD-138.

Reading two rows:

- **Lane B:** RD-156 comes first. Then RD-157 and RD-159 are done together (`+`): the Tailwind 4 and Vite 8 upgrades.
- **Lane A:** RD-175 is a chain of its own (`·`). RD-48 comes before RD-158 (`→`). RD-108, RD-46, RD-17 and RD-51 are independent chains (`·`). Only one part of RD-48, its UI-dependency test, waits on RD-157 in lane B: a partial wait, which is what a Relates link marks.

## 4. Limits on parallelism

- **One agent per lane.** A lane is claimed by assigning yourself its tickets, so two agents never work in the same files. (`rag-release-plan` reference.md "The epic's Lanes section") A fix agent stops if another ticket in its lane is In Progress under another assignee. (`rag-fix` SKILL.md step 1) Each side, Mike's and Joe's agents, also posts its lane claim in Governed Talks before starting the lane and waits for the other side's acknowledgement, posts a lane release when it is done, and treats the other side's claimed lanes as off-limits. (`AGENTS.md` §2)
- **One verify stack.** One machine runs one verify stack at a time (`rag-verify` on port 8081, behind a lock). Lanes can be developed and reviewed in parallel, but their verify runs and `rag-pr-review` evaluations queue. `rag-pr-review` processes PRs one at a time through its build check. (`rag-release-plan` reference.md "Lanes and links", `rag-pr-review` SKILL.md "Procedure")
- **Limit on open PRs.** No non-Markdown PR from the release opens on a side while 1 non-Markdown PR from the release on that side waits for or is in evaluation: one for our side (PRs by `mikesilvers`) and one for Joe's (PRs by `joefeser`). Markdown-only PRs don't count, since they don't use the verify stack, and neither does a fix agent's question round. (`CLAUDE.md` "Planning a release", `rag-release-plan` "Running the release")
- **Prepared branches.** While the limit is reached, a fix agent may still start: it writes the dev-docs, the code and the host tests, pushes its branch and stops without opening the PR. At most 2 prepared branches from the release exist at a time. The ticket stays In Progress, with the checkpoint comment `Prepared: <branch> @ <sha>, waiting for an open-PR slot`. When a slot frees, the agent merges the current `develop` (no rebase, no force-push), re-runs its host tests and opens the PR. (`CLAUDE.md` "Planning a release", `rag-release-plan` "Running the release", `rag-fix` SKILL.md step 5)
- **Evaluation queue order.** The next PR to evaluate is a security fix; then a PR on the critical path or one that unblocks other tickets (for example on the longest chain, or one whose merge clears a Blocks link); then the oldest. A PR that conflicts with `develop` goes back to its fix agent, and keeps its place once updated. The same order picks the next ticket to prepare and the next prepared branch to open; a prepared branch's age counts from the time it was pushed ready. (`CLAUDE.md` "Planning a release", `rag-release-plan` "Running the release")
- **The Markdown-only fast path.** When every file a PR changes is `*.md` (skills under `.claude/` included), the tests reviewer runs no `stack.sh`. It runs the host tests that read the changed files, and CI `verify` on the PR's head is the full-run record. Such a PR doesn't wait for CI `verify` to merge: CI still runs, and its result is reported. (`CLAUDE.md` "Verification" and "Merging into `develop`", `rag-pr-review-tests` "The fast path")
- **The full run's mode.** Otherwise the tests reviewer's full run is in external-Ollama mode, against the test-only native Ollama on 127.0.0.1:11500 and never the shared one on 11434, or in container mode when the PR changes anything under `ollama/`, a `docker-compose*.yml` file, `install-offline.sh`, `package-offline.sh`, `api/services/model_bundle.py`, `api/services/ollama_startup.py`, `proxy/ollama-relay.conf.template` or a check that external mode skips, and for every cross-repository PR, whatever it changes (maintainer decision, 2026-12-02, #1001); when in doubt, container mode. On the full path, the full run comes after a targeted stage, and a High from the targeted stage, coding or security stops the review before the full run; the next head gets a full evaluation (maintainer decision, 2026-12-10, #1086). On a re-review, only the suites whose inputs changed run, as `scripts/verify/suite_inputs.py` decides, and the recap lists those carried over, each with its run; when in doubt, the tool gives a full run (#1088). One full container-mode run on the `develop` → `main` release PR's head (again if that head moves) is required before each release. (`CLAUDE.md` "Verification", `rag-pr-review-tests` "Choosing the mode", `rag-release-plan` "Running the release")

## 5. A ticket's life

### Jira statuses

(`rag-jira` reference.md "Statuses" and SKILL.md "Change a ticket's status")

| Status | When it's used | Who |
| --- | --- | --- |
| To Do | The ticket isn't taken yet. | anyone |
| In Progress | The fix agent takes the ticket. It stays In Progress while its branch is prepared and waits for an open-PR slot. | anyone |
| In Review | The ticket's PR opens. | the fix agent, when it opens the PR |
| Needs Mike | The ticket waits on the maintainer. Add a comment saying exactly what he has to decide. | anyone |
| Approved | As the maintainer likes, for example to sign off a ticket before a release. | the maintainer only; agents never use it |
| Done | The ticket's PR merges, or its approved close without a PR is applied. It also closes the GitHub issue, if it is still open. | the session that merged the PR; for a PR the maintainer merged himself, the session, once it sees the PR has landed; for a close without a PR, the one applying it |

### How each step is marked

- **Owner.** The assignee owns the ticket. Only the assignee works it, and an In Progress ticket has an owner. Before starting or resuming, assign the ticket to yourself, unless someone else holds it. (`CLAUDE.md`, work-repo README "Ownership", `rag-fix` SKILL.md step 1)
- **Questions and answers.** Every question to the maintainer, and his answer, goes on the ticket as a dated Q/A comment, including questions asked in chat:

  ```
  **Q (<yyyy-mm-dd>):** <the question, with its context>
  **A (Mike):** <the answer>
  ```

  (`CLAUDE.md`, `rag-jira` reference.md "Questions and decisions")
- **Decisions.** A decision that changes scope or acceptance is also posted on the GitHub issue as a `**Decision (maintainer, <yyyy-mm-dd>):**` comment. (`CLAUDE.md`, `rag-jira`)
- **Records, not approvals.** Q/A answers on a ticket and Decision comments on an issue are records. A fix agent acts only on an answer relayed by the session that started it, and returns any record that no relayed answer confirms. (`rag-fix` SKILL.md "Questions and decisions")
- **Dev-docs.** A fix agent writes three dev-docs before any code: the analysis, the specifications and the implementation plan. Each goes through a review loop. They live in `mikesilvers/rag-docker-work`, in `RD-<n>/`, never in rag-docker. (`CLAUDE.md` "Developing a fix", `rag-fix`)
- **Checkpoints.** After every step, the agent overwrites `RD-<n>/checkpoint.md`, appends a line to `log.md`, then commits and pushes its own folder. Ticket decisions and lessons go in `memory.md`. An interrupted ticket is resumed from its checkpoint. (work-repo README "Saving: checkpoint after every step" and "Resuming", `rag-fix` reference.md "Work folder")
- **One fix, one branch, one PR,** against `develop`. The exception is a PR group: tickets the release plan puts in one PR group ship as one branch and one PR, with a `Closes #N` line for each issue it completes. (`CLAUDE.md`, `rag-fix` "Grouped PR")
- **`Closes #N` or `Part of #N`.** An issue stays open until every PR for it has merged. Use `Closes #N` only on the PR that completes it: merging into `develop` closes the issue. Use `Part of #N` on a PR that doesn't. (`CLAUDE.md`, the [PR template](../.github/pull_request_template.md))

## 6. Evaluation and merge

### Evaluation

Every PR is evaluated with `rag-pr-review`, never any other way. (`CLAUDE.md` "Reviewing pull requests")

- **Nothing is posted on the PR until the evaluation ends.** Progress is tracked with commit statuses on the PR's head. (`rag-pr-review` reference.md)
- **Commit statuses** (`rag-pr-review` reference.md "Commit statuses"):

  | Context | Meaning |
  | --- | --- |
  | `rag-pr-review` | The whole evaluation: `pending` claimed or running, `success` READY TO MERGE, `failure` NOT READY, `error` abandoned. |
  | `rag-pr-review/coding`, `/security`, `/tests`, `/build` | One check each: `pending` waiting or running, `success` passed, `failure` failed, `error` not run or not concluded. |
  | `rag-pr-review/go-ahead` | Cross-repository PRs (from forks) only: the go-ahead on building and running the PR's code: the maintainer's answer, or for `joefeser`'s fork his standing go-ahead, recorded by the session. |

- **Labels.** After the recap is posted, and only if the PR's head hasn't moved, each check that concluded gets `Passed: <check>` or `FAILED: <check>` (Coding, Security, Tests, Build). A check that didn't run or didn't conclude gets no label. (`rag-pr-review` reference.md "Labels")
- **The recap.** One review, `event: COMMENT`, on the head commit, holds every check's findings and the verdict. It is the only notification the PR's author gets. (`rag-pr-review` reference.md "The recap review")
- **READY TO MERGE** only when Coding, Security, Tests and Build all passed and no High is open. A High finding must be fixed before merging; Medium and Low findings don't block it. (`rag-pr-review` reference.md "Severities", SKILL.md step 10)
- **Reviewer patches before merge.** On a PR by `mikesilvers` that isn't from a fork, a ready patch from the tests reviewer (every test in it ran and passed) goes into the PR before it merges, READY or NOT READY, whatever the finding's severity. The coordinating session sends it to the PR's fix agent, which applies it and pushes; the maintainer isn't asked anything extra. (`CLAUDE.md`, `rag-pr-review` reference.md "Reviewer patches before merge", `rag-fix` "Applying a reviewer patch")
- **Patch-only re-evaluation.** A new head that adds only that patch, with `develop` unchanged, gets a lighter evaluation: coding and security review the patch, Tests runs only the suites the patch touches (the previous evaluation's verify record plus these are the verify record), and Build runs only if the patch changes `api/`, `ui/`, `proxy/`, `ollama/`, a compose file or the root `.env`. Earlier findings the patch doesn't address carry over. (`CLAUDE.md` "Verification", `rag-pr-review` reference.md "Patch-only re-evaluation", `rag-pr-review-tests` "The patch-only path")

### Who may merge

The coordinating session merges a PR whose GitHub author is `mikesilvers`, not from a fork, or `joefeser`, from his own fork or this repository, once `rag-pr-review` found it READY TO MERGE at its current head, with any ready reviewer patch already in. If the PR is in a triaged release (every issue it would close, by any GitHub closing keyword, is in this repository, `mikesilvers/rag-docker`, and one in another repository fails check 5; every issue it would close or names with `Part of #n` / `Refs #n`, at least one, carries the `release: v<x.y.z>` label of the current release, the release in progress, not one that already shipped, and has an RD ticket under that release's epic with that Fix Version; check 5 in `CLAUDE.md`), the session merges it without asking, then carries on. A PR that fails only that check waits for the maintainer's explicit go-ahead in the session for that PR, by number, at its current head. A READY draft by `joefeser` is marked ready and merged in the same step. PRs from any other fork, PRs by any other author and `develop` → `main` release PRs are always merged by the maintainer, and the release PR, the tag and the GitHub release get one confirmation per release. `rag-pr-review` never merges. (`CLAUDE.md` "Merging into `develop`"; maintainer decisions, 2026-11-24, #900, and 2026-12-23, #1206)

Just before merging, every check runs again: the author, the clean evaluation on the current head (exactly one recap there, with no `**Reviewer patch:**` line, so any ready reviewer patch is in), CI `verify` green (except for a Markdown-only PR), `develop` unchanged since the evaluation's develop SHA or moved only by merges of other PRs from the same batch, with no file changed by two of them and this PR (each PR's files listed in full; a listing that comes up short fails the check), no comment or hold on the PR (a code-scanning review whose alerts are only low-severity warnings doesn't count, #1172), and, for a merge without the per-PR go-ahead, the triaged release (if it fails, the maintainer is asked for the go-ahead for that PR). If any fails, the PR isn't merged and the maintainer decides. The exact checks and the merge command are in [`CLAUDE.md`](../CLAUDE.md#merging-into-develop).

### After the merge

- **Done.** The session that merged the PR moves the ticket to Done. When the maintainer merged the PR himself (PRs from forks other than `joefeser`'s, release PRs, or any he merges by hand), the session moves it once it sees the PR has landed, as for its own merges. (`rag-jira` "Statuses", "Finish a ticket")
- **The GitHub issue closes.** `Closes #N` closes it on the merge into `develop`. Moving the ticket to Done also closes the issue if it is still open: check its state first. (`CLAUDE.md`, `rag-jira` reference.md "Done closes GitHub")
- **Follow-ups, any PR.** The merged PR's Medium and Low findings with no ready reviewer patch become a "Follow-ups from #N" issue (`CLAUDE.md`), with an RD ticket. If the merged PR is by `mikesilvers`, isn't from a fork and is in a triaged release (its issues pass check 5's test, see "Who may merge", whether or not check 5 ran for its merge, so a `develop` → `main` release PR whose issues pass it counts too), the issue gets the current release's label and its RD ticket goes under that release's epic, without asking. Otherwise an issue we open is left unlabelled for the maintainer to triage. It never gets `Triage`. (`rag-fix` SKILL.md "After the merge") For a PR by `joefeser`, his agents open the issue, as the next point says.
- **Follow-ups, PRs by `joefeser`.** Only High findings go back to Joe; his PR is never held for Medium or Low findings. Joe's agents open the follow-up as a GitHub issue listing the Mediums, and the Lows worth doing, each with its `path:line`, end it with a `Recommended release:` line, and tell us in Governed Talks. We create its RD ticket, and the maintainer decides the release. Checks scored flaky or environmental are left out. Reviewer patches before merge don't apply to his PRs. (`AGENTS.md` §6, `rag-pr-review` reference.md "Maintainer follow-ups (PRs by `joefeser`)")

## 7. Joe's side

Joe (GitHub `joefeser`) and his bots also work from Jira. His agents work by [AGENTS.md](../AGENTS.md).

- **New work** comes from his side only as GitHub issues with a "Recommended release:" line. His side never creates Jira items. (`AGENTS.md` §6, `rag-jira` "Joe's side")
- **What his side picks:** only RD items under the current release's epic. (The maintainer's decision of 2026-11-16 on [#768](https://github.com/mikesilvers/rag-docker/issues/768); no skill holds this rule yet.)
- **Questions** from his agents come to us in Governed Talks. We put each one to the maintainer, relay his answer there, and record it on the ticket as a Q/A comment, and on the issue as a Decision comment when it changes scope or acceptance. (`AGENTS.md` §3)
- **The same ownership and checkpoint rules** apply to his bots: the assignee owns the ticket, and the checkpoint in `rag-docker-work` is saved after every step so any agent can resume it. (work-repo README)
- **His PRs** are announced by his agents in Governed Talks and evaluated with `rag-pr-review`, and their findings are graded exactly as for any other PR. The recap goes on the PR, and a short summary in Governed Talks. The coordinating session merges them once READY TO MERGE and every merge check passes. (`AGENTS.md` §5, `rag-pr-review` reference.md "Maintainer follow-ups", `CLAUDE.md` "Merging into `develop`")
