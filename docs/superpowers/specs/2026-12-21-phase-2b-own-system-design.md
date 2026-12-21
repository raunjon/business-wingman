# Phase 2b: work through a business's own system — design

*Short design. Epic BW-33 (tickets BW-34 to BW-37; BW-38 held). Date: 2026-12-21.*

## Intent and why

Some businesses already run their own system in front of their WhatsApp number: it receives
Meta's webhook, sends through a provider, keeps the history and runs flows. Phase 2b lets such a
business use Wingman as the conversation layer. The system passes leads' messages in, Wingman
drafts and people approve in Wingman's Desk, approved replies go back to the system to deliver,
and Wingman reports what it learns about each lead. Everything stays generic and open source:
no business's names or rules in Wingman.

## Decisions (owner, 2026-12-21; ledger 60 to 65)

- The business's system owns the conversion path. Wingman converses and reports insights; it
  sends no templates or payment links for such a business.
- Wingman talks only to that system, never to the provider behind it.
- A reply goes out the way its lead came in: `whatsapp_cloud` leads through the Cloud API,
  `relay` leads through the relay webhook. Never both.
- Event webhooks always go to the system, however a reply was delivered.
- People approve in Wingman's Desk; an approval API is later (BW-38).
- Built on the epic branch `BW-33`, tickets stacked in order, each with its own PR.

## Goals

- **Messaging API (BW-34):** an API key; the system passes in lead messages and records the
  messages it sent itself.
- **Relay channel (BW-35):** approved replies to `relay` leads are posted, signed, to the
  system's webhook; the system reports delivery statuses back.
- **Event webhooks (BW-36):** signed, retried events from an outbox written in the same
  transaction as the change.
- **Insights (BW-37):** the drafter reports signals about each lead with the lead's own words as
  evidence; shown on the Desk and sent as `lead.insight` events.

## Non-goals

- An approval API (BW-38), templates, Wingman's own conversion path (phase 4), the MCP server.
- Several API keys, several event subscribers, per-event filters.
- Retrying a failed relay send automatically.

## Anti-goals

- Any `/api/` route answering without the key, or the key opening the dashboard.
- One reply sent both through the Cloud API and the relay.
- An event lost, or sent for a change that rolled back.
- Logging message text, lead ids, request bodies, keys or secrets.
- A signal whose quote is not in the lead's own messages.

## Design

### Messaging API (BW-34)

`web/api.py` mounts `/api/` only when `WINGMAN_API_KEY` is set (at least 32 characters). A
middleware checks `Authorization: Bearer <key>` in constant time before anything else, so a
request without the key never has its body read. Errors are JSON:
`{"error": {"code", "message", "problems"?}}` (401 `unauthorized`, 404 `not_found`,
409 `message_id_conflict`, 422 `invalid_request`, 500 `storage_failed`). The OpenAPI document
(`/api/openapi.json`) covers only the API.

- `POST /api/messages/inbound` → `MessagingCore.receive_inbound` on channel `relay`.
  `kind` is `text` (needs `body`) or `other` (stored as `[label]`, answered by a person).
- `POST /api/messages/outbound` → `MessagingCore.record_outbound`: stores an outbound message
  with `sender="api"` and an optional `template` name (new column, migration 0006). It counts
  as the owner replying to everything the lead wrote up to `sent_at`: pending drafts covering
  only those messages become `replied_by_owner`, the answered watermark moves up, and the
  scheduled draft is cancelled unless the lead wrote after `sent_at`. The 24-hour window is
  untouched. An unknown lead is created with nothing scheduled.
- Both answer `{lead_id, message_id, duplicate}`; a repeat answers the same ids. A message id
  already stored for another lead or the other direction is a 409, checked before anything is
  written. A `sent_at` in the future counts as now.
- `RelayChannel` is registered always; until BW-35 its `send_text` raises
  `ChannelError("no_relay")`, so the owner is told to answer from their own system and an
  automatic send falls back to the queue.

### Relay channel (BW-35)

`RelayChannel(send_url, secret, client)` posts `{lead, text, message_id, draft_id,
idempotency_key}` to `RELAY_SEND_URL`, signed with `X-Wingman-Signature-256` (HMAC-SHA256 of
`timestamp.body` with `RELAY_SECRET`) and `X-Wingman-Timestamp`. A 2xx with the system's message
id is accepted and the id stored; anything else is a `ChannelError` (as BW-29). The system
reports statuses on `POST /api/messages/{id}/status`, applied by `core.delivery` with the same
forward-only rules and owner alert as BW-31.

### Event webhooks (BW-36)

An `events` outbox table, written in the transaction that makes the change. A worker posts due
events to `EVENTS_URL`, signed like the relay, with a unique event id, retrying with backoff for
24 hours before marking them dead (shown on the Settings page). Events: `lead.created`,
`message.received`, `message.sent`, `message.status_changed`, `draft.needs_approval`,
`draft.decided`; `lead.insight` arrives with BW-37.

### Insights (BW-37)

The drafter's output gains `signals`: type (`interested`, `ready_to_book`, `objection`,
`not_interested`, `asked_for_a_person`, `wants_a_call`), strength (`weak`, `clear`), an
objection kind, and a verbatim quote that must appear in the lead's messages (checked in code;
otherwise dropped). Stored per lead with the message it came from; the latest per type is the
lead's view, shown quietly on the Desk; a new or changed signal emits `lead.insight`.

## Testing

Every ticket test-first with the fake drafter and stub receivers (`httpx.MockTransport`); no
network. The plan lists each ticket's tests.
