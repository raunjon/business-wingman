# Wingman

**An AI that works your WhatsApp leads and sets you up to close.**

Wingman is an open-source, self-hosted lead assistant for businesses that sell over WhatsApp. It drafts replies from your own knowledge files, cites the entry behind every fact, and checks every price, date and link before anything goes out. A person approves each reply until that kind of question has earned automatic sending.

> Status: phase 1 of 6. The core assistant works end to end with a built-in simulator that plays the lead in your browser. Real WhatsApp comes in phase 2.

| Simulator: you play the lead | Lead page: the conversation, the draft and your choices |
|---|---|
| ![The simulator: a lead's three messages and the business's reply](docs/images/simulator.png) | ![A lead page with a draft reply, the reasons it needs a person, and Send and Edit buttons](docs/images/lead.png) |

![The queue of drafts waiting for you](docs/images/queue.png)

*Screenshots taken with `DRAFTER=fake`, which hands every draft to a person instead of calling Claude.*

## Quick start

You need [Docker](https://docs.docker.com/get-docker/) and a [Claude API key](https://console.anthropic.com/). It takes about five minutes.

```bash
git clone https://github.com/raunjon/business-wingman.git
cd business-wingman
cp .env.example .env
```

Open `.env` and fill in three values:

- `ANTHROPIC_API_KEY`: your Claude API key. To try Wingman without one, set `DRAFTER=fake` instead; every draft is then handed to a person.
- `DASHBOARD_PASSWORD`: the password you will log in with.
- `SESSION_SECRET`: any long random string, e.g. the output of `openssl rand -hex 32`.

Then start it:

```bash
docker compose up --build
```

This starts Postgres and Wingman, runs the database migrations and loads the example business, **EventCo** (a fictional host of singles evenings in Mumbai). When the log says `Uvicorn running`:

1. Open <http://localhost:8000> and log in with your `DASHBOARD_PASSWORD`.
2. Open <http://localhost:8000/simulator> in a second tab. Type as a lead would, e.g. *"when's the next event and how much?"*
3. About 20 seconds after your last message (Wingman waits in case you are still typing), a draft appears in the queue at <http://localhost:8000>. Open it: the reply box is filled with Wingman's suggestion. Press **Send** as it is, change it first, or write your own; **Handled outside the chat** clears it without sending. What you send shows up in the simulator.

Try a sensitive question too, such as *"is it safe to come alone?"*. Wingman never drafts an answer to those; it hands them to you.

### Without Docker

With [uv](https://docs.astral.sh/uv/) and Python 3.12, Wingman runs on SQLite:

```bash
uv sync
uv run wingman serve
```

`DATABASE_URL` in `.env.example` already points at a SQLite file in `./data`.

## Your own business

Wingman knows only what is in its knowledge folder. Copy an example and edit it:

```bash
cp -r examples/eventco knowledge
```

Set `KNOWLEDGE_DIR=./knowledge` in `.env` (git ignores `knowledge/`, so your business details never reach the repo). The folder has six files:

| File | What goes in it |
|---|---|
| `settings.yaml` | name, time zone, currency and how it is written, the assistant's opening disclosure, how long to wait for a lead to finish typing |
| `business.md` | who you are, who your customers are, how you sell, tone of voice, what you never say |
| `offerings.yaml` | what you sell: name, status (`current`, `upcoming` or `past`), date and place if any, price, payment link |
| `faqs.yaml` | common questions and their answers |
| `policies.md` | refunds, age limits, house rules |
| `categories.yaml` | the kinds of questions you get; `sensitive: true` ones always go to a person |

In the Markdown files, each `## ` heading starts a section that drafts can cite. [`examples/`](examples) has two complete folders: `eventco` (sells on a phone call) and `shopco` (a home bakery that takes orders in the chat).

Check a folder before you use it:

```bash
uv run wingman check ./knowledge
# or, with Docker:
docker compose run --rm app wingman check /app/knowledge
```

It lists every problem it finds, such as a price that isn't a number, a payment link that isn't https, or no offering marked `current`. To see what a running Wingman knows, open **View the knowledge base** on the Settings page: every entry with the id drafts cite (such as `offering:ev1`). After editing the files of a running Wingman, press **Reload** on the Settings page. If the new files have errors, Wingman shows them and keeps using the previous version. `wingman serve` won't start on a folder with errors.

### Offerings from your own system

If your events, prices or stock already live in another system, serve the offerings from it as JSON instead of keeping `offerings.yaml` up to date. Delete `offerings.yaml` and add the address to `settings.yaml`:

```yaml
offerings_url: https://shop.example.com/api/offerings
```

The endpoint returns a JSON list with the same fields as `offerings.yaml` (`id`, `name`, `status`, `starts_at`, `location`, `price`, `payment_link`, `details`); [`examples/api/eventco-offerings.json`](examples/api/eventco-offerings.json) is eventco's as JSON. Set `OFFERINGS_API_TOKEN` in `.env` if it needs one: Wingman sends it as `Authorization: Bearer <token>`. The address must be `https://` (`http://localhost` is allowed for development), and redirects are not followed.

Wingman fetches the offerings on start, on **Reload** and every `OFFERINGS_REFRESH_SECONDS` (5 minutes by default), so a price change reaches the next draft without anyone pressing Reload. They are checked like the file (`wingman check` fetches them too), and the knowledge version includes them, so every draft records exactly which offerings it was checked against. If a fetch fails (no answer within 5 seconds, an answer other than 200, invalid JSON, or offerings that fail a check), the previous version stays live and the Settings page shows why. Each accepted answer is saved (`OFFERINGS_SAVED_COPY`), so Wingman also starts while your API is down; with neither the API nor a saved copy, `wingman serve` won't start. Having both `offerings_url` and `offerings.yaml` is an error. Leave `offerings_url` out (or blank) to keep using `offerings.yaml`.

## Configuration

All settings come from `.env` (or the environment). [`.env.example`](.env.example) lists them with comments.

| Setting | Default | What it does |
|---|---|---|
| `ANTHROPIC_API_KEY` | | Claude API key. Not needed with `DRAFTER=fake`. |
| `DASHBOARD_PASSWORD` | *required* | Password for the dashboard. |
| `SESSION_SECRET` | *required* | Signs the login cookie. Any long random string. |
| `DATABASE_URL` | `sqlite:///./data/wingman.db` | SQLite or Postgres (`postgresql+psycopg://...`). `docker compose` sets its own Postgres address. |
| `KNOWLEDGE_DIR` | `./examples/eventco` | The knowledge folder. `docker compose` mounts it into the app read-only. |
| `WINGMAN_MODEL` | cheapest: `claude-haiku-5-5` | Starting Claude model for drafts: `claude-haiku-5-5`, `claude-sonnet-5-5` or `claude-opus-5-5`. A model chosen on the Settings page is stored in the database and takes over. |
| `WINGMAN_EFFORT` | `medium` | Starting effort: `low`, `medium` or `high`. Also changeable on the Settings page. |
| `DRAFTER` | `claude` | `claude`, or `fake` to run without an API key. |
| `NTFY_URL`, `NTFY_TOPIC` | | Optional [ntfy](https://ntfy.sh) push notification when a draft needs you. |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Where the dashboard is reachable; used in notification links. |
| `SIMULATOR_ENABLED` | `true` | Turns the built-in lead simulator on or off. |
| `WORKER_INTERVAL_SECONDS` | `2.0` | Seconds between background passes that draft replies to leads who have finished typing. |
| `AUTO_READY_MIN_DECIDED` | `20` | A category is offered for automatic sending once you have decided at least this many of its drafts... |
| `AUTO_READY_MIN_UNEDITED_RATE` | `0.9` | ...and sent at least this share of them unedited. |
| `OFFERINGS_API_TOKEN` | | Sent as a bearer token when `settings.yaml` sets `offerings_url`. |
| `OFFERINGS_REFRESH_SECONDS` | `300` | How often offerings from `offerings_url` are fetched again. |
| `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` | | Connect a number through Meta's WhatsApp Cloud API: all four, or none for the simulator only. Meta's webhook URL is `PUBLIC_BASE_URL` + `/webhooks/whatsapp`. |
| `WHATSAPP_BUSINESS_ACCOUNT_ID` | | The number's WhatsApp Business Account (optional for now). |
| `WHATSAPP_GRAPH_VERSION` | `v23.0` | Graph API version for every call. |
| `OFFERINGS_SAVED_COPY` | `./data/offerings.json` (`/data/offerings.json` in Docker) | Where the last accepted offerings are kept, for a start while the API is down. |

## How it works

1. A lead writes (in phase 1, through the simulator). Wingman waits until they stop typing, then drafts one reply to everything they said.
2. Claude writes the draft from the knowledge folder, labels the question's categories and cites each entry it used.
3. Checks run before you see it. Every price, date and link in the draft must match the entry it cites. A draft that fails a check, or touches a sensitive category, is marked as needing a person, with the reason.
4. You decide in the dashboard. Each category starts in approval mode. Once you have sent enough of its drafts unedited, the Settings page offers to send that category's replies automatically. You can switch it back at any time.

The design is in [docs/superpowers/specs](docs/superpowers/specs/2026-12-16-wingman-design.md), the phase 1 plan in [docs/superpowers/plans](docs/superpowers/plans/2026-12-16-wingman-phase-1-core.md), and every decision made while building it in [docs/decisions.jsonl](docs/decisions.jsonl).

## Coming next

1. ~~**Core with the simulator.**~~ Done.
2. **WhatsApp Cloud API**, a messaging API and webhooks for your own systems, sending by hand from the dashboard.
3. **Setup agent:** reads your WhatsApp templates and proposes your conversion path and the templates you are missing.
4. **Conversion path:** facts every lead must see, interest levels, a call list and briefs for hand-offs, conversion tracking.
5. **Evals, metrics and learning** from what converted.
6. **MCP server**, so you can ask Claude "who's warm today?"

Wingman uses the official WhatsApp Cloud API. It is not affiliated with or endorsed by WhatsApp or Meta.

## License

[MIT](LICENSE)
