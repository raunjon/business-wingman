# Dashboard Desk Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Render the queue and lead pages as one three-pane Desk (list, conversation + reply box, What Wingman used) and restyle the app with the Desk tokens.

**Architecture:** `dashboard.py` builds one context for `desk.html` (list items, selected lead, facts); `/` selects the oldest pending lead, `/leads/{id}` the given one. CSS breakpoints decide panes. Links in the list and nav carry `hx-boost`; send forms don't.

**Tech Stack:** FastAPI, Jinja2, htmx 2.0.4, plain CSS, pytest.

**Spec:** `docs/superpowers/specs/2026-12-19-dashboard-desk-design.md`

## Global Constraints

- Every PR #30 test keeps passing (blank refusal, unchanged = `sent`, CRLF, superseded keeps text with 409).
- Tap targets ≥ 44 px; forms work without JavaScript; light and dark.
- No request to a third-party host from the page (no Google Fonts).

## Review Focus

- Lead page for a lead with no pending draft (already answered) → conversation shows, no composer, list shows the others, no facts panel crash.
- Draft citing an id missing from the knowledge → "(not in the knowledge files)" card, page renders.
- Offering without date, place or price → only the facts it has.
- Non-text latest message → list preview says "Photo, voice note or file".
- `/` with nothing waiting → empty-state copy, no conversation pane error.

---

### Task 1: Desk context and template

**Files:** Modify `src/wingman_leads/web/dashboard.py`, `templates/base.html`; Create `templates/desk.html`, `_desk_list.html`, `_facts.html`; Delete `templates/queue.html`, `lead.html`, `_draft.html`; Test `tests/web/test_dashboard.py`.

**Interfaces:**
- `_desk(request, selected_id: int | None, *, mode: str, error: str | None = None, composer_text: str | None = None, status_code: int = 200) -> Response` replaces `_render_lead`; `queue()` calls it with the oldest pending lead and `mode="list"`.
- Context: `items: list[dict(lead_id, name, preview, waiting, bar_pct, selected)]`, `lead: dict | None` (the old lead context), `facts: list[dict(kind, title, lines: list[str])]`.

- [ ] Failing tests: `test_desk_lists_other_waiting_leads` (Asha then Bina; `/leads/{asha}` has `href="/leads/{bina}"` and "Bina"); `test_queue_opens_the_oldest_lead` (`/` contains `action="/drafts/{asha_draft}/send"` and `mode-list`); `test_desk_shows_facts_used` (`waiting`: "What Wingman used", "Saturday Mixer, Bandra", "Sat 19 Dec, 7 PM", "₹1500", "Checks passed"); `test_failed_checks_replace_checks_passed` (₹999 draft: "Checks failed", no "Checks passed"); `test_unknown_citation_card` (`citations=["faq:nope"]` → "not in the knowledge files"); `test_list_preview_for_non_text`; `test_answered_lead_page_has_no_composer`; empty queue says "Nothing waiting" and links `/simulator`.
- [ ] Run → FAIL. Implement. Update PR #30 tests whose strings moved ("Suggested reply" → "Wingman's draft"; "No suggested reply" → "No draft"). Run whole suite → PASS. Commit `BW-27: Desk layout: list, conversation, what Wingman used`.

### Task 2: Desk styles

**Files:** `static/app.css` (rewrite tokens and components), `templates/base.html` nav label Waiting.

- [ ] Light/dark tokens from the spec; panes and breakpoints; list item, bubbles, composer, facts cards; restyle Settings/Knowledge/Simulator through shared tokens only. Suite PASS, ruff clean. Commit `BW-27: Desk look`.

### Task 3: Check and ship

- [ ] Run locally with the simulator; screenshot at 390 px, 900 px, 1400 px, light and dark; fix what looks wrong; retake `docs/images`.
- [ ] Self-review the branch diff against the Review Focus; push to `ui-composer`; update PR #30 title/body for BW-27; `@codex review`; check the preview.
