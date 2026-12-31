# Wingman

## Epic facts

Read by the `running-an-epic` skill. Keep it current: add a line to **Extra checks** whenever a review finds a
new kind of bug.

- **Repo / base:** `raunjon/business-wingman`, PRs into `master` (there is no `develop`). Merge commits
  (`gh pr merge <n> --merge --match-head-commit <sha>`).
- **Jira:** project BW; the site, cloud id, transition ids and assignee are in `CLAUDE.local.md` (git-ignored,
  kept by each maintainer). Designs and plans live in `docs/superpowers/`.
- **Verify:** `uv run ruff format src tests scripts`; `uv run ruff check src tests scripts` (100-character
  lines); `uv run pytest -q` (about 2–3 minutes).
- **Review:** Codex, by commenting `@codex review` on the PR.
- **Merge:** Claude merges when Codex's review of the head commit has no findings and CI is green, then moves on
  to the next ticket.
- **Planning:** (read by `planning-an-epic`) issue types Epic and Task; assignee and the To Do transition in
  `CLAUDE.local.md`; roadmap: README "Coming next"; designs: `docs/superpowers/`.
- **Standing rules:**
  - Real outward actions (a template sent to a real number, even Meta's test number on staging) are the owner's;
    never do them.
  - Port 8000 is the owner's own running app: don't stop or reuse it. Browser checks use another port and a
    scratch database, never `./data/wingman.db`.
  - Migrations are hand-written alembic files in `src/wingman_leads/migrations/versions/`, numbered in order.
- **Extra checks:**
  - **SQLite locks:** SQLite ignores `SELECT ... FOR UPDATE`. Take the lead lock with
    `template_sends.lock_lead` (a no-op write first), and check it with a test that uses two threads.
  - **Outbound sends:** reserve the `template_sends` row (and its external id) and flush before calling the
    channel. On an unknown outcome, keep the row; roll back only on a sure failure.
  - **Every send path:** the Desk, `POST /api/...` and the worker's automatic sends must create and close the same
    rows (template sends, proposals, drafts).
  - **Async routes:** Desk routes that touch the database or a channel are plain `def`, or call
    `run_in_threadpool`.
  - **Live updates:** a new kind of record must change `core/live.py`'s `Cursor`, so `/live` redraws open pages.
    `desk.js` must keep what the owner is typing (`keepTypedBox`, `keepEditedProposal`).
  - **Offering and knowledge changes:** judge things against the lead's offering and the knowledge at the time
    they happen. A change of offering (`core/lead_offerings.py`) settles what was pending first.
  - **Workspaces:** every table of business data has a `workspace_id`; every query goes through
    `db/scope.py` (`for_workspace`, `get_in_workspace`) and every insert sets it
    (`tests/db/test_scope.py` checks both). Uniqueness is within a workspace. Scope the select that
    reads the table, never an outer select of subqueries or an outer-joined model. An API route's
    workspace is its key's (`web.api.workspace_of`). Claude is called with the workspace's own key or
    the host's: take the client from `deps.claude_for`, `drafter_for` or `opener_for` for each piece
    of work, never `deps.claude`, and `check()` it first (the monthly cap); record the spend with
    the client's `paid_by`, never one worked out again afterwards. Knowledge and settings are each workspace's own: a route declares
    `needs("knowledge")` and reads `holder_of(request)` and `resolved_of(request)`, never
    `deps.holder` or `deps.resolved`, which are the default workspace's. Channels, templates and alerts are per workspace: take them from
    `deps.core_for`, `templates_source_for` and `notifier_for`, never `deps.core`; a core knows
    only its own workspace's leads. One workspace's slow endpoint must hold up no other's: no
    shared lock, thread or open transaction while posting (`core/event_sender.py`). Opening
    a route to every workspace also opens what it leaves for later (a buffered delivery report):
    check that the background pass that finishes it covers every workspace. A background pass
    goes over `db.workspaces.active_ids` and asks `active` again under the lock just before it
    acts (suspended meanwhile); a build, fetch or sync that can be slow runs on the workspace's
    own thread, and what waits on somebody's server holds a `WorkspaceLocks` lock.
  - **Dashboard pages:** a page is about the workspace chosen in the header: take it from
    `web/page_workspace.py` (`workspace_of`, `holder_of`, `resolved_of`), put `DASHBOARD` on its
    router and `workspace_field(request)` in every POST form (`tests/web/test_dashboard_workspaces.py`
    checks both the forms and the calls). The session is shared by every tab, so a request from a
    page of another workspace must be refused, not done in the chosen one. htmx leaves a 4xx out
    of the page: a refused htmx action needs a way to be seen (`REFUSED`). An answer to a poll
    never sends `HX-Trigger: wingman:changed`: pollers ask on it, so it would loop.
  - **Secrets shown once:** besides `Cache-Control: no-store`, the page has `hx-history="false"`:
    htmx copies pages into localStorage on a boosted link.
  - **Whether events are on:** a workspace's events address is in its settings or set with
    `PUT /api/integration`. Let the session say (`events.enabled`), not `events_configured` alone.
  - **Replaced objects:** a holder (or store) rebuilt when settings change can still be in the hands
    of a request that got it before. Every method of the old one that writes a row or calls
    GitHub checks, inside the lock, that it wasn't retired: the rows are the new one's now.
  - **What a record was made on:** when settings change, compare everything that says where a record
    belongs (the knowledge's repo, base branch and folder: `drafts.repo_source`), not only the repo.
  - **Workspace settings:** a business's own settings are read from the resolved settings (stored
    over `.env`), before any branch on them, in CLI commands too. While a change is being saved,
    what depends on it (whether events are on) is judged by the settings as changed, not by those
    in memory, which are replaced only after the commit.
  - **Migrations:** does existing data need a backfill (for example, marking leads `stage_due`)?
    Adding a foreign key (or any constraint) to an existing table makes SQLite rebuild it, which
    fails while other tables point at its rows: add a plain column instead, and test the upgrade
    on a database with rows that reference the table. A downgrade must leave rows the older code
    can find (a one-row setting it reads by id 1), and rows written with an explicit id leave
    Postgres's sequence behind: move it before inserts rely on it.
  - **Events after a change:** an event written in a later commit than the change it reports
    is lost if Wingman stops in between, and a retry sees no change. Write it in the same
    commit, or keep a mark on the row of what was announced so a retry sends it.
  - **Background passes:** a worker or sender that picks its rows up front (a batch of
    due heads) can act on a row an API call changed since. Recheck each row just before
    acting on it, and share a lock where the check and the action must not be split.
  - **Snapshots and marks:** a mark read to tell later whether something changed is read
    *before* the data it guards (a row loaded earlier is read again after it), so a change in
    between shows as a changed mark. What the
    drafter is told includes what the pass hasn't applied yet (a lead marked `stage_due`, a
    confirmation not yet detected).
  - **Knowledge versions without file changes:** with `offerings_url`, a new knowledge version can
    go live with the same files (the fetched offerings changed). A path that keeps or skips a
    version row by its files must still announce `knowledge.changed` when the version id changes.
  - **Superseding drafts:** code that supersedes a lead's pending drafts keeps a held "reply
    not delivered" draft (`delivery.NOT_DELIVERED`) and the warning a superseded draft carried;
    otherwise a reply that never arrived drops out of the waiting list (`core/redraft.py`).
  - **Overlays on a moving base:** a record of changes on top of something that moves (the
    knowledge draft on the live files) works out what conflicts and what no longer differs from
    the base *now*, on every write, not from flags stored at the last rebase; an entry equal to
    the base is dropped, and an overlay left empty is removed.
  - **Saves around a merge:** something saved onto a branch that GitHub may merge at any moment
    (a PR's head) can land after the merge and be lost, or be read back as a change to undo.
    Before writing, finish what merged; inside the lock, refuse a write to a merged PR's branch;
    after a merge, judge what to keep by content against the merge base, not commit ancestry
    (a squash merge leaves none).
  - **Git operations on GitHub:** don't rebuild git by hand (merge commits from a few files,
    forced ref moves). Merge with GitHub's merges API, move a branch someone else may push
    to by fast-forward only, and read a PR's state and head from GitHub, not the stored row.
  - **Two editable copies:** don't keep an editable copy of something others change too (a
    published PR's branch): every way they can drift is a bug. Pick one owner and make the
    other read-only while it is shared (a published draft is frozen until its PR closes).
  - **Docs:** README, the event list in `core/events.py` and the API's webhook docs (`web/api.py`),
    `docs/decisions.jsonl`, and the tests that list API paths and webhooks (`tests/web/test_api.py`).
  - **API parity:** a new dashboard route that changes something gets an API route, mapped in
    `tests/web/test_api_parity.py` (or a reason there why it can't); a new API path prefix gets
    an area in `web/api_docs.py` `AREAS`.
