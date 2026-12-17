# Wingman Phase 1 (Core + Simulator) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A self-hosted Python service where a lead chats through a built-in simulator, Claude drafts a sourced reply from the business's knowledge files, deterministic checks vet it, and the owner approves, edits, replies or marks it handled from a mobile-first dashboard. Each question category can be switched to automatic.

**Architecture:** FastAPI app with a background worker thread. Inbound messages go through one `MessagingCore` that dedupes, debounces and is the only code that sends. The worker drafts with Claude (structured output, cached knowledge prompt), runs fact checks, and routes to auto-send or the approval queue. State lives in Postgres via SQLAlchemy 2 (SQLite in unit tests). Knowledge is a folder of YAML/Markdown files, validated and hot-reloaded.

**Tech Stack:** Python 3.12, uv, FastAPI, Jinja2 + htmx, SQLAlchemy 2 + Alembic, Postgres 16, Pydantic 2 + pydantic-settings, `anthropic` SDK, httpx, typer, pytest, ruff, docker compose, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-16-wingman-design.md` (phase 1 of §12). Phases 2–6 get their own plans.

## Global Constraints

- Python package `wingman_leads` under `src/`; CLI entry point `wingman`; PyPI name `wingman-leads`. "WhatsApp" never appears in a name, only in descriptions.
- Company-agnostic: no business-specific value in code. Everything business-specific comes from the knowledge folder (path from `KNOWLEDGE_DIR`).
- Every outbound message goes through `MessagingCore.send_text`. No other code calls a channel's `send_text`.
- Free-form text may be sent only within 24 hours of the lead's last inbound message.
- Never auto-send unless: every category on the draft is in `auto` mode, none is sensitive or unknown, all checks pass, and `needs_human` is false.
- Real customer data never enters the repo: `data/`, `.env`, `knowledge/` (non-example) are git-ignored. Repo samples are fictional.
- Logs never print message bodies or phone numbers.
- Claude: model from `WINGMAN_MODEL`, default `claude-opus-5-5`; effort from `WINGMAN_EFFORT`, default `medium` (set explicitly; it is this model's default too). Server-side refusal fallback on: beta `server-side-fallback-2026-07-01`, `fallbacks="default"`. Structured output via `output_config.format` (`json_schema`). The knowledge system prompt carries `cache_control: {"type": "ephemeral"}` and must be byte-identical across calls with the same knowledge version (no timestamps in it).
- Every builder decision is appended to `docs/decisions.jsonl` as `{"id": n, "date": "YYYY-MM-DD", "decision": "...", "why": "...", "origin": "builder"|"owner"}`.
- Unit tests never call the real API (use `FakeDrafter`). CI runs `uv run ruff check . && uv run pytest` without secrets.

## Review Focus

1. **Duplicate inbound** (the same message id delivered twice): stored once, one draft. → Task 7, `test_duplicate_inbound_is_ignored`.
2. **Model failure** (refusal, invalid JSON twice, network error): a `needs_human` draft is queued with the error, never auto-sent, lead not stuck. → Task 8, `test_drafter_error_queues_needs_human`.
3. **Broken knowledge edit** (invalid YAML or duplicate id on reload): reload rejected with errors, previous version stays live. → Task 3, `test_reload_keeps_previous_on_error`.
4. **Stale approval** (lead writes again while a draft is pending, then the owner taps Send on the old draft): old draft is superseded; approving it is refused; a new draft covers both messages. → Task 7 `test_new_inbound_supersedes_pending_draft`, Task 9 `test_approve_superseded_draft_refused`.
5. **Restart mid-debounce** (process restarts after a message arrived but before its draft): the draft is still produced after restart, because `draft_due_at` is persisted. → Task 12, `test_due_lead_processed_after_restart`.
6. **Two callers at once** (the background worker and `/simulator/run-due`, or two workers, pick up the same due lead): one draft, one reply at most, because each lead is claimed atomically before drafting. → Task 8 `test_overlapping_calls_make_one_draft`, Task 11 `test_run_due_skips_lead_claimed_by_worker`.
7. **Message arrives while a draft is being written**: the in-flight draft is discarded as superseded, never sent or queued, and the next pass answers both messages. → Task 8 `test_inbound_during_drafting_keeps_new_due`.
8. **Owner answers while a draft is being written** (Reply myself or Handled outside during drafting): the in-flight draft is discarded as superseded, never sent or queued, because the owner has already dealt with those messages. → Task 8 `test_owner_action_during_drafting_discards_draft`.

## Tickets and PRs

Jira epic BW-1. One ticket = one PR into `master` of `raunjon/business-wingman`, branch `BW-<n>-short-slug`, reviewed by the owner and Codex. Tickets are finer than the tasks below; the task sections stay the source of interfaces and tests.

| Ticket | PR scope | Plan task | Depends on |
|---|---|---|---|
| BW-2 | Publish design + plan (public-safe pass), README placeholder, licence | — | — |
| BW-3 | Scaffold, settings, CI, decision ledger (no Docker) | 1 | BW-2 |
| BW-4 | Example knowledge folders (eventco, shopco) | 2 step 1 | BW-3 |
| BW-5 | Knowledge models and loader | 2 | BW-4 |
| BW-6 | `check_knowledge` + `wingman check` | 3 | BW-5 |
| BW-7 | `KnowledgeHolder.reload()` | 3 | BW-6 |
| BW-8 | DB models + Alembic `0001_initial` | 4 | BW-3 |
| BW-9 | `checks/facts.py` extractors | 5 | BW-3 |
| BW-10 | `assistant/schema.py` + `checks/run.py` | 5 | BW-5, BW-9 |
| BW-11 | `prompt.py` | 6 | BW-10 |
| BW-12 | `ClaudeDrafter` + `FakeDrafter` | 6 | BW-11 |
| BW-13 | Channel protocol, simulator channel, `receive_inbound` | 7 | BW-8 |
| BW-14 | `send_text` + `WindowClosed` | 7 | BW-13 |
| BW-15 | `routing.decide` + notifiers | 8 | BW-10, BW-14 |
| BW-16 | `process_due` | 8 | BW-12, BW-15 |
| BW-17 | Owner actions | 9 | BW-16 |
| BW-18 | Category stats, modes, queue, lead view | 9 | BW-17 |
| BW-19 | Web app, login, layout, health | 10 | BW-3 |
| BW-20 | Queue + lead pages | 10 | BW-18, BW-19 |
| BW-21 | Settings page: modes + reload | 10 | BW-7, BW-18, BW-19 |
| BW-22 | Simulator routes + `/simulator/run-due` | 11 | BW-16, BW-20 |
| BW-23 | Worker thread, `wingman serve`, Dockerfile + compose | 12 (+1 step 6) | BW-21, BW-22 |
| BW-24 | README quick start + manual end-to-end check | 12 | BW-23 |

Parallel lanes after BW-3: knowledge (BW-4→7), database/messaging (BW-8, 13, 14), facts (BW-9) and the web shell (BW-19) don't touch each other's files.

---

## File Structure

```
pyproject.toml  Dockerfile  docker-compose.yml  .env.example  .gitignore  alembic.ini
.github/workflows/ci.yml
docs/decisions.jsonl
examples/
  eventco/   settings.yaml business.md offerings.yaml faqs.yaml policies.md categories.yaml
  shopco/    (same files)
src/wingman_leads/
  __init__.py
  settings.py            # env settings
  cli.py                 # typer: serve, check
  knowledge/
    models.py            # Pydantic models for knowledge files
    loader.py            # load_knowledge(folder) -> Knowledge
    check.py             # check_knowledge(k) -> problems
    holder.py            # KnowledgeHolder (live version + reload)
  db/
    base.py              # engine/session factory
    models.py            # Lead, Message, Draft, CategorySetting
  migrations/            # alembic env + versions/0001_initial.py
  channels/
    base.py              # Channel protocol
    simulator.py         # SimulatorChannel
  checks/
    facts.py             # extract amounts/dates/times/urls/phones
    run.py               # run_checks(draft, knowledge, now)
  assistant/
    schema.py            # DraftResult, DraftOutcome, HistoryItem
    prompt.py            # build_system_prompt, build_user_turn, PROMPT_VERSION
    drafter.py           # Drafter protocol, ClaudeDrafter, FakeDrafter
  core/
    messaging.py         # MessagingCore: receive_inbound, send_text
    routing.py           # decide(...)
    worker.py            # process_due(...), WorkerThread
    actions.py           # approve, reply_myself, handled_outside, stats, set_mode
  notify/
    base.py              # Notifier protocol, NullNotifier
    ntfy.py              # NtfyNotifier
  web/
    app.py               # create_app(...)
    auth.py              # login/session
    dashboard.py         # queue, lead, settings routes
    simulator.py         # simulator routes
    templates/           # base.html, login.html, queue.html, lead.html, settings.html, simulator.html, _messages.html
    static/              # htmx.min.js (vendored), app.css
tests/ (mirrors src: test_settings.py, knowledge/, checks/, assistant/, core/, web/, conftest.py)
```

---

### Task 1: Project scaffold, settings, CI

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `.env.example`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `docs/decisions.jsonl`, `src/wingman_leads/__init__.py`, `src/wingman_leads/settings.py`
- Test: `tests/test_settings.py`

**Interfaces:**
- Produces: `class Settings(BaseSettings)` with fields (env names in caps): `database_url: str = "sqlite:///./data/wingman.db"`, `knowledge_dir: Path = Path("./knowledge")`, `wingman_model: str = "claude-opus-5-5"`, `wingman_effort: Literal["low","medium","high"] = "medium"`, `drafter: Literal["claude","fake"] = "claude"`, `dashboard_password: SecretStr`, `session_secret: SecretStr`, `ntfy_url: str | None = None`, `ntfy_topic: str | None = None`, `public_base_url: str = "http://localhost:8000"`, `simulator_enabled: bool = True`, `worker_interval_seconds: float = 2.0`. Function `get_settings() -> Settings`.

- [ ] **Step 1:** Write `pyproject.toml` (uv, `src` layout, Python `>=3.12`, deps from Tech Stack, dev deps pytest, ruff, httpx; script `wingman = "wingman_leads.cli:app"`), `.gitignore` (`.env`, `data/`, `/knowledge/`, `__pycache__`, `.venv`), `.env.example` listing every Settings field plus `ANTHROPIC_API_KEY=`.
- [ ] **Step 2: Write the failing test** `tests/test_settings.py::test_settings_from_env`: with `monkeypatch.setenv` for `DASHBOARD_PASSWORD=pw`, `SESSION_SECRET=s`, `WINGMAN_EFFORT=high`, assert `get_settings().wingman_effort == "high"`, `.wingman_model == "claude-opus-5-5"`, `.dashboard_password.get_secret_value() == "pw"`. And `test_settings_requires_password`: without `DASHBOARD_PASSWORD`, `get_settings()` raises `ValidationError`.
- [ ] **Step 3:** Run `uv run pytest tests/test_settings.py -v` → FAIL (module missing).
- [ ] **Step 4:** Implement `settings.py` (pydantic-settings, reads `.env`, no caching so tests see env changes).
- [ ] **Step 5:** Run `uv run pytest tests/test_settings.py -v` → PASS.
- [ ] **Step 6:** Add `Dockerfile` (python:3.12-slim, uv sync --frozen, `CMD ["wingman","serve"]`), `docker-compose.yml` (services `app` and `db: postgres:16`, volume `pgdata`, app mounts `./knowledge:/app/knowledge:ro`, `env_file: .env`, `DATABASE_URL=postgresql+psycopg://wingman:wingman@db/wingman`), CI workflow (checkout, setup uv, `uv sync`, `uv run ruff check .`, `uv run pytest`).
- [ ] **Step 7:** Create `docs/decisions.jsonl` with entries 1–6 recording the spec's D1–D6 (origin `owner` for D1, D2, D6; `builder` for D3–D5) plus entry 7: "SQLite in unit tests, Postgres in production; no Postgres-only column types" (builder).
- [ ] **Step 8:** `uv run ruff check . && uv run pytest` → all pass. Commit: `git commit -m "chore: scaffold wingman-leads package, settings, CI"`.

---

### Task 2: Knowledge models, loader and example businesses

**Files:**
- Create: `src/wingman_leads/knowledge/models.py`, `src/wingman_leads/knowledge/loader.py`, `examples/eventco/*`, `examples/shopco/*`
- Test: `tests/knowledge/test_loader.py`

**Interfaces:**
- Produces (`models.py`):
  - `BusinessSettings(name: str, timezone: str, currency: str, currency_symbols: list[str], bot_disclosure: str, debounce_seconds: int = 20)`
  - `Offering(id: str, name: str, status: Literal["current","upcoming","past"], starts_at: datetime | None = None, location: str | None = None, price: Decimal | None = None, payment_link: str | None = None, details: str = "")` — `starts_at` is timezone-aware after loading (naive values are localised to `BusinessSettings.timezone`).
  - `Faq(id: str, question: str, answer: str)`; `Section(id: str, title: str, body: str)`; `Category(id: str, description: str, sensitive: bool = False)`
  - `Knowledge(settings: BusinessSettings, business: list[Section], offerings: list[Offering], faqs: list[Faq], policies: list[Section], categories: list[Category], version: str)` with methods `entry_ids() -> set[str]` (ids `business:<id>`, `offering:<id>`, `faq:<id>`, `policy:<id>`), `entry(entry_id: str) -> Offering | Faq | Section | None`, `known_urls() -> set[str]`, `known_phones() -> set[str]` (digits only, from every text field), `category(id) -> Category | None`.
  - `class KnowledgeError(Exception)` with `.errors: list[str]`.
- Produces (`loader.py`): `load_knowledge(folder: Path) -> Knowledge`. Files: `settings.yaml`, `business.md`, `offerings.yaml` (list), `faqs.yaml` (list), `policies.md`, `categories.yaml` (list). Markdown sections are split on `## ` headings; section id = slug of the heading (lowercase, non-alphanumerics → `-`). `version` = first 12 hex chars of sha256 over the six files' bytes in the fixed order above. Every problem (missing file, YAML error, schema error with file name and field) is collected and raised together as one `KnowledgeError`.

- [ ] **Step 1:** Write `examples/eventco` (fictional singles-events business, Mumbai, `Asia/Kolkata`, INR, symbols `["₹","Rs","Rs.","INR"]`; two offerings: `ev1` `current`, `starts_at: 2026-12-19T19:00` (naive, localised to IST), a `location`, `price: 1500`, `payment_link: https://pay.example.com/ev1`; and `ev0` `past`; 8 FAQs; policies: refunds, age limit; categories: `date_venue`, `price`, `what_is_it`, `logistics`, `booking`, `safety` (sensitive), `is_this_for_me` (sensitive), `complaint` (sensitive)) and `examples/shopco` (fictional home bakery, closes in chat; offerings are products with price and payment link, no dates; categories `menu`, `price`, `delivery`, `custom_order`, `complaint` (sensitive)).
- [ ] **Step 2: Write the failing tests** in `tests/knowledge/test_loader.py`:
  - `test_loads_eventco`: `k = load_knowledge(Path("examples/eventco"))`; assert `"offering:<current id>" in k.entry_ids()`, the current offering's `price == Decimal("1500")`, its `starts_at.tzinfo` is not None, `len(k.faqs) == 8`, `k.category("safety").sensitive is True`, `len(k.version) == 12`.
  - `test_loads_shopco`: loads without error; no offering has `starts_at`.
  - `test_version_changes_with_content`: copy eventco to `tmp_path`, load, append a FAQ, load again; versions differ.
  - `test_collects_all_errors`: in a tmp copy, break `offerings.yaml` (price `"abc"`) and delete `faqs.yaml`; `KnowledgeError.errors` contains one message mentioning `offerings.yaml` and one mentioning `faqs.yaml`.
  - `test_markdown_sections`: `policies.md` with headings `## Refund Policy` and `## Age limit` → section ids `refund-policy`, `age-limit`.
- [ ] **Step 3:** `uv run pytest tests/knowledge -v` → FAIL.
- [ ] **Step 4:** Implement `models.py` and `loader.py`.
- [ ] **Step 5:** `uv run pytest tests/knowledge -v` → PASS. Commit: `feat: knowledge file models, loader and example businesses`.

---

### Task 3: Knowledge check, live holder with reload, `wingman check`

**Files:**
- Create: `src/wingman_leads/knowledge/check.py`, `src/wingman_leads/knowledge/holder.py`, `src/wingman_leads/cli.py`
- Test: `tests/knowledge/test_check.py`, `tests/knowledge/test_holder.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `load_knowledge`, `Knowledge`, `KnowledgeError` (Task 2).
- Produces: `check_knowledge(k: Knowledge) -> list[str]` — problems (not warnings): duplicate ids within offerings, faqs, categories or section lists; a category id `other` (reserved); more than zero offerings but none `current`; a `current` offering with a `payment_link` that is not `https://`. `class KnowledgeHolder(folder: Path)` with `.current: Knowledge` (loaded in `__init__`, raising if invalid) and `.reload() -> ReloadResult`; `ReloadResult(ok: bool, version: str, errors: list[str])`. Reload is thread-safe (lock) and swaps `.current` only when load and check both pass. CLI: `wingman check [PATH]` (default `KNOWLEDGE_DIR`) prints `OK <version>` and exits 0, or prints each problem and exits 1.

- [ ] **Step 1: Write failing tests:**
  - `test_check.py::test_examples_have_no_problems` for both examples → `[]`.
  - `test_check.py::test_duplicate_faq_id` → one problem containing `faq` and the id.
  - `test_check.py::test_reserved_other_category` → problem mentions `other`.
  - `test_holder.py::test_reload_picks_up_changes`: tmp copy, holder, edit a FAQ answer, `reload().ok is True`, `holder.current.version` changed.
  - `test_holder.py::test_reload_keeps_previous_on_error` (Review Focus 3): tmp copy, holder, write invalid YAML to `offerings.yaml`, `r = holder.reload()`; `r.ok is False`, `r.errors` non-empty, `holder.current.version` unchanged; also a duplicate FAQ id → same behaviour.
  - `test_cli.py::test_check_ok` / `test_check_fails` with `typer.testing.CliRunner`: exit codes 0 / 1, output contains `OK` / the problem.
- [ ] **Step 2:** `uv run pytest tests/knowledge tests/test_cli.py -v` → FAIL.
- [ ] **Step 3:** Implement `check.py`, `holder.py`, `cli.py` (`check` command only; `serve` added in Task 12).
- [ ] **Step 4:** Tests → PASS. Append decision: "Reload via dashboard button and POST /settings/reload; no CLI reload command in phase 1 (the server runs in Docker)". Commit: `feat: knowledge check, hot reload holder, wingman check`.

---

### Task 4: Database models and migration

**Files:**
- Create: `src/wingman_leads/db/base.py`, `src/wingman_leads/db/models.py`, `alembic.ini`, `src/wingman_leads/migrations/env.py`, `src/wingman_leads/migrations/versions/0001_initial.py`
- Test: `tests/db/test_models.py`, `tests/conftest.py`

**Interfaces:**
- Produces (`base.py`): `make_engine(url: str) -> Engine`, `make_session_factory(engine) -> sessionmaker[Session]`, `Base` (DeclarativeBase).
- Produces (`models.py`), all timestamps timezone-aware UTC:
  - `Lead`: `id`, `channel: str`, `external_id: str` (unique with `channel`), `display_name: str | None`, `source: str = "live"`, `created_at`, `last_inbound_at: datetime | None`, `draft_due_at: datetime | None` (indexed), `draft_claimed_at: datetime | None` (set while one `process_due` call is drafting for this lead), `resolved_up_to_message_id: int | None` (the newest inbound message that has been answered or otherwise dealt with; the single watermark for "unanswered". Set by every path that answers: an automatic send and `approve` set it to the draft's `covers_up_to_message_id`; `reply_myself` and `handled_outside` set it to the lead's latest inbound id. It never moves backwards).
  - `Message`: `id`, `lead_id` FK, `channel: str`, `external_id: str | None` (unique with `channel` when not null), `direction: Literal["in","out"]`, `kind: Literal["text","other"]`, `body: str | None`, `sender: Literal["lead","assistant","owner","api"]`, `draft_id: int | None` FK, `source: str = "live"`, `created_at`.
  - `Draft`: `id`, `lead_id` FK, `status: Literal["pending","sent","sent_edited","auto_sent","replied_by_owner","handled_outside","superseded","expired"]`, `categories: list[str]` (JSON), `reply: str`, `final_text: str | None`, `citations: list[str]` (JSON), `needs_human: bool`, `needs_human_reason: str`, `check_failures: list[dict]` (JSON: `{"code","detail"}`), `error: str | None`, `model: str`, `prompt_version: str`, `knowledge_version: str`, `input_tokens: int`, `output_tokens: int`, `cache_read_tokens: int`, `cache_write_tokens: int`, `covers_up_to_message_id: int`, `created_at`, `decided_at: datetime | None`.
  - `CategorySetting`: `category_id: str` PK, `mode: Literal["approval","auto"]`, `changed_at`.
- Produces (`tests/conftest.py`): fixtures `session` (SQLite in-memory, `Base.metadata.create_all`), `knowledge` (`load_knowledge(Path("examples/eventco"))`), `now` (fixed `datetime(2026,12,16,10,0,tzinfo=UTC)`).

- [ ] **Step 1: Write failing tests** `tests/db/test_models.py`: `test_lead_unique_per_channel` (second `Lead(channel="simulator", external_id="a")` → `IntegrityError` on flush); `test_message_external_id_unique_per_channel`; `test_draft_json_roundtrip` (categories/citations/check_failures survive commit and reload).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement models; write `0001_initial.py` by hand to match (or autogenerate against Postgres from docker compose and commit the result). **Step 4:** Run → PASS.
- [ ] **Step 5:** Verify the migration on Postgres: `docker compose up -d db && DATABASE_URL=postgresql+psycopg://wingman:wingman@localhost/wingman uv run alembic upgrade head` → exits 0. (Expose `5432` for db in compose for local dev.) Commit: `feat: database models and initial migration`.

---

### Task 5: Fact extraction and checks

**Files:**
- Create: `src/wingman_leads/assistant/schema.py` (the `DraftResult`, `HistoryItem`, `DraftOutcome` models listed under Task 6's Interfaces; Task 6 consumes them), `src/wingman_leads/checks/facts.py`, `src/wingman_leads/checks/run.py`
- Test: `tests/checks/test_facts.py`, `tests/checks/test_run.py`

**Interfaces:**
- Consumes: `Knowledge` (Task 2).
- Produces: `assistant/schema.py` exactly as specified in Task 6's Interfaces.
- Produces (`facts.py`):
  - `extract_amounts(text: str, symbols: list[str]) -> list[Decimal]` — amounts attached to a currency symbol (before or after), with thousands separators and `k` suffix: `₹1500`, `₹1,500`, `Rs 1500`, `Rs. 1,500/-`, `INR 1500`, `1500 rs`, `₹1.5k`, `1.5k` **only when** a symbol is adjacent. Bare numbers are not amounts.
  - `extract_dates(text: str, now: datetime, tz: str) -> list[date]` — `21 Dec`, `21st December`, `Dec 21`, `December 21, 2026`, `21/12`, `21/12/2026` (day first), weekday names with optional `this`/`next`/`on` (`this Sat` = the next Saturday on or after today; `next Sat` = the Saturday after that), `today`, `tomorrow`. A date without a year takes the next occurrence on or after today.
  - `extract_times(text: str) -> list[time]` — `7 pm`, `7pm`, `7:30 PM`, `19:00`.
  - `extract_urls(text) -> list[str]`, `extract_phones(text) -> list[str]` (digit strings of 10+ digits after stripping spaces, `+`, `-`).
- Produces (`run.py`): `CheckFailure(code: str, detail: str)` (dataclass); `run_checks(draft: DraftResult, k: Knowledge, now: datetime) -> list[CheckFailure]`. Codes:
  - `unknown_citation` — a citation not in `k.entry_ids()`.
  - `unknown_category` — a category not in `k.categories` (including `other`).
  - `sensitive_category` — any category with `sensitive=True`.
  - `price_mismatch` — an amount in `draft.reply` that equals no `price` of a cited offering (if no offering is cited, every amount fails).
  - `date_mismatch` / `time_mismatch` — a date/time in the reply that matches no cited offering's `starts_at` (local date / local time in `k.settings.timezone`).
  - `unknown_url` / `unknown_phone` — not in `k.known_urls()` / `k.known_phones()`.

- [ ] **Step 1: Write failing tests** in `test_facts.py` (table-driven with `pytest.mark.parametrize`), with `now = 2026-12-16 10:00 Asia/Kolkata` (a Wednesday):
  - amounts: `"It's ₹1500"→[1500]`, `"₹1,500 per person"→[1500]`, `"Rs. 1,500/-"→[1500]`, `"INR 1500"→[1500]`, `"1500 rs"→[1500]`, `"₹1.5k"→[1500]`, `"we had 1500 guests"→[]`, `"call 9876543210"→[]`.
  - dates: `"21 Dec"→[2026-12-21]`, `"Sat 19 Dec"→[2026-12-19]`, `"December 19, 2026"→[2026-12-19]`, `"this Sat"→[2026-12-19]`, `"next Sat"→[2026-12-26]`, `"tomorrow"→[2026-12-17]`, `"5 Jan"→[2027-01-05]`, `"21/12"→[2026-12-21]`, `"no dates here"→[]`.
  - times: `"at 7 pm"→[19:00]`, `"7:30 PM"→[19:30]`, `"19:00"→[19:00]`.
  - urls/phones: `"pay at https://pay.example.com/x"→["https://pay.example.com/x"]`; `"+91 98765 43210"→["919876543210"]`.
- [ ] **Step 2: Write failing tests** in `test_run.py` using the eventco knowledge (current offering `ev1` at 2026-12-19 19:00 IST, ₹1500):
  - `test_clean_draft_passes`: reply `"It's on Sat 19 Dec at 7 pm, ₹1500."`, citations `["offering:ev1"]`, categories `["date_venue","price"]` → `[]`.
  - `test_wrong_price`: `"₹1200"` → one `price_mismatch`.
  - `test_formatted_price_passes`: `"₹1,500"` and `"Rs 1.5k"` → `[]`.
  - `test_price_without_offering_citation` → `price_mismatch`.
  - `test_wrong_date`: `"20 Dec"` → `date_mismatch`.
  - `test_unknown_citation`, `test_unknown_url`, `test_unknown_phone`, `test_sensitive_category` (`["safety"]`), `test_other_category`.
- [ ] **Step 3:** Run → FAIL. **Step 4:** Implement `facts.py` (regex-based; no LLM) and `run.py`. **Step 5:** Run → PASS. Commit: `feat: deterministic fact checks for drafts`.

---

### Task 6: Draft schema, prompt and drafters

**Files:**
- Create: `src/wingman_leads/assistant/prompt.py`, `src/wingman_leads/assistant/drafter.py` (`schema.py` already exists from Task 5)
- Test: `tests/assistant/test_prompt.py`, `tests/assistant/test_drafter.py`

**Interfaces:**
- Consumes: `Knowledge` (Task 2).
- Produces (`schema.py`, created in Task 5):
  - `DraftResult(BaseModel, extra="forbid")`: `categories: list[str]`, `reply: str`, `citations: list[str]`, `needs_human: bool`, `needs_human_reason: str` (empty when not needed), `language: Literal["en","other"]`.
  - `HistoryItem(direction: Literal["in","out"], text: str | None, kind: Literal["text","other"], at: datetime)`.
  - `DraftOutcome(result: DraftResult | None, error: str | None, model: str, prompt_version: str, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0, cache_write_tokens: int = 0)`.
- Produces (`prompt.py`): `PROMPT_VERSION = "draft-v1"`; `build_system_prompt(k: Knowledge) -> str`; `build_user_turn(history: list[HistoryItem], now: datetime, tz: str) -> str`.
  - System prompt contents, in this order: role (you draft WhatsApp replies for `<business name>`; you speak as the business, never claim to be a person; if asked whether this is a bot, answer truthfully using `bot_disclosure`), rules (use only facts in the knowledge below and cite every entry used by id; if the answer is not in the knowledge, or the message is sensitive, emotional, a complaint, or about whether this is right for them, set `needs_human=true` with a short reason and still draft a polite holding reply; pick categories only from the list, else `other`; keep replies short and in the tone of `business.md`; set `language` to `other` when the lead is not writing in English), then the categories list (`id — description`), then all knowledge entries rendered as `[<entry id>]` blocks with their fields (offering dates rendered in the business timezone, e.g. `Sat 19 Dec 2026, 7:00 PM`). No timestamps or per-request data in it.
  - User turn: `Current local time: <now in tz, e.g. Wed 16 Dec 2026, 10:00 AM>` then the conversation as lines `[lead]` / `[business]`, non-text messages as `[lead sent a non-text message]`, ending with `Draft the next reply.`
- Produces (`drafter.py`): `class Drafter(Protocol): def draft(self, k: Knowledge, history: list[HistoryItem], now: datetime) -> DraftOutcome`.
  - `ClaudeDrafter(client: anthropic.Anthropic, model: str, effort: str)`: one call to `client.beta.messages.create(model=..., max_tokens=16000, betas=["server-side-fallback-2026-07-01"], fallbacks="default", system=[{"type":"text","text": build_system_prompt(k), "cache_control":{"type":"ephemeral"}}], messages=[{"role":"user","content": build_user_turn(...)}], output_config={"effort": effort, "format": {"type":"json_schema","schema": DraftResult.model_json_schema()}})`. If `stop_reason == "refusal"` → `DraftOutcome(error="refusal: <category>")`. Parse the first `text` block with `DraftResult.model_validate_json`; on `ValidationError` retry the call once, then `error="invalid_output"`. On `anthropic.APIError` (after the SDK's own retries) → `error="api_error: <class name>"`. Fill token fields from `response.usage` (`input_tokens`, `output_tokens`, `cache_read_input_tokens or 0`, `cache_creation_input_tokens or 0`). Never log `history` text.
  - `FakeDrafter(results: list[DraftResult | str])` — returns queued results in order (a `str` item becomes `DraftOutcome(error=<str>)`); records each call's `history` in `.calls`. Used by tests and `DRAFTER=fake`; when the queue is empty it returns a canned `DraftResult(categories=["other"], reply="Thanks! We'll get back to you shortly.", citations=[], needs_human=True, needs_human_reason="fake drafter", language="en")`.

- [ ] **Step 1: Write failing tests:**
  - `test_prompt.py::test_system_prompt_is_stable`: two calls with the same knowledge → identical strings; contains every `k.entry_ids()` id and every category id; contains `"Sat 19 Dec 2026, 7:00 PM"` for `ev1`; contains no current date.
  - `test_prompt.py::test_user_turn_renders_history`: includes `Current local time: Wed 16 Dec 2026, 10:00 AM`, `[lead] hi`, `[business] hello`, `[lead sent a non-text message]`.
  - `test_drafter.py::test_claude_drafter_parses_and_counts_tokens`: a stub client object whose `beta.messages.create` records kwargs and returns an object with `stop_reason="end_turn"`, `content=[SimpleNamespace(type="text", text=<valid JSON>)]`, `usage` with token fields → outcome `.result.categories == [...]`, tokens copied; recorded kwargs contain `fallbacks="default"`, the beta, `output_config["effort"] == "medium"`, and `system[0]["cache_control"] == {"type":"ephemeral"}`.
  - `test_claude_drafter_retries_invalid_json_once`: stub returns invalid JSON twice → `error == "invalid_output"`, called exactly 2 times.
  - `test_claude_drafter_refusal`: `stop_reason="refusal"`, `stop_details=SimpleNamespace(category="cyber")` → `error == "refusal: cyber"`.
  - `test_fake_drafter_queue`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5:** Append decisions: model/effort defaults and why; fallbacks on; whole knowledge in a cached system prompt (D3). Commit: `feat: draft schema, prompt builder, Claude and fake drafters`.

---

### Task 7: Channels and the messaging core

**Files:**
- Create: `src/wingman_leads/channels/base.py`, `src/wingman_leads/channels/simulator.py`, `src/wingman_leads/core/messaging.py`
- Test: `tests/core/test_messaging.py`

**Interfaces:**
- Consumes: DB models (Task 4), `BusinessSettings.debounce_seconds` (Task 2).
- Produces:
  - `class Channel(Protocol): name: str; def send_text(self, to: str, text: str) -> str` (returns the channel's message id).
  - `SimulatorChannel()` — `name = "simulator"`; returns `f"sim-{uuid4().hex}"`.
  - `InboundResult(lead_id: int, message_id: int | None, duplicate: bool)`.
  - `class WindowClosed(Exception)`.
  - `class MessagingCore(channels: dict[str, Channel], debounce_seconds_fn: Callable[[], int])` with:
    - `receive_inbound(session, *, channel: str, external_lead_id: str, external_message_id: str, kind: Literal["text","other"], body: str | None, received_at: datetime, display_name: str | None = None) -> InboundResult` — if a message with this `(channel, external_message_id)` exists → `duplicate=True`, nothing changes. Else: get or create the lead, locking an existing lead's row (`with_for_update()`, the lock `process_due` takes when it publishes); store the message (`direction="in"`, `sender="lead"`); set `lead.last_inbound_at = received_at`; mark the lead's `pending` drafts `superseded`; set `lead.draft_due_at = received_at + debounce_seconds`.
    - `send_text(session, *, lead_id: int, text: str, sender: Literal["assistant","owner","api"], now: datetime, draft_id: int | None = None) -> int` — raises `WindowClosed` if `last_inbound_at` is None or `now - last_inbound_at > 24h`; calls the lead's channel; stores the outbound message with the returned external id; returns the message id.
    - `window_open(lead: Lead, now: datetime) -> bool`.

- [ ] **Step 1: Write failing tests:**
  - `test_inbound_creates_lead_and_schedules_draft`: `draft_due_at == received_at + 20s` (eventco debounce).
  - `test_duplicate_inbound_is_ignored` (Review Focus 1): second call with the same external id → `duplicate is True`, one message row, `draft_due_at` unchanged.
  - `test_burst_extends_debounce`: second message 5 s later → `draft_due_at` = second time + 20 s.
  - `test_new_inbound_supersedes_pending_draft` (Review Focus 4): with a `pending` draft for the lead, a new inbound → that draft's status `superseded`.
  - `test_send_text_records_outbound`: a stub channel records `(to, text)`; message row has `direction="out"`, `sender="owner"`, `external_id` from the stub.
  - `test_send_text_refuses_after_24h`: `now = last_inbound_at + 24h + 1s` → `WindowClosed`, nothing sent.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. Commit: `feat: messaging core with dedupe, debounce and 24h window`.

---

### Task 8: Routing, notifier and the draft worker

**Files:**
- Create: `src/wingman_leads/core/routing.py`, `src/wingman_leads/notify/base.py`, `src/wingman_leads/notify/ntfy.py`, `src/wingman_leads/core/worker.py`
- Test: `tests/core/test_routing.py`, `tests/core/test_worker.py`, `tests/notify/test_ntfy.py`

**Interfaces:**
- Consumes: `run_checks`, `CheckFailure` (Task 5); `Drafter`, `HistoryItem`, `DraftOutcome`, `PROMPT_VERSION` (Task 6); `MessagingCore` (Task 7); models (Task 4).
- Produces:
  - `Route(auto: bool, reasons: list[str])`; `decide(result: DraftResult | None, failures: list[CheckFailure], modes: dict[str, str], k: Knowledge) -> Route` — `auto` only when `result` is not None, `result.needs_human` is False, `result.language == "en"`, `result.categories` non-empty, every category exists, is not sensitive and has mode `auto` (missing mode = `approval`), and `failures` is empty. `reasons` lists every blocking reason (for the dashboard card).
  - `class Notifier(Protocol): def notify(self, title: str, body: str, url: str) -> None`; `NullNotifier`; `NtfyNotifier(base_url: str, topic: str, client: httpx.Client)` — `POST {base_url}/{topic}` with body = `body`, headers `Title`, `Click: url`; errors are logged, never raised. Notification body never contains the lead's message text or number: `"New draft needs approval (<category ids>)"`.
  - `process_due(session, *, now: datetime, knowledge: Knowledge, drafter: Drafter, core: MessagingCore, notifier: Notifier, base_url: str) -> list[int]` — for each lead with `draft_due_at <= now` (oldest first): **claim it first** with one conditional update, committed before any drafting: `UPDATE leads SET draft_claimed_at = :now WHERE id = :id AND draft_due_at <= :now AND (draft_claimed_at IS NULL OR draft_claimed_at <= :now - CLAIM_LEASE_SECONDS)`; if no row was updated, another caller holds the lead, so skip it. `CLAIM_LEASE_SECONDS = 300` (module constant; longer than the drafter's worst case including its retry), so a claim left by a crashed process is retried after the lease. When the lead is finished, whether a draft was made, skipped or failed, clear `draft_claimed_at`, and clear `draft_due_at` only if it still has the value read at claim time (a message that arrived during drafting has set a new one, which must survive). For a claimed lead: build history from the last 20 messages; take the **unanswered** inbound messages, meaning those with an id above `lead.resolved_up_to_message_id` (outbound message ids are not used, so a reply sent late can never hide a newer inbound); record the highest of them as the draft's `covers_up_to_message_id` **before** calling the drafter; if there are none → skip the lead (no draft, no drafter call); if any of them is `kind="other"` → create a draft without calling the drafter (`needs_human=True`, reason `"non-text message"`, empty reply); else call the drafter. If the outcome has an error → draft with `needs_human=True`, `needs_human_reason="drafting failed"`, `error` set, empty reply. Else run checks and `decide`. **Revalidate before publishing:** in the transaction that publishes, lock the lead row (`with_for_update()`; SQLite serialises writers instead) and re-read two things fresh: the lead's latest inbound id and `resolved_up_to_message_id`. The result is stale if either (a) the latest inbound id is above the captured `covers_up_to_message_id` (a message arrived during drafting), or (b) `resolved_up_to_message_id` is at or above it (the owner used Reply myself or Handled outside during drafting, so these messages are already dealt with). A stale result is stored with status `superseded` (tokens kept for cost tracking), nothing is sent, nobody is notified, and it is left out of the returned ids; in case (a) the newer message's `draft_due_at` produces a draft covering both, in case (b) nothing further is due. Otherwise, if `auto` and the window is open → `core.send_text(sender="assistant", draft_id=...)` status `auto_sent`, and `lead.resolved_up_to_message_id = covers_up_to_message_id`; otherwise status `pending` and `notifier.notify(...)` with `url = f"{base_url}/leads/{lead_id}"`. Store model, prompt version, knowledge version, tokens and the captured `covers_up_to_message_id`. Commit per lead so one failure does not block others. Returns created draft ids.

- [ ] **Step 1: Write failing tests:**
  - `test_routing.py`: `test_auto_when_all_conditions_met`; `test_blocked_by_approval_mode`; `test_blocked_if_any_category_not_auto` (`["price","logistics"]`, only `price` auto); `test_blocked_by_sensitive`; `test_blocked_by_check_failure` (reason includes the code); `test_blocked_by_needs_human`; `test_blocked_by_non_english`; `test_blocked_when_result_none`.
  - `test_worker.py` (using `FakeDrafter`, `SimulatorChannel`, a recording notifier):
    - `test_due_lead_gets_pending_draft_and_notification`: inbound, `process_due(now=received+21s)` → one `pending` draft, one notification whose body has no message text.
    - `test_not_due_yet`: `now=received+10s` → `[]`.
    - `test_auto_category_sends`: set `CategorySetting(price, auto)`, fake result with `["price"]`, valid cited ₹1500 → draft `auto_sent`, one outbound message with `sender="assistant"`, no notification.
    - `test_check_failure_blocks_auto`: same but `₹1200` → `pending`, `check_failures[0]["code"] == "price_mismatch"`.
    - `test_drafter_error_queues_needs_human` (Review Focus 2): fake returns `"api_error: APIConnectionError"` → `pending`, `needs_human=True`, `error` set; lead's `draft_due_at` cleared.
    - `test_non_text_skips_drafter`: inbound `kind="other"` → drafter not called, `needs_human_reason == "non-text message"`.
    - `test_handled_non_text_does_not_block_later_text`: inbound `kind="other"` → `process_due` → `handled_outside`; then an inbound text → `process_due` calls the drafter and the new draft's `needs_human_reason` is not `"non-text message"`.
    - `test_overlapping_calls_make_one_draft` (Review Focus 6): a drafter stub whose `draft` calls `process_due` again on a second session for the same `now` → the inner call returns `[]`; one draft and at most one outbound message exist afterwards.
    - `test_stale_claim_is_retried`: lead with `draft_due_at <= now` and `draft_claimed_at = now - 301s` → processed; with `now - 299s` → `[]`.
    - `test_inbound_during_drafting_keeps_new_due`: a drafter stub whose `draft` calls `core.receive_inbound` for the same lead → after `process_due`: it returns `[]`, the in-flight draft is stored as `superseded`, nothing was sent or notified (also with the category in `auto` mode), `draft_claimed_at is None` and `draft_due_at` equals the new message's time + debounce. A second `process_due` at that time calls the drafter with both messages in the history and produces the reply.
    - `test_owner_action_during_drafting_discards_draft` (Review Focus 8), parametrised over `reply_myself` and `handled_outside`, each in `approve` and `auto` mode: a drafter stub whose `draft` calls the owner action for the same lead → `process_due` returns `[]`, the in-flight draft is stored as `superseded`, the assistant sent nothing (the only outbound is the owner's own reply, if any), nobody was notified, and `draft_due_at is None` and `draft_claimed_at is None` afterwards.
    - `test_auto_send_advances_watermark`: after an automatic send, `resolved_up_to_message_id` equals the draft's `covers_up_to_message_id`, and an inbound stored before the send but not covered by it is still unanswered on the next pass.
    - `test_nothing_unanswered_is_skipped`: a lead with `draft_due_at` set but no unanswered inbound → `[]`, drafter not called, `draft_due_at` cleared.
    - `test_history_passed_to_drafter`: two inbound texts in a burst → one draft; `FakeDrafter.calls[0]` contains both.
  - `test_ntfy.py::test_posts_title_and_click` with `httpx.MockTransport`; `test_errors_swallowed`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. Commit: `feat: draft worker with routing, checks and ntfy notifications`.

---

### Task 9: Owner actions, category stats and modes

**Files:**
- Create: `src/wingman_leads/core/actions.py`
- Test: `tests/core/test_actions.py`

**Interfaces:**
- Consumes: models, `MessagingCore`, `WindowClosed`.
- Produces:
  - `class DraftNotPending(Exception)`.
  - All three actions below start by locking the lead row (`with_for_update()`), the same lock `process_due` takes when it publishes, so an owner action and a publishing draft cannot interleave: whichever commits first is seen by the other.
  - `approve(session, draft_id: int, *, core: MessagingCore, now: datetime, final_text: str | None = None) -> None` — raises `DraftNotPending` unless status is `pending`; raises `WindowClosed` (and sets status `expired`) if the window has closed; sends `final_text or reply` with `sender="owner"`; status `sent_edited` when `final_text` is given and differs from `reply` (stripped), else `sent`; sets `final_text`, `decided_at`, and `lead.resolved_up_to_message_id = draft.covers_up_to_message_id`.
  - `reply_myself(session, lead_id: int, text: str, *, core, now) -> None` — sends with `sender="owner"`; the lead's pending drafts → `replied_by_owner`, `decided_at=now`; clears `draft_due_at`, so a reply sent during the debounce cancels the scheduled draft; sets `lead.resolved_up_to_message_id` to the lead's latest inbound id.
  - `handled_outside(session, lead_id: int, *, now) -> None` — pending drafts → `handled_outside`, `decided_at=now`; clears `draft_due_at`; sets `lead.resolved_up_to_message_id` to the lead's latest inbound message id.
  - `CategoryStats(category_id: str, mode: str, decided: int, unedited: int, unedited_rate: float | None, suggest_auto: bool)`; `category_stats(session, k: Knowledge) -> list[CategoryStats]` — one row per non-sensitive category in knowledge order; `decided` counts drafts with status `sent` or `sent_edited` that carry the category (a draft counts once per category); `unedited` counts `sent`; `suggest_auto = mode == "approval" and decided >= 20 and unedited_rate >= 0.9`.
  - `set_mode(session, category_id: str, mode: Literal["approval","auto"], *, k: Knowledge, now) -> None` — raises `ValueError` for unknown or sensitive categories.
  - `pending_queue(session) -> list[Draft]` (oldest first) and `lead_view(session, lead_id) -> LeadView(lead, messages, pending_draft | None, window_open: bool)`.

- [ ] **Step 1: Write failing tests:** `test_approve_sends_reply` (also asserts `resolved_up_to_message_id == draft.covers_up_to_message_id`); `test_approve_with_edit_marks_edited` (and `test_approve_with_same_text_is_unedited`); `test_approve_superseded_draft_refused` (Review Focus 4) → `DraftNotPending`, nothing sent; `test_approve_after_window_expires` → `WindowClosed`, status `expired`; `test_reply_myself`; `test_reply_myself_during_debounce_cancels_draft` (inbound, then `reply_myself` before the debounce ends → `draft_due_at is None`; `process_due(now=received+21s)` returns `[]` and the drafter is not called; a further inbound schedules a draft again); `test_handled_outside` (also asserts `resolved_up_to_message_id` equals the latest inbound id); `test_stats_and_suggestion` (20 drafts in `price`, 19 `sent` + 1 `sent_edited` → `unedited_rate == 0.95`, `suggest_auto is True`; a draft with `["price","logistics"]` counts in both); `test_cannot_automate_sensitive`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. Append decision: suggestion threshold 20 decided / 90 % unedited. Commit: `feat: owner actions, category stats and automation modes`.

---

### Task 10: Web app, login and dashboard

**Files:**
- Create: `src/wingman_leads/web/app.py`, `src/wingman_leads/web/auth.py`, `src/wingman_leads/web/dashboard.py`, `src/wingman_leads/web/templates/{base,login,queue,lead,settings,_messages}.html`, `src/wingman_leads/web/static/{htmx.min.js,app.css}`
- Test: `tests/web/test_dashboard.py`

**Interfaces:**
- Consumes: everything above.
- Produces: `AppDeps(settings: Settings, holder: KnowledgeHolder, drafter: Drafter, notifier: Notifier, core: MessagingCore, session_factory: sessionmaker)`; `create_app(deps: AppDeps, *, start_worker: bool = True) -> FastAPI` (the worker is wired in Task 12; here `start_worker` is accepted and ignored). Routes (all except `/healthz`, `/login`, `/static` require a logged-in session; otherwise redirect `303 → /login`):
  - `GET /healthz` → `{"ok": true, "knowledge_version": ...}`.
  - `GET/POST /login` (compares to `DASHBOARD_PASSWORD` with `secrets.compare_digest`), `POST /logout`. Session via Starlette `SessionMiddleware` with `SESSION_SECRET`.
  - `GET /` → queue: one card per pending draft: lead name, time waiting, categories, `needs_human_reason`, blocking reasons, draft text.
  - `GET /leads/{id}` → conversation, pending draft with **Send**, **Edit** (textarea pre-filled, submits `final_text`), **Reply myself** (textarea), **Handled outside WhatsApp**; shows "window closed" instead of send buttons when closed; shows citations and check failures.
  - `POST /drafts/{id}/send` (form `final_text` optional), `POST /leads/{id}/reply` (`text`), `POST /leads/{id}/handled` → `303 → /` ; `DraftNotPending`/`WindowClosed` → `303 → /leads/{id}?error=<code>` with a visible message.
  - `GET /settings` → knowledge version, reload button, category table (mode toggle, decided, unedited %, "suggested: switch to automatic" badge; sensitive categories shown as "always human").
  - `POST /settings/categories/{id}/mode` (`mode`), `POST /settings/reload` → shows `ReloadResult` errors or the new version.
  - Layout: mobile-first, readable at 375 px, buttons at least 44 px tall.

- [ ] **Step 1: Write failing tests** with `fastapi.testclient.TestClient` and an app built from SQLite + `FakeDrafter` + `SimulatorChannel` + eventco: `test_requires_login` (`GET /` → 303 to `/login`); `test_login_wrong_password`; `test_queue_shows_pending_draft`; `test_send_from_dashboard` (POST send → outbound message exists, draft `sent`); `test_edit_from_dashboard` (→ `sent_edited`); `test_reply_myself_from_dashboard`; `test_handled_from_dashboard`; `test_send_superseded_shows_error`; `test_settings_toggle_mode`; `test_reload_shows_errors` (break a tmp knowledge copy → response contains the error text, version unchanged); `test_healthz_public`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. Commit: `feat: dashboard with login, approval queue, lead view and settings`.

---

### Task 11: Simulator

**Files:**
- Create: `src/wingman_leads/web/simulator.py`, `src/wingman_leads/web/templates/simulator.html`
- Modify: `src/wingman_leads/web/app.py` (include router when `settings.simulator_enabled`)
- Test: `tests/web/test_simulator.py`

**Interfaces:**
- Consumes: `MessagingCore.receive_inbound`, `process_due` (Task 8), `lead_view`.
- Produces (login required):
  - `GET /simulator` → page: a "lead name" field (becomes `external_id` slug and `display_name`), chat pane, message box, "send a photo" button (posts `kind="other"`).
  - `POST /simulator/send` (form `lead_name`, `text`, `kind` default `text`) → `receive_inbound(channel="simulator", external_message_id=f"simin-{uuid4().hex}", received_at=now)`; returns the `_messages.html` fragment.
  - `GET /simulator/{external_id}/messages` → fragment of the conversation (htmx polls every 2 s), outbound messages styled as the business.
  - `POST /simulator/run-due` → sets `draft_due_at = now` for simulator leads that have one, then calls `process_due(now=now)`, so demos don't wait for the debounce; returns 204. It never touches `draft_claimed_at`, so a lead the background worker is already drafting for is skipped, not drafted twice.

- [ ] **Step 1: Write failing tests:** `test_simulator_hidden_when_disabled` (404); `test_end_to_end_approval` — log in, `POST /simulator/send` ("When is the next event?"), `POST /simulator/run-due` with a `FakeDrafter` queued with a valid cited draft → `GET /` shows it → `POST /drafts/{id}/send` → `GET /simulator/<id>/messages` contains the reply text. `test_end_to_end_auto` — category set to `auto` → after run-due the reply is already in the simulator fragment and the queue is empty. `test_photo_goes_to_human`. `test_run_due_skips_lead_claimed_by_worker`: a simulator lead with `draft_claimed_at = now` → `POST /simulator/run-due` creates no draft.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. Commit: `feat: built-in lead simulator`.

---

### Task 12: Worker thread, restart recovery, `wingman serve`, quick start

**Files:**
- Modify: `src/wingman_leads/core/worker.py` (add `WorkerThread`), `src/wingman_leads/web/app.py` (lifespan), `src/wingman_leads/cli.py` (`serve`)
- Create: `README.md` (quick start only; full README is phase 5)
- Test: `tests/core/test_worker_thread.py`, `tests/test_cli.py` (add)

**Interfaces:**
- Consumes: `process_due`, `AppDeps`, `create_app`.
- Produces: `WorkerThread(deps: AppDeps, interval: float)` with `start()`, `stop(timeout: float = 5)`, `run_once(now: datetime) -> list[int]` (opens a session, reads `deps.holder.current`, calls `process_due`, logs and swallows exceptions). `create_app(..., start_worker=True)` starts it in the FastAPI lifespan and stops it on shutdown. `build_deps(settings: Settings) -> AppDeps` (engine, `KnowledgeHolder(settings.knowledge_dir)`, `ClaudeDrafter(anthropic.Anthropic(), settings.wingman_model, settings.wingman_effort)` or `FakeDrafter([])`, `NtfyNotifier` if both ntfy settings are set else `NullNotifier`, `MessagingCore({"simulator": SimulatorChannel()}, lambda: holder.current.settings.debounce_seconds)`). `wingman serve [--host 0.0.0.0] [--port 8000]` runs `alembic upgrade head` then uvicorn on `create_app(build_deps(get_settings()))`.

- [ ] **Step 1: Write failing tests:** `test_due_lead_processed_after_restart` (Review Focus 5): file-based SQLite in `tmp_path`; receive inbound with deps A; discard A; build deps B on the same file; `WorkerThread(B).run_once(now=received+21s)` → one draft. `test_run_once_survives_exception` (drafter raising `RuntimeError` → no exception escapes, lead's `draft_due_at` and `draft_claimed_at` cleared and a `needs_human` draft recorded). `test_lifespan_starts_and_stops_worker` (TestClient context manager → thread alive inside, stopped after).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5: Manual end-to-end check.** `cp .env.example .env`, set `DASHBOARD_PASSWORD`, `SESSION_SECRET`, `ANTHROPIC_API_KEY` (or `ant auth login` locally), `KNOWLEDGE_DIR=./examples/eventco`; `docker compose up --build`; open `http://localhost:8000/simulator`, ask "when's the next event and how much?" → within ~25 s a pending draft citing `offering:ev1` with the correct date and ₹1500 appears at `/`; Send → it shows in the simulator. Ask "is it safe to come alone?" → draft is `needs_human`. Record the result (pass/fail, token counts from the draft row, whether `cache_read_tokens > 0` on the second draft) in the PR description.
- [ ] **Step 6:** Write `README.md` quick start (what Wingman is in two lines, `docker compose up`, simulator URL, knowledge folder overview, `wingman check`). Run `uv run ruff check . && uv run pytest` → PASS. Commit: `feat: background worker, wingman serve, quick start`.

---

## Self-review notes

- Spec §12 phase 1 items → tasks: knowledge files + check/reload (2, 3), receive → draft → checks → approve/edit/reply → send (6–9), approval modes (8, 9), dashboard basics (10), simulator (11), restart recovery (12). Deferred by design to later plans: WhatsApp Cloud API, messaging REST API and webhooks (phase 2); setup agent (3); conversion path, required facts, interest, briefs, offering linking beyond the current offering, holding replies and escalating reminders (4); evals, metrics, learning, history import provision beyond `source` columns (5); MCP (6).
- `source` columns exist on `Lead` and `Message` now (spec §7 provision for imports).
