# Repository Guidelines

**Status:** Active
**Last Updated:** 2026-11-04

## Structure & Modules

`src/notebooklm/` contains the async client (`client.py`) and typed exports (`__init__.py`).
- **Internal:** `_*.py` and `_*/` (`_app/`, `_auth/`, `_runtime/`, `_sources.py`, `_artifacts.py`).
- **Adapters & Wire:** `cli/` (Click), `mcp/` (FastMCP), `server/` (FastAPI), `rpc/` (batchexecute RPC facade), `_android/` (gRPC session & codecs).
- **Tests & Data:** `tests/unit/`, `tests/integration/` (VCR), `tests/server/`, `tests/e2e/`, `tests/_guardrails/`, `tests/_fault_server/`, `tests/cassettes/` (`web/`, `android/`). Examples in `examples/`, tools in `scripts/`.

## Development Commands

Canonical contributor install (full guide: [docs/installation.md](docs/installation.md)):

```bash
uv sync --frozen --extra browser --extra dev --extra markdown \
        --extra mcp --extra server --extra impersonate
source .venv/bin/activate
uv run playwright install chromium

uv run pytest
uv run pytest -n auto --dist loadgroup  # faster parallel run
uv run ruff check .
uv run ruff format --check .
uv run mypy src/notebooklm
```

## Conventions & Testing

- **Style:** Python 3.10+, 4 spaces, double quotes, 100-char line limit (Ruff enforced).
- **Naming:** `snake_case` modules and tests (`test_<behavior>.py`). Preserve public/internal split (`_*.py`).
- **Testing:** Unit logic in `tests/unit/`, REST in `tests/server/`, VCR replay in `tests/integration/` (record: `NOTEBOOKLM_VCR_RECORD=1 uv run pytest tests/integration/ -v`), e2e in `tests/e2e/`. 90% coverage gate.
- **Commits/PRs:** Conventional commits (`feat(cli):`, `fix:`, `refactor:`, `style:`). Link issues and report test runs.

## Parallel & Autonomous Agents

- Prefer `--json` output and pass explicit notebook IDs instead of relying on stateful `notebooklm use`.
- Isolate concurrent runs with `NOTEBOOKLM_PROFILE=agent-<id>` (`~/.notebooklm/profiles/<name>/`) or `NOTEBOOKLM_HOME=/tmp/agent-<id>`.
- In headless environments, authenticate with `notebooklm login --browser-cookies <browser>` (requires `pip install "notebooklm-py[cookies]"`).

## Upstream Tracking (fork of teng-lin/notebooklm-py)

- Branches: `upstream-mirror` is pure upstream (exactly `upstream/main`, never commit to it). `main` = `upstream-mirror` + local additive stack. `origin/main` is the pushed integration branch.
- Local-only (safe to touch): `backend/`, `mcp-server/`, `scripts/podcast_*` + `scripts/podcast_queue/`, `tests/unit/test_podcast_*`, `docs/podcast*` + `docs/notes/podcast-*`, `.claude/workflows/podcast-*`, `DEPLOYMENT.md`, `.mcp.json.example`. As of 2026-11-04: 136/138 files vs upstream are local-only, 0 in `src/`.
- Python floors: local code (`backend/`, `mcp-server/`, `scripts/podcast_*`) targets 3.15 and may use 3.15 features (`lazy import`, `frozendict`); root ruff applies py315 to podcast files via `per-file-target-version`, and `test_podcast_*` skip below 3.15 because upstream CI also runs 3.10-3.14. Upstream code keeps its 3.10 floor.
- Upstream-owned (do not edit in `main`): `src/`, root `pyproject.toml` / `uv.lock`, `CHANGELOG.md`, `tests/` (except `test_podcast_*`), upstream `docs/`, `.github/` (except `upstream-sync.yml`). Only known overlaps: `.gitignore`, `docs/configuration.md` — edit sparingly, expect conflicts.
- Sync: run `scripts/sync_upstream.sh` (then `verify`; `continue` after a manual fix). Derived files (`uv.lock`, `tests/fixtures/baselines/`) are regenerated, never hand-merged; only hand-authored conflicts stop it. Keep upstream-owned edits (dep bumps) in one top-of-stack commit so they are the only conflict surface. After the rebase the root `uv.lock` is rebuilt as newest-of-both (our pre-sync lock as preferences, raised to any version upstream locked newer), so lock-only upgrades survive a lock conflict. Fork-local version holds live in root `pyproject.toml` `[tool.uv] constraint-dependencies` (curl-cffi<0.17: 0.17 drops `Response.quit_now`), never only in the lock. Manual equivalent (rebase, not merge): `git fetch upstream`, `git checkout upstream-mirror && git reset --hard upstream/main`, `git checkout main`, stash dirty locks, `git branch backup-main-pre-rebase-YYYYMMDD`, `git rebase upstream-mirror`, restore stash, verify `git merge-base main upstream-mirror == upstream-mirror` (0 behind). Upstream bugfixes to `src/` go on separate `fix/upstream-*` branches for PR upstream, never mixed into the local stack.
- Push after rebase diverges from `origin/main` by design — use `git push --force-with-lease origin main`, never plain `--force`.

