# Contributing

Thanks for your interest in improving the RAG Platform. Bug reports, fixes, and
documentation improvements are all welcome.

## Before you start

- **Found a bug or want a feature?** Open an issue using one of the templates
  before starting significant work, so we can agree on the approach first.
- **Found a security problem?** Don't open a public issue. See
  [SECURITY.md](SECURITY.md).
- By participating you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Making a change

1. Fork the repository and create a branch from `develop`.
2. Bring the stack up and make your change (see [Quick start](README.md#quick-start)).
3. Before pushing, run the stack-free pre-push gate:
   `bash scripts/verify/prepush.sh`. It runs repository-wide settings validation
   in an isolated API image with no network and a read-only checkout, then runs
   every embedded-copy check. The image is reused only for the exact API Docker
   build context; a cold image build can take longer. The gate does not start or
   stop either stack and does not touch Docker volumes. See
   [scripts/verify/README.md](scripts/verify/README.md). It complements, but
   does not replace, the verification suite below.
4. Run the verification suite. It runs on a disposable verify project, never
   on your own stack: `stack.sh` builds your branch as compose project `rag-verify`
   on port 8081, with its own empty volumes, runs the suite and removes the
   project again.

   ```bash
   bash scripts/verify/stack.sh run                  # everything, ~20 min plus start-up
   RAG_SKIP_SLOW=1 bash scripts/verify/stack.sh run  # skip LLM work, ~8 min, start-up included
   ```

   The suite exits non-zero if any check fails. See
   [scripts/verify/README.md](scripts/verify/README.md) for details.
5. If you change dependencies, follow
   [Dependency management](README.md#dependency-management) and commit the
   regenerated lock files.
6. Dependency bumps need companion edits, which Dependabot can't make: a bump
   of `ui/package.json` also updates its embedded copy in `IMPLEMENTATION.md`
   (`### ui/package.json`); a bump of the collector image in
   `docker-compose.telemetry.yml` also updates `telemetry/image.json` (the image
   and its per-architecture config IDs) and the version named in
   `telemetry/README.md`.
7. Open a pull request against `develop` and fill in the template.

## Pull request expectations

- Keep each pull request focused on one change.
- Describe what changed and why, and link the related issue.
- Update `README.md` or the relevant spec when behaviour changes.
- Say which verification run you did (full or `RAG_SKIP_SLOW=1`) and whether it
  passed.
- Every pull request to `develop` also runs the security scans (Semgrep,
  OSV-Scanner, gitleaks, Trivy). A new High or Critical finding, one not in
  `.github/security-baseline.json`, fails its job. A fix for a baselined
  finding removes its keys from that file in the same pull request; adding a
  key needs review, with the reason in the pull request. See
  [Security scans](README.md#security-scans) for the baseline and for reading
  and suppressing findings.

The maintainer merges pull requests. When the maintainer's own agents may merge a
PR is in [CLAUDE.md](CLAUDE.md#merging-into-develop).
Workflows on pull requests from forks run after the maintainer approves them; for
`joefeser`'s fork, the maintainer's coordinating session approves them.

## How releases are worked

[docs/WORKFLOW.md](docs/WORKFLOW.md) describes how the maintainer's release work
runs: intake into Jira, release planning and lanes, how each step is marked, and
evaluation and merge. It names the file that holds each rule.

## License

By contributing, you agree that your contributions are licensed under the
[MIT License](LICENSE).

First-party UI and MCP versions track the repository release. When preparing a release, update `ui/package.json`, the root package versions in `ui/package-lock.json`, `mcp/mcpapp.py`, and the `service.version` default in `api/services/telemetry.py` together with their embedded documentation.

## Release checklist

- Before publishing a release, confirm that `SECURITY.md` names the supported
  release policy accurately and links to the latest published release.
