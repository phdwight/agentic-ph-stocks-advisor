# Workspace Agent Rules

## Local Docker Deployments

- **Always rebuild local Docker after runtime changes:** Whenever you modify application code (`ph_stocks_advisor/`, `ph_stocks_mcp/`) or container/runtime configuration (`Dockerfile`, `pyproject.toml`, `requirements.txt`, `docker-compose.yml`, or `.env`), automatically rebuild and restart the local stack with `docker compose up -d --build` without asking first.
- **Verify after rebuild:** Always follow `docker compose up -d --build` with `docker compose ps` and `curl -sSf http://localhost:5180/healthz`, and report the live local URL (`http://localhost:5180`) alongside container statuses.
- **When to skip:** Do not rebuild Docker for read-only questions, documentation-only edits, or tests-only edits (`tests/`) that do not alter container runtime behavior unless explicitly requested.

## Independent Code Reviews

- **Always run an independent review loop until clean:** Before finishing any feature, refactor, or bug-fix implementation (and before committing or opening a PR), spawn an independent reviewer subagent (`invoke_subagent` with fresh context) to inspect the full diff and untracked files for security, correctness, edge cases, regressions, and test coverage.
- **Iterate until zero findings:** Fix every valid finding, re-run verification (`ruff`, `pyright`, `pytest`, and the local Docker rebuild if runtime/config files changed), and re-run independent review until a review pass reports zero remaining findings (`APPROVE`).
- **When to skip:** Skip for read-only questions or trivial documentation-only edits unless explicitly requested.

## Release & Git Workflow

- **Preserve `develop` on merge:** Merge pull requests from `develop` into `main` with `gh pr merge <PR> --merge` (never `--delete-branch`).
- **Tag-driven versioning:** Do not manually bump `pyproject.toml` or push local tags for patch releases; merging to `main` triggers `CI/CD — Main` to mint `vX.Y.Z`, push/verify GHCR `:X.Y.Z` and `:latest` images, and allow publishing the matching GitHub Release.
- **Non-interactive push auth:** If `ssh-agent` has no identities loaded when pushing from this worktree, push over HTTPS via `git -c credential.helper='!gh auth git-credential' push https://github.com/phdwight/agentic-ph-stocks-advisor.git develop:develop` and update `refs/remotes/origin/develop` instead of blocking on a passphrase prompt.
