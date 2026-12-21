# Phase 2b: Own System Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a business's own system pass leads to Wingman, take approved replies back to
deliver, receive events and read what Wingman learns about each lead.

**Architecture:** A key-guarded JSON API (`web/api.py`) feeding `MessagingCore`; a `relay`
channel behind the existing `Channel` protocol; an outbox table and a delivery worker for
events; signals added to the drafter's output and checked in code.

**Tech Stack:** FastAPI, SQLAlchemy + Alembic, httpx, pydantic, pytest via `uv run pytest`, ruff.

**Spec:** `docs/superpowers/specs/2026-12-21-phase-2b-own-system-design.md`

**Branches:** epic branch `BW-33` from master. Each ticket's branch stacks on the one before;
its PR targets that branch (BW-34 → `BW-33`). When a lower PR merges, the next is rebased onto
its new base and retargeted.

## Tickets and PRs

| Ticket | Task | Depends on |
|---|---|---|
| BW-34 | Task 1: messaging API | — |
| BW-35 | Task 2: relay channel and delivery statuses | BW-34 |
| BW-36 | Task 3: outgoing event webhooks | BW-35 |
| BW-37 | Task 4: insights | BW-36 |
| BW-38 | Later: approval API (held at Idea) | BW-36 |

## Global Constraints

- Only `MessagingCore.send_text` calls a channel's `send_text`.
- No key, secret, message text, lead id or body in logs, errors or pages; tests assert it.
- Receivers stubbed with `httpx.MockTransport`; no network.
- With no API settings Wingman behaves exactly as before (the API answers 404).

---

### Task 1 (BW-34): Messaging API

**Files:** create `web/api.py`, `channels/relay.py`, migration `0006_message_template`;
modify `core/messaging.py` (`record_outbound`, duplicates answer the stored ids), `db/models.py`
(`Message.template`), `settings.py` (`wingman_api_key`), `web/app.py`, `web/dashboard.py`,
`web/leads_page.py`, `desk.html`, `.env.example`, README, ledger.
Tests: `tests/web/test_api.py`, `tests/core/test_messaging.py`, `tests/test_settings.py`.

- [x] Failing tests per BW-34's "Done when": wrong or missing key → 401, none configured → 404;
  inbound text → relay lead + scheduled draft; repeat → duplicate with the same ids; burst → one
  draft; outbound supersedes a waiting draft and shows in the conversation; invalid bodies → 422
  with the field named; dashboard still needs a login; key checked before the body is read.
- [x] Implement; `uv run pytest -q && uv run ruff check . && uv run ruff format --check .`.
- [x] README "Use Wingman from your own system", `.env.example`, ledger 59 to 66.

### Task 2 (BW-35): Relay channel

**Files:** `channels/relay.py` (real sender), `settings.py` (`relay_send_url`, `relay_secret`,
all-or-nothing), `web/api.py` (`POST /api/messages/{id}/status`), `core/delivery.py` (reuse),
README (request, signature, verification example), ledger.

- [x] Tests (stub receiver): one signed post per approved draft, returned id stored; retry with
  the same idempotency key recognisable; error/timeout/missing id → `ChannelError`, nothing
  stored; a Cloud API lead never hits the relay and the reverse; statuses forward-only, failure
  alerts the owner; window still enforced.
- [x] Implement; green; docs (ledger 67 to 69).

### Task 3 (BW-36): Event webhooks

**Files:** migration (`events` outbox), `core/events.py` (emit inside the caller's transaction),
hooks in `messaging.py`, `actions.py`, `worker.py`, `delivery.py`; `core/event_sender.py`
(worker thread, backoff 1, 5, 15, 60 min then hourly for 24 h → dead); Settings page panel;
OpenAPI webhooks section; README; ledger.

- [ ] Tests: one event per action, in order per lead; rollback → none; down receiver → retries,
  delivered when back; dead events on the Settings page; signatures verify; nothing written
  without `EVENTS_URL`.
- [ ] Implement; green; docs.

### Task 4 (BW-37): Insights

**Files:** `assistant/schema.py` (signals), `assistant/prompt.py` (version bump),
`checks/` (quote must be in the lead's messages), migration (`lead_signals`), worker storing
signals, Desk panel, `lead.insight` event, eval cases, ledger.

- [ ] Tests with the fake drafter: stored and shown; invented quote dropped; `lead.insight` once
  per new or changed signal. Eval cases with the real model.
- [ ] Implement; green; docs.
