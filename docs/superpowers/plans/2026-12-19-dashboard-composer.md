# Dashboard composer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the lead page's four answer actions with one pre-filled composer, sort draft notes by severity, label the suggested reply in the queue, and add navigation with a waiting count.

**Architecture:** Server-rendered Jinja pages in `src/wingman_leads/web`; no new routes or libraries. `_card()` in `dashboard.py` gains `alerts` / `notes` lists the templates render. The composer reuses `/drafts/{id}/send` (`final_text`) and `/leads/{id}/reply` (`text`). The nav count comes from a Jinja global.

**Tech Stack:** FastAPI, Jinja2, htmx (unchanged), plain CSS, pytest via `uv run pytest`.

**Spec:** `docs/superpowers/specs/2026-12-19-dashboard-composer-design.md`

## Global Constraints

- Mobile-first: readable at 375 px, every tap target at least 44 px (`--tap`).
- Forms work without JavaScript.
- A draft sent unchanged stays `sent`; changed stays `sent_edited` (existing `actions.approve`).
- Existing light/dark tokens in `app.css` are kept.

## Review Focus

- Blank or whitespace-only composer with a pending draft → refused with the "empty" error, nothing sent (not the original draft).
- Draft held with no reply text (photo, drafter error) → composer is empty and posts to `/leads/{id}/reply`, which closes the draft as `replied_by_owner`.
- Window closed → no composer, notice shown, Handled outside still there.
- Routing-only check failures (`unknown_category`, `sensitive_category`) → neutral notes, no "Checks failed" alert.
- Nav count on every logged-in page, including Settings and Knowledge, and 0 shows no number.

---

### Task 1: Severity split and queue card

**Files:**
- Modify: `src/wingman_leads/web/dashboard.py` (`_card`)
- Modify: `src/wingman_leads/web/templates/_draft.html`, `queue.html`, `static/app.css`
- Test: `tests/web/test_dashboard.py`

**Interfaces:**
- Produces: `_card()` dict gains `alerts: list[str]` (drafter error sentence + failures whose code is not routing) and `notes: list[str]` (`needs_human_reason` + failures with code in `ROUTING_CODES = {"unknown_category", "sensitive_category"}`). `check_failures` key removed.

- [ ] **Step 1: Failing tests**
  - `test_queue_labels_the_suggested_reply`: with `waiting`, `"Suggested reply"` in `/` text.
  - `test_queue_without_reply_asks_owner_to_write`: `world.draft("refused","refused")` → `"No suggested reply"` in text.
  - `test_routing_failures_are_notes_not_alerts`: safety draft from `test_queue_shows_why_it_needs_the_owner` → `'class="note"'` in text and `'class="alert"'` not in text.
  - `test_fact_failures_are_alerts`: `result(reply="It is ₹999.", citations=["offering:ev1"])` → `'class="alert"'` in `/` text and `"₹999"` in text.
  - `test_queue_hides_knowledge_version`: `"Knowledge version"` not in `/` text.
- [ ] **Step 2:** `uv run pytest tests/web/test_dashboard.py -q` → new tests FAIL.
- [ ] **Step 3:** Implement split in `_card`; `_draft.html` renders tags + waiting, `<ul class="alert">` then `<ul class="note">` (each only when non-empty), then `<p class="label small muted">Suggested reply</p>` + `.draft-text`, or `<p class="muted">No suggested reply: write one yourself.</p>`. Drop knowledge-version line from `queue.html`. CSS: `.alert` (error colour, current `.why` look), `.note` (muted text, no bullets colour change), `.label`.
- [ ] **Step 4:** Tests PASS (whole file).
- [ ] **Step 5:** Commit `Dashboard: sort draft notes by severity, label the suggested reply`.

### Task 2: Composer on the lead page

**Files:**
- Modify: `src/wingman_leads/web/dashboard.py` (`send_draft`), `templates/lead.html`, `static/app.css`
- Test: `tests/web/test_dashboard.py`

**Interfaces:**
- Consumes: `alerts`, `notes` from Task 1.
- `send_draft`: when `final_text is not None and not final_text.strip()` → `_refused(lead_id, "empty")` before `approve`. `final_text is None` keeps sending as drafted.

- [ ] **Step 1: Failing tests** (replace `test_lead_page_shows_conversation_draft_and_actions`)
  - `test_lead_page_composer_prefilled_with_draft`: one `<form` with `action="/drafts/{draft_id}/send"`; `textarea` `name="final_text"` contains `REPLY`; `"Reply to Asha"` in text; `"Edit"` and `"Reply myself"` not in text; `action="/leads/{lead_id}/handled"` present; `action="/leads/{lead_id}/reply"` absent.
  - `test_lead_page_composer_without_reply_posts_own_reply`: `world.draft("refused","refused")` → `action="/leads/{lead_id}/reply"` and `name="text"` present, `/drafts/` send action absent.
  - `test_send_unchanged_from_composer_counts_as_sent`: post `final_text=REPLY` → draft status `sent`.
  - `test_blank_composer_is_refused`: post `final_text="   "` → 303 to `/leads/{lead_id}?error=empty`, `world.channel.sent == []`, draft still `pending`.
  - Keep `test_lead_page_window_closed_hides_send`, `test_lead_page_shows_failed_checks_in_plain_words` passing ("Checks failed" now shown only when `alerts`).
- [ ] **Step 2:** Tests FAIL.
- [ ] **Step 3:** `lead.html`: header (name, waiting, tags) → conversation → alerts/notes/based-on/written-by → composer (`<form class="composer">`, `<label>Reply to {{ name }}</label>`, textarea rows 5 required, one `Send` button) → quiet `Handled outside the chat` form. Window closed: notice instead of composer. CSS `.composer` sticky to bottom of the content on phones is not required; plain block is fine.
- [ ] **Step 4:** Whole file PASS.
- [ ] **Step 5:** Commit `Dashboard: one composer replaces Send, Edit and Reply myself`.

### Task 3: Navigation with waiting count

**Files:**
- Modify: `src/wingman_leads/web/app.py` (Jinja global), `templates/base.html`, `templates/settings.html`, `static/app.css`
- Test: `tests/web/test_dashboard.py`, `tests/web/test_app.py`

**Interfaces:**
- Produces: Jinja global `waiting_count(request) -> int`, counting `Draft.status == "pending"` via `request.app.state.deps.session_factory`.

- [ ] **Step 1: Failing tests**
  - `test_nav_shows_waiting_count`: with `waiting`, `/settings` text contains `'class="count"'` and `>1<`; `/knowledge` contains `href="/"` nav link labelled Queue.
  - `test_nav_hides_zero_count`: empty world → `'class="count"'` not in `/`.
  - `test_app.py`: `"Log out"` asserted on `/settings` instead of `/`.
- [ ] **Step 2:** FAIL.
- [ ] **Step 3:** `base.html` nav: Queue (+ `<span class="count">n</span>` when n>0), Knowledge, Settings, Simulator (if enabled); `aria-current="page"` from `request.url.path`. Log out form moves to bottom of `settings.html`. CSS: below 40rem the nav is a fixed bottom bar (`position: fixed; bottom:0; inset-inline:0`), `.page` gets bottom padding so content isn't hidden.
- [ ] **Step 4:** `uv run pytest -q` → all PASS.
- [ ] **Step 5:** Commit `Dashboard: navigation with the waiting count`.

### Task 4: Check in the browser and retake screenshots

- [ ] Run the app with the simulator (README quick start), play a lead, check queue, lead page (with and without reply text, edited send), Settings, at 375 px and desktop, light and dark.
- [ ] Retake `docs/images/queue.png`, `lead.png`, `simulator.png`.
- [ ] `uv run ruff check . && uv run pytest -q` → clean; commit `Docs: retake dashboard screenshots`.
