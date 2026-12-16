# Wingman — design

*An AI that works your WhatsApp leads and sets you up to close. Status: approved; phase 1 in progress. Date: 2026-12-16.*

**Naming:** product and GitHub repo **Wingman** (`wingman`). "wingman" and "wingman-ai" are taken on PyPI, so the Python package is `wingman_leads` (PyPI `wingman-leads`, free as of 2026-12-16). Per Meta's brand rules, "WhatsApp" stays out of the name and appears only in descriptions ("for WhatsApp").

## 1. Intent and why

**Wingman** is an open-source, self-hosted **WhatsApp lead assistant that any business can run**. A business adds its API keys, fills in a set of knowledge files, and the assistant starts handling the leads that message its WhatsApp number:

1. **Answers leads' questions** from the business's knowledge files. A human approves each reply at first; each *type* of question becomes automatic once its drafts are reliably sent unedited.
2. **Moves each lead along the business's own conversion path**, which is built from the business's approved WhatsApp templates. Some businesses close on a human step (an events business may close on a phone call, so the assistant prepares the owner for it); others expect the assistant itself to close (send the payment link, confirm the order).
3. **Is the gateway for the business's WhatsApp number.** Every message — from the assistant, from a person in the dashboard, or from the business's own systems through the assistant's API — goes through it, so it sees every conversation and every conversion.
4. **Measures and learns.** It records what happened to every lead, shows what converts, and suggests improvements that a human approves.

**Why it exists:**

1. **Small businesses lose WhatsApp leads to slow, inconsistent replies.** Ad leads ask the same questions, miss key facts (price, date, that it is paid), and go cold while the owner is busy. Answering fast and accurately, without letting an AI say something wrong, is the core value.
2. **It shows AI deployed into a real business, end to end:** integration with real systems (WhatsApp Cloud API, a business's templates and own systems), an agent that onboards a new business by reading its systems, LLM work with evals, deliberate human-in-the-loop design, and honestly measured impact.
3. **Its first deployment is a real events business** whose leads arrive from click-to-WhatsApp ads and close on a phone call. Results will be reported from measured data, not estimates.

**Company-agnostic is a hard rule.** Nothing specific to any business is in the code. A real deployment is one configuration (kept private); the public repo ships fictional example configurations.

## 2. Goals

- **G1. Configure with files.** A business sets up with API keys (`.env`) and a folder of knowledge files (§6.2). Editing a file and reloading changes behaviour; a `check` command validates the files and says what is missing or inconsistent.
- **G2. Draft and approve.** Every inbound message gets a drafted reply that cites the knowledge entries it used. The owner sees it on their phone and chooses **Send**, **Edit**, **Reply myself**, or **Handled outside WhatsApp** (e.g. a call).
- **G3. Earned automation.** Each question category, and each conversion action (e.g. "send payment link"), starts in approval mode. The dashboard shows per-category/per-action stats (drafts, % sent unedited) and suggests switching to automatic past a threshold; the owner flips the switch and can switch it back.
- **G4. Conversion path from templates.** The business's path is a configured sequence of stages (e.g. an events business: welcome → engaged → call → payment link → ticket; a shop: welcome → quote → payment link → order confirmation). Stages are tied to the business's approved WhatsApp templates. Each stage is either a **human step** (e.g. a call: the assistant prepares a brief) or an **assistant step** (e.g. send the payment link, subject to G3), in any order: an events business may have a human call in the middle and assistant steps after it; a shop may have no human step at all.
- **G5. Setup agent.** A Claude agent that reads every template on the business's WhatsApp account, works out what each is for, proposes the conversion path in the config files, finds gaps against a standard set (welcome, payment link, order/booking confirmation, thank you, reminder), and drafts missing templates. Nothing is written to config or submitted to Meta without the owner's approval.
- **G6. Required facts.** The business configures facts every lead must have seen before a given stage (e.g. for an events business: the event date, the price, and that it is a paid, ticketed event, which leads often miss on the ad). The assistant tracks which each lead has seen and works missing ones into replies.
- **G7. Interest and lead list.** The model extracts signals from each conversation, each backed by a verbatim quote; configurable rules turn them into an interest level (warm / cool / cold) with reasons. The lead list is ordered by interest and recency. For hand-off businesses it is the call list.
- **G8. Hand-off brief** (when the path has a human step). Per lead: what they said about themselves, what they asked and were told, objections in their own words, which required facts they have seen, interest level with reasons, a suggested opening line, and a notes box for the owner.
- **G9. Conversion tracking.** A lead counts as **converted when the path's confirmation template is sent** to them (a ticket, a payment confirmation or an order confirmation). Because all sending goes through the gateway, this is recorded automatically. A **mark converted** action exists in the API and dashboard for confirmations sent some other way. Hand-off outcomes (converted / maybe / not interested / no answer, plus reason) are recorded too.
- **G10. Messaging API, webhooks and dashboard** (§6.6). Businesses with their own systems integrate through the API and outgoing webhooks; businesses without them use the dashboard, including sending messages and templates by hand.
- **G11. Measurement** (§8) and **G12. Evals** (§9).
- **G13. Learning, in this order** (owner's choice): **A.** insights — what questions, objections and signals appear in conversations that converted versus not, shown with counts; **C.** suggested changes to interest rules based on what converted, applied only when the owner approves; **B.** later, replies that led to conversions used as examples for drafting.
- **G14. Runs for anyone.** `git clone` → keys + knowledge files → `docker compose up`. A built-in **simulator** (a web page that plays the lead) lets people try it without a WhatsApp account.
- **G15. Own MCP server** (last phase): a thin layer over the messaging API, so an owner can ask Claude "who's warm today?" or "send Priya the payment link", governed by the same rules.

## 3. Non-goals (this project)

- More than one business per installation (owner's choice). Code is organised so adding it later is not a rewrite (business config loaded through one object, not globals), but no tenants, roles or per-business keys now.
- Payment follow-ups and Meta Ads analysis: separate future projects.
- Integrations with a particular business's own systems: they use the messaging API and webhooks like any other system.
- Messaging people who never wrote first (marketing templates, opt-in rules).
- Taking payments inside the assistant. It sends the business's payment link; payment happens on the business's provider.
- A native mobile app. The dashboard is mobile-first web.
- A vector database / RAG (D3).
- Group chats, voice notes, images in: passed to a human as `needs_human`.
- Languages other than English this phase (§11a).

## 4. Anti-goals (failure even if it technically works)

- **Never rejects or ignores a lead.** Interest only *orders* the list; every message gets a reply, drafted or human. (Encodes the owner's "benefit of the doubt" rule.)
- **Never states a fact it cannot source.** Dates, prices, links, venues and policies come only from the knowledge files. A draft whose date, price or link does not match its source is blocked.
- **Never takes a high-stakes action on its own before it has earned it.** Sending a payment link or a closing template is an action under G3, starting in approval mode.
- **Never handles the trust conversation.** Configurable sensitive categories ("is this for me?", safety, complaints, anything emotional) always go to a human.
- **Never submits templates to Meta or rewrites config without approval.** The setup agent proposes; the owner approves.
- **Never judges people by their social profiles.** No profile lookup or photo analysis; the brief only has a notes box for the owner's own checks.
- **Never risks the business's number.** Official WhatsApp Cloud API only; no unofficial WhatsApp Web automation or third-party wrappers of it.
- **Never leaks real customer data into the public repo.** Real data stays in the installation's database; repo samples are synthetic.
- **Never pretends to be a person.** Replies speak as the business; asked if it is a bot, it says so (wording configurable).
- **Never lets a channel bypass the rules.** The bot, dashboard, API and MCP all send through one internal layer, so window rules, approval modes, logging and conversion tracking cannot be skipped.

## 5. Approaches and key decisions

**Service approach (owner chose A):**

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | **Python service** (FastAPI, Anthropic SDK, Postgres) | Strongest ecosystem for LLM work and evals; easy for contributors to run. |
| B | Rails service | Fast to build CRUD and the dashboard, but thinner AI and eval tooling. |
| C | TypeScript service | Good Cloud API libraries, but less natural for evals and data work. |
| — | n8n + vector DB | Ruled out: hard to test and eval; a workflow export does not demonstrate engineering. |

**Decisions (each logged in the decision ledger, §10):**

- **D1. Human approval first, automation earned** per category and per action (owner's choice).
- **D2. Conversion path is configuration**, built from the business's templates; human hand-off and assistant close are both first-class (owner's direction).
- **D3. No RAG.** A small business's knowledge fits in the prompt; send it as a cached system prompt. Revisit if a deployment's knowledge exceeds a configured size. *(Builder's call.)*
- **D4. The model extracts, rules decide** for interest: signals with verbatim quotes from the model; versioned rules in config compute the level. Explainable and editable without code.
- **D5. Our own Cloud API client at runtime; Meta's MCP for setup** (owner agreed). Meta's official WhatsApp Business Tools MCP (beta, signs in with a person's Meta login) is documented as the easy way to do the one-time Meta setup: number, webhook, system access token. The running service uses its own thin client with the system token, because it must run unattended, must not depend on a beta interface, and needs full control of window rules, retries and logging.
- **D6. The assistant is the gateway** for the number (owner's direction): all sending goes through it, which makes conversion tracking and learning complete.
- **D7. One business per installation** (owner's choice).
- **D8. Learning order A → C → B** (owner's choice), every behaviour change approved by the owner, counts always shown (conversion samples per offering are small).
- **D9. Our own MCP last**, as a thin layer over the API (owner agreed).

## 6. How it works

### 6.1 Components

```
 Leads ──WhatsApp──▶ Cloud API ──webhook──▶ ┌──────────────────────────────┐
 Simulator page ───────────────────────────▶│ Channel adapters             │
                                            └──────────────┬───────────────┘
                                                           ▼
 Business systems ──REST API──▶ ┌──────────────────────────────────────────┐
 Dashboard (owner) ───────────▶ │ Messaging core (one path for every send)  │
 MCP (last phase) ────────────▶ │ window rules · approval modes · logging  │
                                │ conversion tracking · outgoing webhooks  │
                                └──────┬──────────────────────┬────────────┘
                                       ▼                      ▼
                          Assistant pipeline (Claude)    Postgres store
                          classify · draft · cite ·            │
                          signals · next path step        Metrics · insights
                          deterministic checks            · rule suggestions
                                       │
                         auto (earned + checks pass) or approval queue → notify owner

 Setup agent (CLI/dashboard): reads templates + knowledge files → proposes path,
 gaps, template drafts → owner approves → config written / templates submitted
```

- **Channel adapters:** `whatsapp_cloud` (webhook in, Graph API out, delivery statuses) and `simulator`. Same interface.
- **Messaging core:** the only code that sends. Enforces the 24-hour window, approval modes, logging, conversion detection, and emits outgoing webhooks.
- **Assistant pipeline:** §6.3.
- **Notifier:** interface; default [ntfy](https://ntfy.sh) (open source, self-hostable, phone apps). *(Builder's call.)*
- **Hosting:** one machine (an always-on home machine is enough), `docker compose` (app + Postgres); public HTTPS for the webhook via a tunnel (e.g. Cloudflare Tunnel). Any host works.

### 6.2 Knowledge files

One folder per installation (path set in `.env`). Prose where people write prose, YAML where the code needs structure. *(Exact file split is the builder's call; this is the intended shape.)*

| File | Holds | Written by |
|---|---|---|
| `business.md` | who the business is, audience, tone of voice, what it never says | owner |
| `offerings.yaml` | what is sold: name, date/time if any, location, price, payment link, status (`current`, `past`) | owner |
| `faqs.md` | questions and answers | owner |
| `policies.md` | refunds, age limits, rules | owner |
| `categories.yaml` | question categories, which are sensitive (always human) | owner, seeded by `init` |
| `path.yaml` | conversion stages, the template for each, required facts per stage, ending (`handoff` or `close`), the confirmation template that marks a conversion, ad id → offering mapping | setup agent proposes, owner approves |
| `templates.yaml` | the account's templates: name, purpose, category, variables and where their values come from | setup agent, refreshed on demand |
| `signals.yaml`, `rules.yaml` | interest signals and the rules that score them (versioned) | owner, with approved rule suggestions |

`.env` holds the Anthropic API key, WhatsApp system token, phone number id, business account id, webhook verify token and app secret, the API key for the assistant's own API, and the dashboard password.

**Reload:** a dashboard button and `reload` command re-read the files after validating them; invalid files are rejected with a clear error and the previous version stays live. **Check:** `check` validates files against each other (e.g. every template named in `path.yaml` exists and is approved; every offering has the fields its required facts need).

### 6.3 Inbound message lifecycle

1. Webhook in: verify `X-Hub-Signature-256`; drop duplicates by message id.
2. Store; ensure the lead exists; link it to an offering (§6.5).
3. Debounce a burst of messages (default ~20 s) into one batch.
4. One structured Claude call returns: categories (from `categories.yaml`, or `other`), draft reply, citations, required facts covered, signals with verbatim quotes, suggested next path step (e.g. "send payment link template"), and `needs_human` with a reason. Invalid output → retry once → `needs_human`.
5. Deterministic checks: citations exist; every date, time, price and link in the draft matches its source (understands `₹1500`, `Rs 1500`, `1.5k`, "this Sat" resolved against the message time); no URL or phone number not in the knowledge files; sensitive categories → `needs_human`.
6. Route: auto-send only if **every** category on the draft and any proposed action are in automatic mode, all checks pass, and `needs_human` is false. Otherwise queue for approval and notify.
7. Owner actions: **Send**, **Edit** (records the edit), **Reply myself** (typed in the dashboard, sent through the core), **Handled outside WhatsApp** (records it; counts as a response for timing). Mixed-category drafts count once per category in stats.
8. **When nobody approves in time** *(builder's call)*: reminders escalate (default: notify at once, again after 15 min, then 1 h). An optional **holding reply** written by the owner in `business.md` (e.g. "Thanks! We'll get back to you shortly") is sent automatically after a configurable delay (default off; e.g. 10 min) if nothing has been approved. It is fixed text the owner wrote, so it is pre-approved and needs no earning. Metrics report the first holding reply and the first real answer separately, so holding replies cannot flatter response time.
9. **24-hour window:** free-form text only within 24 hours of the lead's last message. After that, only approved templates; the assistant may propose a configured follow-up template (an action under G3), otherwise the item shows as expired.

### 6.4 Conversion path

*(Refined after review; builder's calls.)*

- `path.yaml` is an ordered list of stages. Each stage has: an entry condition (signals, or an event such as "previous stage's template sent" or "human step outcome = positive"), the template to send (if any), the required facts before it, and its kind: **human** or **assistant**. Kinds can be mixed in any order.
- **Human stage** (e.g. call): the lead appears on the lead list with a brief (G8). The owner records the outcome; a positive outcome moves the lead to the next stage, others keep it or close it as lost.
- **Assistant stage** (e.g. payment link): the assistant proposes the action with the template's values filled from the offering — approval mode until earned (G3).
- **Payment received:** payment happens on the business's provider. The business's system calls `POST /leads/{id}/events` with `payment_received` (or the owner presses **Mark paid** in the dashboard). That moves the lead to the confirmation stage, and the assistant sends the confirmation template (ticket / order confirmation), with values supplied in the call or the dashboard. Connecting a payment provider's own webhooks directly is out of scope.
- **Converted** = the confirmation template was sent through the core, or someone used **mark converted** (for confirmations sent outside the assistant). Fires `lead.converted`. A business without its own system uses **Mark paid → send confirmation** in the dashboard, which still records conversions automatically.
- **Required facts** nudge the drafter and are shown on the brief. They **block** only an assistant stage that asks for money (e.g. payment link): the action stays in approval with a warning until the facts have been sent. "Seen" means sent to the lead and delivered (WhatsApp delivery status); acknowledgment is not required.

### 6.5 Linking a lead to an offering

In order: owner's assignment (always wins) → the click-to-WhatsApp ad referral on the first message, mapped in `path.yaml` → the model's inference (shown as suggested until confirmed) → the offering marked `current`. One active offering per lead; the owner can move a lead (e.g. to the next event) and history is kept.

### 6.6 Messaging API, webhooks, dashboard

- **REST API** (API-key auth, documented with OpenAPI): send text, send template with values, list templates, list/read leads and conversations, approve/edit a draft, mark converted, record hand-off outcome, get metrics. Every endpoint goes through the messaging core. The MCP (G15) will wrap these, so anything an owner could ask Claude to do must exist here first.
- **Outgoing webhooks** (HMAC-signed, retried): `lead.created`, `message.received`, `message.sent`, `lead.interest_changed`, `lead.converted`, `draft.needs_approval`.
- **Events endpoint:** `POST /leads/{id}/events` for business events (`payment_received`, `cancelled`, custom ones named in `path.yaml`).
- **Dashboard** (mobile-first, server-rendered; single owner login): approval queue, conversations, send a message or template by hand, lead list and briefs, mark converted and outcomes, automation switches, setup agent results and approvals, metrics and insights, rule suggestions.

### 6.7 Setup agent

A Claude agent run from the CLI (`setup`) or the dashboard. Tools: list the account's templates (Graph API), read the knowledge files, propose file changes (as a diff), draft templates.

1. Reads all templates and their status, categories and variables.
2. Labels each with a purpose and proposes `templates.yaml` and the stages of `path.yaml`, including which template marks a conversion.
3. Compares against a standard set (welcome, payment link, order/booking confirmation, thank you, reminder, follow-up) and drafts missing ones, with suggested category and variables, and a note that Meta may re-categorise them (which changes cost).
4. Owner approves each proposed change and each template draft. Approved drafts can then be submitted to Meta through the API; their approval status is tracked.

### 6.8 Learning

- **A. Insights:** per offering and overall, how often each category, signal and objection appears in converted versus not-converted leads, always with counts and a "small sample" warning below a threshold.
- **C. Rule suggestions:** when a signal's conversion rate diverges from what the rules assume, propose a change to `rules.yaml` with the evidence; the owner accepts or rejects; accepted changes bump the rules version.
- **B. Examples (later):** replies that preceded conversions are offered to the drafting prompt as examples; owner opts in.

## 7. Data

Postgres. Indicative tables: `leads`, `messages` (direction, sender: assistant / owner / api, template name if any, timestamps, WhatsApp ids, delivery status), `drafts` (text, citations, categories, proposed action, checks, model, prompt version, tokens, status, edited + final text), `signals`, `interest_snapshots` (level, reasons, rules version), `path_progress` (lead, stage, entered_at), `conversions`, `handoff_outcomes`, `automation_settings`, `rule_suggestions`, `template_drafts`, `webhook_deliveries`, `events_log` (append-only).

**Provision for importing history** *(owner's direction)*: every lead and message records its `source` (`live`, `simulator`, or an import name), so past conversations can be imported later without schema changes and kept out of live metrics. The importer itself is not built now.

Privacy: real data lives only in the installation's database. Commands export or delete everything for one lead. Logs never print message bodies or phone numbers.

## 8. Measurement

| Metric | Definition |
|---|---|
| First-response time | lead's first message → first real answer sent or outside handling logged (median, p90), per offering; holding replies reported separately |
| Owner handling time | notification → owner action on a draft |
| Unedited-send rate | drafts sent without edits ÷ approved drafts, per category and action |
| Automation rate | messages sent automatically ÷ all messages sent |
| Required-fact coverage | % of leads who had seen all required facts before the hand-off or close stage |
| Conversion | conversations → converted, per offering, with counts |
| AI cost | token cost per conversation and per conversion |

Baseline: per-offering totals from before the assistant (e.g. from Ads Manager and sales records) can be imported, so the dashboard shows before/after with sample sizes. CSV export for write-ups.

## 9. Evals

- **Public set** (repo, synthetic, for both example businesses): each category, sensitive questions, missing required facts, stale-date and wrong-price traps, bursts, non-text messages, out-of-window cases, close-path actions; each labelled with expected categories, `needs_human`, proposed action, required facts, forbidden content.
- **Setup agent set:** example template sets with known purposes and gaps; scores labelling accuracy and gap detection.
- **Private set** (git-ignored, never committed): real, anonymised conversations from a deployment, labelled by its owner. Starts from live traffic after launch; past history is imported later (§14).
- **Scores:** category accuracy; sensitive-case escalation recall (target 100%); fact-check pass rate; citation validity; action-proposal accuracy; interest agreement with owner labels.
- `make eval` runs against the live model and writes a dated report; public-set reports are committed so the repo shows quality over time. Unit tests use a fake model and run in CI without an API key.

## 10. Repository and write-up

- Public GitHub repo. README leads with the problem, the setup agent and results, then how to run it.
- Decision record (`docs/decisions.md`) backed by an append-only `decisions.jsonl` ledger.
- `examples/`: two fictional businesses — an events business that closes by **hand-off** and a shop or service that **closes in chat** — so the repo runs out of the box and proves the design is general.
- `docs/setup.md`: Meta setup (with the Meta MCP route), tunnel, ntfy, knowledge files, first run.
- License: MIT *(builder's call; owner may change)*.

## 11. Constraints

- Python 3.12+, FastAPI, Anthropic SDK, Postgres, docker compose; mobile-first server-rendered dashboard.
- Recovers cleanly after a restart (queued drafts, pending sends and webhook deliveries survive).
- WhatsApp Cloud API rules: 24-hour window, templates outside it, signature verification, idempotent webhooks.
- No secrets in the repo; `.env.example` only.

### 11a. Language and formats *(owner's answer)*

English, often informal, with prices like `₹1500` and relative dates like "this Sat". Reply tone is configurable in `business.md`. Messages detected as non-English go to a human. Other languages: later.

### 11b. Timeline and first deployment *(owner's answer)*

No hard deadline. The first deployment goes live on a **dedicated number** on the Cloud API, so an existing number can stay on the WhatsApp Business app (Meta's coexistence mode may be tried later). Click-to-WhatsApp ads point to the dedicated number.

## 12. Build phases

1. **Core with the simulator:** knowledge files + `check`/`reload`, receive → draft → checks → approve/edit/reply → send, approval modes, dashboard basics.
2. **WhatsApp Cloud API**, messaging API, outgoing webhooks, manual send in the dashboard.
3. **Setup agent:** template reading, path proposal, gap drafts, approvals, submission.
4. **Conversion path:** required facts, interest rules, lead list, hand-off briefs and outcomes, assistant close, conversion tracking.
5. **Evals, metrics and learning** (A, then C, then B).
6. **Own MCP server** over the API.

Each phase ends usable and with its decisions logged. *(Builder's call:)* this order puts the setup agent early because it is what makes the assistant easy for a new business to adopt. If a live deployment needs the lead list and briefs before phase 4 starts, phase 4 moves ahead of phase 3, since they carry most of the business value.

## 13. Left to the builder

Library choices within the stack, exact file split and schema of the knowledge files, database schema, prompt wording, thresholds and debounce defaults, default model ids, test structure — each recorded in the decision ledger.

## 14. Later (not designed here)

- Connecting a deployment's own systems through the API and webhooks.
- **History importer** (owner's direction): import past conversations from WhatsApp chat exports and an existing CRM, merge them per lead, remove names and numbers, and load them with `source` set. Feeds the private eval set and the before/after baseline. To be done when the first deployment is connected.
- Several businesses per installation.
- Payment follow-ups; Meta Ads analysis.
- Messaging people who never wrote first; other languages.
