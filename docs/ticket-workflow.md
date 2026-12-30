# Ticket workflow

Project facts for the ticket skills. Written by `ticket`; edit freely.

| Fact | Value |
|---|---|
| Project key | `BW` |
| Base branch | `master` |
| Branch format | `<prefix>/BW-<number>-<short-slug>` (prefix: feature, fix, chore, refactor or test) |
| Ask about a worktree first | yes |
| Checks before a PR | `uv run ruff format`, `uv run ruff check`, `uv run pytest` |
| Also allowed | `env -u GH_TOKEN gh` |
| Local files | none |
| "PR open" status | Testing |
| Done means | merged |
| Reviewer | Codex (`@codex review` comment), then me |
| Previews | none |

## Steps

Follow the `working-on-a-ticket` skill. Notes specific to this repo:

- **GitHub CLI:** run `env -u GH_TOKEN gh ... -R raunjon/business-wingman` (the keyring login as `raunjon`). Never
  `direnv exec . gh`: direnv isn't available to ticket runs, and its `GH_TOKEN` can't see every repo.
- Run each check exactly as written above, one plain command per call (no `VAR=value` prefixes, pipes or `;`).
- PRs go into `master`: there is no `develop`. Never merge, even though `CLAUDE.md` says Claude merges: in ticket runs
  the owner merges.
- Checks as `CLAUDE.md` gives them: `uv run ruff format src tests scripts`, `uv run ruff check src tests scripts`,
  `uv run pytest -q` (about 2–3 minutes). Tests use SQLite, never `./data/wingman.db` or port 8000.
- Every PR gets a preview automatically (`.github/workflows/preview.yml`); nothing to do for it.

## Epic facts

Read by `planning-an-epic` and `running-an-epic`, which fill in what's missing (Jira ids, planning) on first use.

- **Repo / base:** `raunjon/business-wingman`, PRs into `master`
- **Jira:** project `BW`; the site is in `CLAUDE.local.md` (git-ignored, kept by each maintainer), since this repo is
  public and names no business (`tests/test_neutral_repo.py`). Give `ticket` the full link, not just the key.
- **Verify:** `uv run ruff format src tests scripts`, `uv run ruff check src tests scripts`, `uv run pytest -q`
- **Review:** Codex via `@codex review`
- **Merge:** I merge
- **Standing rules:** none
- **Extra checks:** none yet
