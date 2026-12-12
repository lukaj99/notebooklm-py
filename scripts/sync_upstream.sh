#!/usr/bin/env bash
# Rebase the local stack in `main` onto the latest teng-lin/notebooklm-py.
# Policy lives in AGENTS.md ("Upstream Tracking"); this script is its executable form.
#
# Usage: scripts/sync_upstream.sh [sync|continue|verify]
#   sync      update upstream-mirror, back up main, start the rebase
#             (after success, keeps only the newest 3 backup branches)
#   continue  after a stop: regenerate derived files, then resume the rebase
#   verify    run the CI gates and check main sits on upstream-mirror
#
# Derived files are never hand-merged: on conflict the upstream side is taken
# and the file is regenerated from source (lockfiles, baselines).
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

readonly MIRROR=upstream-mirror
readonly EXTRAS=(--extra browser --extra dev --extra markdown --extra mcp --extra server --extra impersonate)
readonly DERIVED_RE='(^|/)uv\.lock$|^tests/fixtures/baselines/'
readonly BACKUP_PREFIX=backup-main-pre-rebase-
readonly BACKUPS_KEPT=3

log() { printf '\033[1m==> %s\033[0m\n' "$*"; }
die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

rebase_in_progress() { [[ -d .git/rebase-merge || -d .git/rebase-apply ]]; }

cmd_sync() {
  rebase_in_progress && die "rebase already in progress; run '$0 continue'"
  [[ "$(git branch --show-current)" == main ]] || die "checkout main first"

  log "fetching upstream"
  git fetch upstream --tags --quiet
  git branch -f "$MIRROR" upstream/main

  local behind
  behind=$(git rev-list --count "main..$MIRROR")
  [[ "$behind" -eq 0 ]] && {
    log "already up to date"
    return
  }
  log "$behind upstream commit(s) to absorb"

  git branch -f "$BACKUP_PREFIX$(date +%Y%m%d)" main
  if ! git diff --quiet; then
    log "stashing tracked changes"
    git stash push -m sync-upstream
  fi

  if git rebase "$MIRROR"; then
    finish
  else
    resolve_and_continue
  fi
}

# Take the upstream side of each conflicted derived file, then regenerate.
resolve_and_continue() {
  while rebase_in_progress; do
    local conflicted others
    conflicted=$(git diff --name-only --diff-filter=U)
    others=$(grep -Ev "$DERIVED_RE" <<<"$conflicted" || true)
    if [[ -n "$others" ]]; then
      printf 'hand-authored conflicts need a human:\n%s\n' "$others" >&2
      die "resolve them, git add, then run '$0 continue'"
    fi
    regenerate "$conflicted"
    GIT_EDITOR=true git rebase --continue || true
  done
  finish
}

regenerate() {
  local conflicted=$1 f
  for f in $conflicted; do git checkout --ours -- "$f"; done

  if grep -q '^uv\.lock$' <<<"$conflicted"; then
    log "re-locking root"
    uv lock --quiet
  fi
  if grep -q '^backend/uv\.lock$' <<<"$conflicted"; then
    (cd backend && uv lock --quiet)
  fi
  if grep -q '^tests/fixtures/baselines/' <<<"$conflicted"; then
    log "regenerating guardrail baselines"
    uv sync --frozen "${EXTRAS[@]}" --quiet
    uv run pytest tests/_guardrails -q --update-baselines --allow-growth -p no:randomly
  fi
  git add -A uv.lock backend/uv.lock tests/fixtures/baselines
}

finish() {
  if grep -q sync-upstream <<<"$(git stash list)"; then git stash pop; fi
  [[ "$(git merge-base main "$MIRROR")" == "$(git rev-parse "$MIRROR")" ]] ||
    die "main is not on top of $MIRROR"
  prune_backups
  log "rebased; run '$0 verify', then: git push --force-with-lease origin main"
}

# Keep the newest BACKUPS_KEPT local backups. Runs only after a successful
# rebase, so a failed sync never loses the backup it would need. Names end in
# YYYYMMDD, so a name sort is a date sort.
prune_backups() {
  local stale
  stale=$(git for-each-ref --format='%(refname:short)' "refs/heads/$BACKUP_PREFIX*" |
    sort -r | tail -n +"$((BACKUPS_KEPT + 1))")
  [[ -z "$stale" ]] && return
  log "pruning old backups: $(tr '\n' ' ' <<<"$stale")"
  xargs git branch -D <<<"$stale" >/dev/null
}

cmd_verify() {
  uv sync --frozen "${EXTRAS[@]}" --quiet
  uv run ruff check .
  uv run ruff format --check .
  uv run mypy src/notebooklm scripts/_live_auth_scenarios --ignore-missing-imports
  uv run pytest -n auto --dist loadgroup
  (cd mcp-server && uv run pytest -q)
  log "all gates green"
}

case "${1:-sync}" in
sync) cmd_sync ;;
continue) resolve_and_continue ;;
verify) cmd_verify ;;
*) die "unknown command: $1" ;;
esac
