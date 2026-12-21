# Phase 2a: Cloud API Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Connect Wingman to a real WhatsApp number through Meta's Cloud API: send, receive, delivery status, and a setup guide proven on staging.

**Architecture:** A second channel, `whatsapp_cloud`, behind the existing `Channel` protocol and `MessagingCore`; a public signed webhook route that feeds `receive_inbound`; a delivery-status column set on `messages`. Graph API calls go through an injected `httpx.Client`.

**Tech Stack:** FastAPI, SQLAlchemy + Alembic, httpx, pydantic-settings, pytest via `uv run pytest`, ruff.

**Spec:** `docs/superpowers/specs/2026-12-21-phase-2a-cloud-api-design.md`

## Tickets and PRs

| Ticket | Task | Depends on |
|---|---|---|
| BW-29 | Task 1: send through the Graph API | — |
| BW-30 | Task 2: signed webhook for inbound messages | BW-29 |
| BW-31 | Task 3: delivery status | BW-30 |
| BW-32 | Task 4: setup guide and staging go-live | BW-31 |

## Global Constraints

- Only `MessagingCore.send_text` calls a channel's `send_text`.
- No secret (token, app secret, verify token) in logs, exceptions or pages; tests assert it.
- Graph API stubbed in tests (`httpx.MockTransport`); no network.
- With no WhatsApp settings Wingman behaves exactly as before.

---

### Task 1 (BW-29): Send through the Graph API

**Files:**
- Modify: `src/wingman_leads/channels/base.py` (`ChannelError`, `SEND_FAILURES`)
- Create: `src/wingman_leads/channels/whatsapp_cloud.py`
- Modify: `src/wingman_leads/settings.py`, `src/wingman_leads/web/app.py` (`build_deps`), `src/wingman_leads/cli.py` (`serve` message), `src/wingman_leads/web/dashboard.py`
- Modify: `.env.example`, `docs/decisions.jsonl`
- Test: `tests/channels/test_whatsapp_cloud.py`, `tests/test_settings.py`, `tests/test_cli.py`, `tests/web/test_dashboard.py`, `tests/core/test_worker.py`

**Interfaces:**
- `ChannelError(reason: str)`: `.reason` in `SEND_FAILURES`; `str()` is the owner's sentence.
- `WhatsAppCloudChannel(token: str, phone_number_id: str, *, version: str, client: httpx.Client)`, `name = "whatsapp_cloud"`, `send_text(to, text) -> str` (the `wamid`).
- `Settings.whatsapp_access_token: SecretStr | None`, `whatsapp_phone_number_id`, `whatsapp_business_account_id: str | None`, `whatsapp_graph_version: str = "v23.0"`, `Settings.whatsapp_configured: bool`.
- Dashboard error codes `send_<reason>`; the routes re-render with the owner's text (502).

- [ ] **Step 1: Failing tests**
  - Channel: posts the right URL, JSON and bearer header, returns the `wamid`; each Meta error code maps to its reason; HTTP 401/429/5xx without a code; connect error → `unreachable`; read timeout → `timeout`; non-JSON or missing ID on 2xx → `unclear`; non-JSON 5xx → `unreachable`; token never in `str(error)` or logs.
  - Core with the channel: a send stores the `wamid` as `external_id`; a failed send stores nothing.
  - Settings: unset → not configured; blank values count as unset; token without phone ID (and the reverse, and business ID alone) → `ValidationError` with a sentence.
  - `serve`: half a configuration exits 1 with the sentence; full configuration registers `whatsapp_cloud`; none registers only `simulator`.
  - Dashboard: reply and draft send that hit `ChannelError` show the sentence, keep the text, leave the draft pending, store nothing.
  - Worker: an automatic send that raises `ChannelError` leaves the draft pending with "sending failed".
- [ ] **Step 2:** `uv run pytest -q` → new tests FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `uv run pytest -q && uv run ruff check . && uv run ruff format --check .` → green.
- [ ] **Step 5:** `.env.example` entries; decision-ledger entry; commit `BW-29: …`.

### Task 2 (BW-30): Signed webhook for inbound messages

**Files:** Create `src/wingman_leads/web/webhooks.py`, `tests/web/test_webhook.py`, `tests/web/payloads/*.json`; modify `settings.py` (`whatsapp_app_secret`, `whatsapp_verify_token`, in the same all-or-nothing group), `app.py` (include the router outside `require_login`), README note.

- [ ] Tests per BW-30's "Done when": handshake pass/fail; unsigned, wrongly signed, tampered → 403 without parsing; text → lead + message + scheduled draft; burst → one draft; repeat → no change; image → `other` routed to a person; other phone number ID → ignored and logged; status-only → 200, no change; storage error → 500; every other route still needs login.
- [ ] Implement: raw body HMAC with `hmac.compare_digest`; parse `entry[].changes[]` with `field == "messages"`; map types; commit per payload.

### Task 3 (BW-31): Delivery status

**Files:** Alembic migration `0004_delivery_status` (0003 is BW-29's `drafts.send_error`); modify `db/models.py`, `core/messaging.py` (simulator → `delivered`, others → `sent`), `web/webhooks.py` (statuses), `core/views.py` / `web/dashboard.py` / `desk.html` (ticks and failure sentence), `core/worker.py` or a new `core/delivery.py` (notify + waiting again); decision-ledger entry.

- [ ] Tests per BW-31's "Done when", plus migration up/down on SQLite (Postgres in CI if available).
- [ ] Implement forward-only status order (`sent < delivered < read`, `failed` wins); unknown `wamid` ignored.

### Task 4 (BW-32): Setup guide and staging go-live

- [ ] README "Connect WhatsApp", `deploy/README` settings notes, troubleshooting list.
- [ ] Staging run with a Meta test number; write-up and screenshots in the PR; ledger and README status line.
