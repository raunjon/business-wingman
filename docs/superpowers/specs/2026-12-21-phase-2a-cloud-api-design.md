# Phase 2a: real WhatsApp through the Cloud API — design

*Short design. Epic BW-28 (tickets BW-29 to BW-32). Date: 2026-12-21.*

## Intent and why

Phase 1 runs end to end against the built-in simulator. Phase 2a connects Wingman to a real
WhatsApp number through Meta's official WhatsApp Cloud API, next to the simulator, so a
self-hosting business can go live with a Meta app, a dedicated number and Wingman. Per D5 the
running service uses its own thin Graph API client with a system-user token; Meta's MCP is only
for the one-time setup.

## Goals

- Replies the owner or the assistant sends reach the lead's WhatsApp (BW-29).
- Leads' WhatsApp messages arrive through a signed, verified webhook (BW-30).
- Each sent message shows sent, delivered, read or failed, and a late failure reaches the owner
  (BW-31).
- A business can connect a number from the README alone; staging proves it with a Meta test
  number (BW-32).

## Non-goals

- Templates (listing, sending, reaching a lead after 24 hours), media download, reactions,
  typing indicators, read receipts sent by Wingman, Meta's coexistence mode.
- Wingman's own messaging API and outgoing webhooks.
- A `whatsany` relay channel (the webhook must stay usable by one; see BW-30).

## Anti-goals

- Any code other than `MessagingCore.send_text` calling a channel's `send_text`.
- The access token, app secret or verify token appearing in logs, error text or the dashboard.
- A failed send storing an outbound message, or showing the owner a server error.
- Automatic retries of a send whose outcome is unknown (a timeout): a retry can message the lead
  twice. The owner decides.
- Unsigned or wrongly signed webhook bodies being parsed at all.
- Any route other than the webhook becoming public.

## Design

### Channel `whatsapp_cloud` (BW-29)

`channels/whatsapp_cloud.py` holds `WhatsAppCloudChannel(token, phone_number_id, version,
client)`, an implementation of the existing `Channel` protocol. `send_text(to, text)` posts

```json
{"messaging_product": "whatsapp", "recipient_type": "individual", "to": "<wa_id>",
 "type": "text", "text": {"preview_url": false, "body": "<text>"}}
```

to `https://graph.facebook.com/<version>/<phone_number_id>/messages` with
`Authorization: Bearer <token>`, a 10-second timeout (5 to connect), and returns
`messages[0].id` (the `wamid…`), which the core stores as the message's `external_id`.

**Failures** raise `ChannelError(reason)`, defined in `channels/base.py` so every channel
shares it. `reason` is a short stable code; `str(error)` is a plain sentence for the owner from
`SEND_FAILURES`, also in `channels/base.py`. Meta's error codes map to reasons:

| Reason | When | Meta codes |
|---|---|---|
| `window_closed` | Meta's own 24-hour clock says the window has closed | 131047 |
| `cannot_receive` | The number can't receive the message (not on WhatsApp, blocked, unsupported) | 131026, 131021 |
| `not_allowed` | A test number messaging someone outside its allowed list | 131030 |
| `token` | Token invalid, expired, or lacking permission | 190, 10, 200–299, HTTP 401 |
| `rate_limited` | Throughput, pair, spam or app rate limits | 4, 80007, 130429, 131048, 131056, HTTP 429 |
| `blocked` | Account restricted or locked, policy block | 368, 131031 |
| `unreachable` | Failed before the request left, or Meta answered 5xx: not sent | connect errors and timeouts, pool timeout, proxy and local protocol errors, 5xx without a known code |
| `timeout` | Sent, no answer in time: outcome unknown | read and write timeouts |
| `unclear` | The connection broke after sending, or Meta's answer can't be read: outcome unknown | read, write, close and remote protocol errors; non-JSON or malformed 2xx |
| `refused` | Any other Meta error | everything else |

The log line names the reason, HTTP status, Meta's code and subcode and `fbtrace_id`, never the
token, the request body or the lead's text.

**Settings** (`.env`): `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`,
`WHATSAPP_BUSINESS_ACCOUNT_ID`, `WHATSAPP_GRAPH_VERSION` (default `v23.0`). Blank counts as unset.
With all unset, Wingman runs simulator only, as today. Setting any of them requires the token
and the phone number ID; half a configuration fails settings validation, and `wingman serve`
prints the sentence and exits 1. The business account ID isn't needed to send; it is read now
for setup checks and templates later. BW-30 adds `WHATSAPP_APP_SECRET` and `WHATSAPP_VERIFY_TOKEN` and makes all four (token, phone number ID, app secret, verify token) required together, so a number can't be set up to send with no way to receive.

`build_deps` registers `whatsapp_cloud` next to `simulator` when configured.

**Dashboard:** both composer routes catch `ChannelError` and render the lead page again with the
sentence and the owner's words kept in the box (status 502), like a superseded send keeps them.
The draft stays pending. An automatic send that fails queues the draft for the owner as before,
and now also saves the sentence on the draft (`drafts.send_error`, migration 0003), which the lead
page shows as an alert; when the outcome is unknown (`timeout`, `unclear`) the notification says
the reply may have reached the lead, so approving it again isn't a blind duplicate.

### Webhook (BW-30)

`/webhooks/whatsapp`, public. `GET` answers Meta's handshake when `hub.verify_token` matches.
`POST` checks `X-Hub-Signature-256` (HMAC-SHA256 of the raw body with `WHATSAPP_APP_SECRET`,
constant-time) before parsing; then each `messages` change for the configured phone number ID
becomes `receive_inbound(channel="whatsapp_cloud", external_lead_id=<wa_id>,
external_message_id=<wamid>, ...)`. Text keeps its body, button and list replies their title;
everything else is `kind="other"` with a label like `[image]`. Errors answer 500 so Meta retries;
the core already drops repeats by message ID. A relay that forwards Meta's body unchanged and
signs it with its own secret works by setting that secret.

### Delivery status (BW-31)

Outbound messages gain `delivery_status` (`sent`, `delivered`, `read`, `failed`),
`delivery_status_at`, `delivery_error_code`, `delivery_error`. Simulator messages are stored as
`delivered`. Status entries in the webhook find the message by `wamid` and only move forward
(sent → delivered → read); `failed` always wins; unknown IDs are ignored. A failure notifies the
owner (ntfy) and puts the lead back in the waiting list; a failed reply doesn't count as a
response for timing. The lead page shows quiet ticks and the failure sentence.

### Connect a number (BW-32)

A README "Connect WhatsApp" section (Meta app, IDs, system user and permanent token, webhook URL
`PUBLIC_BASE_URL/webhooks/whatsapp`, verify token, `messages` subscription, troubleshooting),
`deploy/README` notes, and a staging run with a Meta test number written up in the PR.

## Testing

The Graph API is stubbed with `httpx.MockTransport`; webhooks use recorded Meta payloads signed
in the test. BW-32 is the only end-to-end run against Meta.
