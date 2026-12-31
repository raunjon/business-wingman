# Wingman

**An AI that works your WhatsApp leads and sets you up to close.**

Wingman is an open-source, self-hosted lead assistant for businesses that sell over WhatsApp. It drafts replies from your own knowledge files, cites the entry behind every fact, and checks every price, date and link before anything goes out. A person approves each reply until that kind of question has earned automatic sending.

https://github.com/user-attachments/assets/2a002e42-0238-4576-bee1-d2d28a36e711

*Wingman in 22 seconds: a draft answers a lead from the knowledge, its date, price and link checked green before Send. The leads are the fictional EventCo example.*

> Status: phases 1 to 6 and 8 of 9 are done: real WhatsApp, the setup agent, the conversion path, an API for everything the dashboard does, knowledge kept in a GitHub repo, where every change is a pull request ([Knowledge in a GitHub repo](#knowledge-in-a-github-repo)), and one Wingman for several businesses ([Hosting Wingman for several businesses](#hosting-wingman-for-several-businesses)). Next are evals, metrics and learning from what converted ([Coming next](#coming-next)). Connect a number through Meta's Cloud API ([Connect WhatsApp](#connect-whatsapp)), or try everything first with the built-in simulator that plays the lead in your browser.

| Simulator: you play the lead | Lead page: the conversation, the draft and your choices |
|---|---|
| ![The simulator: a chat list of simulator leads and Meera's conversation seen from her side, her messages on the right and the business's reply on the left](docs/images/simulator.png) | ![A lead page with a draft reply, the reasons it needs a person, and Send and Edit buttons](docs/images/lead.png) |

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
2. Open <http://localhost:8000/simulator> in a second tab. Pick **+ New lead**, give them a name and type as a lead would, e.g. *"when's the next event and how much?"* On a laptop, **Open the Desk side by side** puts the Desk in a window beside it, so you see both sides of the chat at once.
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

Set `KNOWLEDGE_DIR=./knowledge` in `.env` (git ignores `knowledge/`, so your business details never reach the repo). The folder has six files, and four more that are optional:

| File | What goes in it |
|---|---|
| `settings.yaml` | name, time zone, currency and how it is written, the assistant's opening disclosure, how long to wait for a lead to finish typing |
| `business.md` | who you are, who your customers are, how you sell, tone of voice, what you never say |
| `offerings.yaml` | what you sell: name, status (`current`, `upcoming` or `past`), date and place if any, price, payment link |
| `faqs.yaml` | common questions and their answers, each with optional tap buttons (see [Reply buttons](#reply-buttons)) |
| `policies.md` | refunds, age limits, house rules |
| `categories.yaml` | the kinds of questions you get; `sensitive: true` ones always go to a person |
| `templates.yaml` | *optional*: your WhatsApp message templates, what each is for and where its variables' values come from (see [WhatsApp templates](#whatsapp-templates)) |
| `path.yaml` | *optional*: your conversion path, the steps from first message to a sale (see [Conversion path](#conversion-path)) |
| `signals.yaml` | *optional*: the signals Wingman looks for in a lead's messages, such as `asked_price` (see [Signals you define](#signals-you-define)); without it, the six built-in ones |
| `rules.yaml` | *optional*: how those signals make a lead warm, cool or cold, with reasons (see [Interest](#interest-warm-cool-or-cold)); without it, the built-in rules |

In the Markdown files, each `## ` heading starts a section that drafts can cite. [`examples/`](examples) has two complete folders: `eventco` (sells on a phone call) and `shopco` (a home bakery that takes orders in the chat).

Check a folder before you use it:

```bash
uv run wingman check ./knowledge
# or, with Docker:
docker compose run --rm app wingman check /app/knowledge
```

It lists every problem it finds, such as a price that isn't a number, a payment link that isn't https, or an upcoming offering with none marked `current` (between events, mark every offering `past`). To see what a running Wingman knows, open **View the knowledge base** on the Settings page: every entry with the id drafts cite (such as `offering:ev1`). To change the knowledge from anywhere you can open the dashboard, press **Edit the files** on that page: each file opens as text, and **Check & save** runs the same checks as `wingman check` on the folder with your edit. The change is written and goes live only if everything passes; otherwise Wingman shows the problems, keeps your edit in the box and keeps using the previous version. If someone else saved the same file after you opened it, your save is refused rather than overwriting theirs. When the offerings come from `offerings_url`, they are changed at your API, not in the editor.

### Reply buttons

An FAQ can offer the lead up to three choices as tap buttons instead of asking them to type, such as a time for a call:

```yaml
- id: call-time
  question: When will you call me?
  answer: >-
    Our team calls between 11 AM and 9 PM, at the time that suits you. Tap the
    slot you prefer and we'll call you then.
  buttons: ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"]
```

When a draft cites that FAQ, it carries its buttons (the first cited FAQ with buttons; the model never makes them up). On the Desk they show under the draft; editing the text keeps them, and **Send without buttons** leaves them out. On the Cloud API the reply goes as an interactive message with reply buttons (WhatsApp allows at most 1024 characters of text with buttons; a longer reply is refused before sending, so shorten it or send it without them); through your own system they come in the relay payload's `buttons`; the simulator shows them as buttons to tap. A tap comes back as the lead's text message, the button's title, so signals, stages and drafting treat it like anything typed. `wingman check` refuses more than three buttons, a title over 20 characters, a blank one and the same title twice.

You can still edit the files in the folder directly. After editing them on disk, press **Reload** on the Settings page. If the new files have errors, Wingman shows them and keeps using the previous version. `wingman serve` won't start on a folder with errors.

Every set of files that goes live (at start, and from an editor save, a Reload or a restore) is kept in the database: **Versions** on the knowledge page lists the newest 50, with when and how each went live, the files it changed and its knowledge version id (the one each draft records, so you can look up what a draft was written from). Open one to compare its files with the live ones, and **Restore** to put them back: they are checked like an editor save and go live as a new version only if they pass. Offerings fetched from `offerings_url` aren't kept; a restore fetches them again.

Your own system can do the same with the API key, with the same checks. `GET /api/knowledge` gives the live version id and each file's `revision`; `GET /api/knowledge/files/{name}` gives one file as text, and `GET /api/knowledge/entries` the entries drafts cite, as the knowledge page shows them. `PUT /api/knowledge/files/{name}` with `{"text": "...", "revision": "..."}` saves a file: it goes live and is kept as a version only if the whole folder passes the checks (else `422 invalid_knowledge`, with `problems`, and nothing written); a revision that is no longer the file's answers `409 changed_since`, and offerings that come from `offerings_url` answer `409 offerings_from_api` (`409 offerings_sent` while your system sends them). `GET /api/knowledge/versions` and `GET /api/knowledge/versions/{id}` list and read the versions kept, `POST /api/knowledge/versions/{id}/restore` restores one, `POST /api/knowledge/reload` reads the folder again, and `POST /api/knowledge/templates/refresh` reads the templates from WhatsApp (`409 no_credentials` without them). Each new version sends a `knowledge.changed` event.

With docker compose the knowledge folder is mounted writable so the editor can save into it. The app runs as user id 10001: on Linux, let it write the folder (`sudo chown -R 10001 knowledge`), or saves are refused with "could not be written". Docker Desktop on macOS and Windows needs nothing.

### Knowledge in a GitHub repo

Keep the knowledge in a GitHub repo and every change is a pull request you review and merge; a merge goes live. To set it up:

1. **Make a private repo** with a `knowledge/` folder holding your knowledge files (start from `examples/eventco`), on a base branch such as `master`. Run `wingman check knowledge` on it first: a commit that fails the checks never goes live.
2. **Make a [fine-grained token](https://github.com/settings/personal-access-tokens)** for that one repo with **Contents: Read and write** and **Pull requests: Read and write**.
3. **Set** `KNOWLEDGE_REPO=owner/name` and `KNOWLEDGE_GITHUB_TOKEN` in `.env` (and `KNOWLEDGE_BRANCH`, `KNOWLEDGE_PATH` if yours differ), then restart. Wingman reads the branch, checks it and makes it live; the Knowledge page shows the live commit.
4. **Add a webhook** (optional, for seconds instead of the 5-minute check): payload URL `PUBLIC_BASE_URL` + `/webhooks/github`, content type `application/json`, the events **Pushes** and **Pull requests**, and a long random secret that you also set as `KNOWLEDGE_WEBHOOK_SECRET`.
5. **Edit, try, publish, merge.** Edits on the Knowledge page (or `PUT /api/knowledge/files/{name}`) go to a draft branch, not to leads. **Try the draft** shows the reply Wingman would draft from it beside the live one. **Publish as a pull request** opens the PR; review and merge it on GitHub, and it goes live.
6. **Wingman's own changes** (a templates **Refresh**, approving the setup agent's proposals, Meta's decision on a template you submitted) each open a PR of their own, listed under **Open changes from Wingman**; they go live when you merge them.

If a commit on the base branch fails the checks, the previous version keeps serving and the Knowledge page says why; fix it with another commit. If one of Wingman's PRs can't take in what went live since it was opened, the change is refused as a conflict (`409 conflict`) until you merge or close that PR on GitHub. The details:

To keep the knowledge in a GitHub repo, so every change is a commit you can review, set `KNOWLEDGE_REPO` (`owner/name`) and `KNOWLEDGE_GITHUB_TOKEN` in `.env`. The token is a [fine-grained token](https://github.com/settings/personal-access-tokens) for that one repo with **Contents: Read and write** and **Pull requests: Read and write** (Wingman commits your edits to a draft branch and publishes it as a pull request; it never pushes to the base branch or merges); it is never shown on a page, sent in an API answer or event, or logged. Wingman reads the files in `KNOWLEDGE_PATH` (`knowledge` by default) on the base branch `KNOWLEDGE_BRANCH` (`master`) through GitHub's API: no git or checkout is needed.

On start, Wingman reads the branch's newest commit, checks it like `wingman check`, writes it to the knowledge folder (`KNOWLEDGE_DIR`, created if missing) and makes it live. It checks for a new commit every `KNOWLEDGE_SYNC_SECONDS` (5 minutes by default) and when you press **Reload**; an unchanged commit fetches nothing. A commit whose files fail the checks never goes live: the previous version keeps serving and the problems show on the knowledge page. If GitHub can't be reached at start (a wrong token, a missing repo, no network), Wingman starts on the folder as it is and says why, then keeps trying. The knowledge page shows the repo, the live commit (linked to GitHub), when it last synced and the last problem; `GET /api/knowledge` gives the same under `repo`. Each commit that goes live is kept as a version (`how` `sync`, with its `commit`) and sends `knowledge.synced`.

To make a merge go live within seconds instead of at the next check, add a webhook to the repo (**Settings → Webhooks → Add webhook**): payload URL `PUBLIC_BASE_URL` + `/webhooks/github`, content type `application/json`, a long random secret (`openssl rand -hex 32`) that you also set as `KNOWLEDGE_WEBHOOK_SECRET`, and the events **Pushes** and **Pull requests**. Wingman checks each delivery's `X-Hub-Signature-256` and refuses (401) one that isn't signed with the secret. A push to the base branch only wakes the sync: the files are always read from GitHub's API, never taken from the delivery, and a burst of pushes runs one sync. Pushes to other branches, other repos and other events are acknowledged and ignored. The knowledge page shows the URL to use and the last signed delivery. Without the secret the route doesn't exist (404) and the regular check still syncs.

While the knowledge follows a repo, the editor and **Restore** don't change what is live: they change the **draft**, a branch in the repo (`KNOWLEDGE_DRAFT_BRANCH`, `wingman/draft` by default). **Check & save** checks the live files with the draft's changes as a save would, and only if every file passes commits the file to the draft branch as `KNOWLEDGE_COMMIT_NAME` <`KNOWLEDGE_COMMIT_EMAIL`>; leads keep getting the live knowledge until the draft is published and merged. A file someone saved into the draft since you opened it is refused, as before; if GitHub fails or doesn't answer, nothing is recorded and the editor says so. The knowledge page's **Draft** panel shows the files the draft changes, their diffs against the live files, whether it passes the checks, and **Discard the draft**, which deletes the branch. When a new commit goes live on the base branch, the draft is rebased onto it: a file the new commit didn't touch is carried over, a file both changed marks the draft in conflict until you save it again (your version wins), and a draft the base now matches is removed. **Try the draft** (on the Draft panel, or `POST /api/knowledge/draft/try` with `{"lead_id": ...}` or `{"message": "..."}`) shows the reply Wingman would draft from the draft knowledge beside the one from the live knowledge, for a lead's conversation or a typed message, each with what it cites and whether it would need a person; nothing is sent or saved, and its two Claude calls are counted like any other (against the API key that asked, else Wingman itself; nothing with `DRAFTER=fake`). It is refused with no draft (`404 no_draft`) or one that doesn't pass the checks (`409 draft_failing`). **Publish as a pull request** (on the Draft panel, with a title you can change from "Knowledge: <changed files>", or `POST /api/knowledge/draft/publish`) syncs first, rebasing the draft if the base moved, then opens a pull request from the draft branch into the base branch, listing the changed files, the check result, the version and a link back to Wingman, with `KNOWLEDGE_PR_LABELS` as labels. It is refused with no draft, a draft that doesn't pass the checks, or one in conflict. Review, approve and merge it on GitHub: Wingman never merges. Until it merges or closes, the draft is frozen: the panel shows "Published as PR #n (open)" and the draft's diff, but saves and restores are refused (`409 published`), and Wingman never moves the PR's branch, not even when the base moves. Change it on GitHub (reviewers push to the branch, **Update branch** brings in the base), or discard the draft, which deletes the branch and so closes the PR. Publishing checks the draft again first, so one whose offerings from `offerings_url` stopped passing is refused (`409 draft_failing`), and one refused while the offerings API was down goes through once it answers again. Wingman follows the pull request on every sync (and at once on a `pull_request` webhook delivery): when it is merged, Wingman syncs the merge, clears the draft and sends `knowledge.published`; edits saved here after that start a new draft. A pull request closed without merging keeps the draft, editable again at once, to change, publish again (a new pull request) or discard; Wingman's next save rebuilds the branch from the draft, so commits pushed to the closed PR aren't kept. If GitHub doesn't answer when the pull request is opened, Wingman looks it up by branch on its next check instead of opening a second one. `GET /api/knowledge/draft` (with the draft's `pull`) and `DELETE /api/knowledge/draft` do the same as the panel over the API; `PUT /api/knowledge/files/{name}` and restores answer `draft: true`. Each change to the draft sends `knowledge.draft_changed`. Wingman's own changes each open a pull request of their own, apart from the draft, on a branch `wingman/<kind>-<yyyymmdd-hhmm>-<n>` with what changed, why and the check result: **Refresh** on the Templates page (`POST /api/knowledge/templates/refresh`, or `wingman templates refresh` without a folder argument), approving the setup agent's changes (one PR for the template purposes and sources, one for `path.yaml`, which is built on the first while that is open so merging it alone brings both), and Meta's decision on a template submitted from Wingman. Each is checked with the live files first, and a change that fails the checks opens nothing. While a kind's PR is open, the next change of that kind adds a commit to it rather than opening another, on top of any commit a reviewer pushed there (a branch that moved while Wingman wrote is never overwritten; the change is refused and can be run again); once that PR has merged, the next change goes live with it first and opens a new one. If other changes went live while it was open, the next change first brings its branch up to date with them, as GitHub's **Update branch** would (a merge made by GitHub, keeping the PR's changes, any commits pushed to it and every other file); if they conflict, the change is refused (`409 conflict`) until the PR is merged or closed on GitHub. A setup approval whose read brings in a merge that changed the files the proposal was made on is refused as out of date. Nothing goes live until the PR is merged on GitHub; then the sync takes it live, rebases the draft and sends `knowledge.published` with the PR's kind. The refresh and approval answers say which PR they opened (`pull` on the API), and the Knowledge page lists **Open changes from Wingman**. `GET /api/knowledge/pulls` lists every knowledge pull request Wingman opened, the published draft's too, newest first, each with its `kind` (`draft`, `templates_refresh`, `setup_templates`, `setup_path` or `template_submission`), `number`, `url`, `title`, `branch`, `state`, `head_commit`, `merge_commit`, `created_at` and `updated_at`: the open and opening ones, or with `state=all` the merged and closed ones too. It reads what Wingman last saw (the sync and the webhook keep it current) and asks GitHub nothing; without a repo it answers `{"repo": null, "pulls": []}`. If GitHub fails, nothing is recorded; if it doesn't answer, Wingman looks the PR up by branch on its next check. A setup run (on the Setup page or `wingman setup` without a folder argument) reads `templates.yaml` as it is instead of refreshing it first. Changing a workspace's repo, base branch or folder in the repo drops its draft and stops following its open pull requests, but changes nothing on GitHub: merge or close those there first, as a new draft is refused while a pull request is still open from its branch. A file edited by hand in the folder is replaced by the next commit. Leave `KNOWLEDGE_REPO` empty to keep using the folder alone.

### Offerings from your own system

If your events, prices or stock already live in another system, the simplest way is to have that system send them to Wingman whenever they change, with an API key (see [Use Wingman from your own system](#use-wingman-from-your-own-system)):

```bash
curl -X PUT https://wingman.example.com/api/offerings \
  -H "Authorization: Bearer $WINGMAN_API_KEY" -H "Content-Type: application/json" \
  -d '{"offerings": [{"id": "ev1", "name": "Saturday Mixer, Bandra", "status": "current", "starts_at": "2026-12-19T19:00", "price": 1500, "payment_link": "https://pay.example.com/ev1", "details": "..."}]}'
```

The body is the whole list, with the same fields as `offerings.yaml`, replacing the last one. It is checked exactly as a file or a fetch from `offerings_url` is, together with the other knowledge files; offerings that fail a check answer `422 invalid_request` with each problem, and the live version stays. A list that passes is kept in the database, replaces whatever the knowledge folder has (`offerings.yaml` or `offerings_url`, which are then ignored, so having both is no longer an error and nothing is fetched) and is live at once: a new knowledge version, recorded by the next draft, and a `knowledge.changed` event with `how: "sent"`. Sending the same list again (in any key order) changes nothing but the time it was last sent. Wingman starts with the kept list after a restart, without asking your system. Reload, editor saves, restores and syncs from the knowledge repo keep it, and the editor won't change `offerings.yaml` while it is set. A lead linked to an offering the new list leaves out falls back to the next rule, as for any offering that goes away (see [Which offering a lead is about](#which-offering-a-lead-is-about)). `GET /api/offerings` gives the live offerings, where they come from (`source`: `api`, `url` or `file`) and when they were last sent; `DELETE /api/offerings` goes back to the folder's (refused with `409 folder_offerings_fail` if those don't pass). The Settings and Knowledge pages say "Offerings sent by your system at …".

Or serve the offerings from your system as JSON for Wingman to fetch. Delete `offerings.yaml` and add the address to `settings.yaml`:

```yaml
offerings_url: https://shop.example.com/api/offerings
```

The endpoint returns a JSON list with the same fields as `offerings.yaml` (`id`, `name`, `status`, `starts_at`, `location`, `price`, `payment_link`, `details`); [`examples/api/eventco-offerings.json`](examples/api/eventco-offerings.json) is eventco's as JSON. Set `OFFERINGS_API_TOKEN` in `.env` if it needs one: Wingman sends it as `Authorization: Bearer <token>`. The address must be `https://` (`http://localhost` is allowed for development), and redirects are not followed.

Wingman fetches the offerings on start, on **Reload** and every `OFFERINGS_REFRESH_SECONDS` (5 minutes by default), so a price change reaches the next draft without anyone pressing Reload. They are checked like the file (`wingman check` fetches them too), and the knowledge version includes them, so every draft records exactly which offerings it was checked against. If a fetch fails (no answer within 5 seconds, an answer other than 200, invalid JSON, or offerings that fail a check), the previous version stays live and the Settings page shows why. Each accepted answer is saved (`OFFERINGS_SAVED_COPY`), so Wingman also starts while your API is down; with neither the API nor a saved copy, `wingman serve` won't start. Having both `offerings_url` and `offerings.yaml` is an error (unless your system sends the offerings). Leave `offerings_url` out (or blank) to keep using `offerings.yaml`.

### WhatsApp templates

WhatsApp only lets a business message a lead more than 24 hours after the lead's last message with a template Meta has approved, and the conversion path (welcome, payment link, confirmation) is built from them. `templates.yaml` is where Wingman keeps them: for each template and language, its name, status (`approved`, `pending`, `rejected`, `paused`, `disabled`, or `missing` when it is no longer on the account), category (`marketing`, `utility` or `authentication`), its text and buttons, and its variables with an example value each. Two things in it are yours to fill in: each template's **purpose** (`welcome`, `payment_link`, `confirmation`, `reminder`, `follow_up`, `thank_you` or `other`) and, for each variable, where its value comes from (**source**: `lead.name`, `lead.phone`, `business.name`, `offering.name`, `offering.date`, `offering.time`, `offering.location`, `offering.price`, `offering.payment_link`, or `given` when it is supplied at send time, like a ticket number). Both examples have one. A template whose header is an image, video or document needs one more: **header_media**, the `https://` link to the file sent with it (`header_media: https://example.com/mixer.jpg`), since WhatsApp refuses a send without it. Meta's example image is only a preview handle, so Wingman can't take the link from the account.

Wingman reads the templates from your WhatsApp account. It needs only `WHATSAPP_ACCESS_TOKEN` (with the `whatsapp_business_management` permission) and `WHATSAPP_BUSINESS_ACCOUNT_ID`, so a business whose own system sends and receives its messages can set just those two. Then either press **Refresh from WhatsApp** on the **Templates** page (from the knowledge page), which saves the file like an editor save (checked, kept as a version and live at once), or run:

```bash
uv run wingman templates refresh ./knowledge
```

and press **Reload**. A refresh replaces Meta's side of each template and keeps the purpose, sources and `header_media` links you filled in (a link is dropped if the header is no longer an image, video or document). A template that is no longer on the account stays in the file marked `missing`, and is listed, so nothing you filled in disappears without you seeing it. A template WhatsApp lists but Wingman can't read keeps its last entry as it was, and if WhatsApp's list is cut short (more than 5,000 templates), none are marked missing. If a template that has a purpose, or that your [conversion path](#conversion-path) sends, gains a new variable, its source is set to `given` and listed, so you can say where it really comes from. A new language of a template that has a purpose gets the same purpose, and the sources of the variables it shares with the language already there. The file is rewritten each time, so comments you add to it are not kept. Without the credentials, write `templates.yaml` by hand in the editor.

`wingman check` makes sure a name appears once per language, that every `{{1}}` (or named `{{first_name}}`) in a template's header, body or button link has an entry under `variables` and the other way round, and that once a template has a purpose, each variable has a source. The conversion path sends them (see [Sending the path's templates](#sending-the-paths-templates)).

### Conversion path

`path.yaml` describes how a lead becomes a customer: an ordered list of steps, each either Wingman's (`kind: assistant`, such as sending the payment link) or yours (`kind: human`, such as a call). For each step you say when it starts (signals the lead shows, such as `ready_to_book`, each listed in `signals.yaml`, or one event), the template it sends if any, and the facts the lead must have seen first (`offering.name`, `offering.date`, `offering.time`, `offering.location`, `offering.price`, `offering.payment_link`, `offering.details`). The path also says how it ends (`close`, Wingman sends the last message, or `handoff`, a person takes over), which template marks a lead as converted (`confirmation_template`), and which click-to-WhatsApp ad is about which offering (`ads`). The built-in events are `first_message`, `template_sent` (the previous step's template went out), `outcome_positive` (the previous step, yours, went well), `payment_received` and `cancelled`; your own system's events are listed under `events`. Both examples have one: EventCo's is welcome → answer questions → call → payment link → ticket, ShopCo's is welcome → quote → payment link → order confirmation → hand over.

The Knowledge page shows the path as steps, and you edit it like the other files. `wingman check` makes sure stage ids and event names are unique, every signal a step starts on is in `signals.yaml` (or a built-in one when there is no `signals.yaml`), every event is a built-in one or listed, `template_sent` and `outcome_positive` follow a step that sends a template or is yours, every template the path names is in `templates.yaml` with a source for each variable, in every language, every current offering has the facts the steps need, and every ad maps to an offering. A template that isn't approved on WhatsApp right now is shown as a note, not an error, since Meta approves and pauses templates on its own. So is a template the path sends whose header is an image, video or document with no `header_media` link: it can't be sent until you add one, but the rest of the knowledge still works. 

#### Moving leads along the path

Each lead is at a stage of the path, and moves on when the path says so. A lead enters a stage when that stage's `when` is met: one of its signals, or its event. `first_message` is the lead's first message; `template_sent` is the template of the stage just before going out, sent by Wingman or reported by your system (`template` on `POST /api/messages/outbound`); `outcome_positive` is the human stage just before going well; `payment_received`, `cancelled` and your own events come from `POST /api/leads/events`, or from **Mark paid** and **Cancelled** on the Desk if you have no system to send them.

Leads only move forward, and can skip stages: a lead at Welcome who pays goes straight to Ticket, and a later question about the price doesn't take a paid lead back. Wingman replays what happened to the lead in the order it happened (events by `occurred_at`), so an event that arrives late still counts in its place, and a repeated event moves nothing. A change to `path.yaml` moves nobody: a lead keeps its stage, shown as removed if the path no longer has it, until something new moves it on. Leads that were there before the path are placed when Wingman starts.

The Desk shows the lead's stage, its step on the path and what moved it in. On the Leads page, rows show the stage, a Stage filter narrows the list to one stage, and **To call** lists the leads at a stage you do yourself (`kind: human`), warmest first. Each move is sent as `lead.stage_changed`, for every lead, relay leads too, and `GET /api/leads` has each lead's `stage` and the `stage` and `to_call` filters.

#### What the lead has been told

Leads often miss what the ad said: the date, the price, that it is a paid event. For each lead, Wingman works out which facts about its offering it has actually received, from the messages sent to it that were delivered (WhatsApp's delivered or read; for a relay lead, the status your system reports with `POST /api/messages/{ref}/status`). A message still at sent, or one that failed, counts for nothing.

A fact counts when a delivered message carries it: the date, time or price written in the text and the same as the offering's; the payment link; the name or location written out; and the details when the reply was a draft that cited the offering. A template is read the same way, from its text as sent, with its variables filled in. It is worked out against `offerings.yaml` as it is now, so after a price change, leads who were told the old price haven't seen the new one.

The drafter is told which of the next stage's `required_facts` the lead hasn't received yet (only those the offering has), and works them into its reply where they fit. The Desk's Stage section shows what the lead has seen and what is still to tell before the next stage. When the next stage asks for money (its template carries `offering.payment_link`), it says the stage waits until the lead has seen the rest, and Wingman holds such a template back until then (see [Sending the path's templates](#sending-the-paths-templates)).

#### What the drafter knows about the lead

With each draft, the drafter is told what has happened to the lead, so it can answer "I paid, where is my ticket?" or "nobody called me" from what actually happened: the lead's stage and when it entered it, its latest events (`payment_received`, `cancelled` and your own, up to five) with their times, the last call's outcome with its reason, and whether it converted for its offering. Times are in the knowledge's time zone and relative to now ("12 minutes ago"). Nothing new is stored: it is read from the stage, events, outcomes and conversions at drafting time, and left out for a lead nothing has happened to yet.

The drafter uses it only to answer the lead, in plain words, never quoting stage, event or outcome names. When the lead and the status disagree (the lead says they paid, no `payment_received` has arrived and more than half an hour has passed), it hands the lead to a person. A payment, a cancellation or a call outcome arriving for a lead supersedes a draft waiting for you (or one being written), and the lead's unanswered messages are drafted again with it, as for a change of offering.

#### The brief before a call, and how it went

A lead at a step you do yourself (a `human` stage, such as EventCo's Call) gets a brief: open it from a row on the Leads page's **To call** view, or **Open the brief** in the Desk's Stage section. It is one page, made for a phone: a Call button when the lead's id is a phone number, the stage and offering, how interested the lead looks and why, what it has seen and what is still to tell, its objections and questions in its own words, its own messages, and what was sent to it. Everything quoted there is the lead's own text.

The one part a model writes is the suggested opening line, labelled as a suggestion. It is written only when you ask for it, and kept until the conversation moves on; then the brief says so and offers to suggest it again. Your notes on the lead are saved with the brief.

After the call, record how it went: **Converted**, **Maybe**, **Not interested** or **No answer**, with a reason if you like. Converted counts as `outcome_positive`, so the lead moves on along the path (to EventCo's Payment link); Not interested closes the lead as lost and takes it off the To call view; Maybe and No answer keep it where it is. A later outcome replaces an earlier Not interested. Your own system can record the same with `POST /api/leads/outcomes` (`external_lead_id`, your own `external_outcome_id`, `outcome`, `reason`); sending the same id again changes nothing. Each outcome sends a `lead.outcome_recorded` event.

#### Sending the path's templates

For leads on Wingman's own WhatsApp number, Wingman sends the templates in `path.yaml`. (A lead that writes through your own system gets nothing from Wingman: your system sends its templates, and `lead.stage_changed` is its cue.) A template can reach a lead after the 24-hour window, when a free-text reply can't.

When a lead reaches an assistant stage with a template (EventCo's Welcome or Payment link), Wingman proposes sending it: the Desk's Stage section shows the template as the lead will read it, with each value filled from its `source` in `templates.yaml` (the lead's name, the offering's name, date, time, location, price or payment link). Change any value before sending, or dismiss it. A value with no source, or one the offering doesn't have, has to be filled in; Wingman won't send a template with a blank. A template with an image, video or document header goes out with the file its `header_media` link points at; the Desk shows the link above the text, and without one it says so and won't send it (the API answers `422 missing_header_media`). **Send a template…** on the Stage section sends any approved template by hand, and your own system can ask for one with `POST /api/leads/templates` (`lead_id`, your `external_send_id`, `template`, and any `values` by `<part> <key>`, such as `button 1 1`).

Like a category, each stage's template can be switched to automatic on the Settings page (Stage templates), which marks it ready once you've sent enough of its proposals unchanged. A stage that asks for money (its template carries the payment link) never sends by itself before the lead has seen its other required facts: the proposal waits, with a note saying what the lead hasn't seen yet. You can still send it yourself.

Your own system can read and change the same settings with the API key. `GET /api/settings` gives what the Settings page shows: each category's and stage's mode with its readiness (decided, sent unedited, the rate, ready or not), the drafting model and effort, the reply wait and whether WhatsApp is connected. `PUT /api/settings/categories/{id}/mode` and `PUT /api/settings/stages/{id}/mode` with `{"mode": "auto"}` switch one; before it is ready the answer is `409 not_ready` with its readiness, unless you add `"force": true`. `PUT /api/settings/drafting` with `{"model": "...", "effort": "..."}` and `PUT /api/settings/reply-wait` with `{"seconds": 30}` (`null` to use `settings.yaml` again) change the rest. Every change, from the page or the API, is kept with who made it (the key's name, or `dashboard`, and whether it was forced): `GET /api/settings/history` lists them, and each is sent as a `settings.changed` event. Settings in `.env` aren't changed this way.

#### Conversions

A lead converts when `path.yaml`'s `confirmation_template` (EventCo's `ticket_confirmation`) is sent to it: by Wingman, or by your own system when it reports the message with `POST /api/messages/outbound` and its `template`. It counts once per lead and offering, for the offering the lead is on when the confirmation goes out: a second ticket for the same event changes nothing, and a lead you move to the next event converts again when its next confirmation is sent. For a confirmation sent some other way, **Mark converted** on the Desk's Stage section, or `POST /api/leads/conversions` (`lead_id`, or your `external_lead_id`), records it the same way; marking a lead that already converted for its offering changes nothing. The Stage section shows **Converted** with how and when. Each conversion sends a `lead.converted` event.

The Overview's **Conversions** section counts, per offering, the leads it was about and how many converted, then all leads together, flagged as a small sample under 20 leads.

Your own system can show the same numbers: `GET /api/metrics/conversions` gives that table (`?from=2026-12-01&to=2026-12-31` keeps only leads first seen on those days, in the knowledge's time zone, with their conversions whenever they happened), and `GET /api/metrics/overview` gives the rest of the Overview: open, waiting, unanswered, high-priority and new chats, and today's and the last 7 days' leads, messages, median time to first reply, replies sent as drafted, edited, written by you or sent automatically, and reply windows missed.

### Which offering a lead is about

Every lead is about one offering, so its drafts are written for that event or product. Wingman picks it in this order:

1. **Your choice.** The Offering section of the chat info panel on the Desk shows the lead's offering and how it was picked; choose another there (for example to move a lead to the next event). Your choice always wins.
2. **The ad the lead came from.** A click-to-WhatsApp ad listed under `ads` in `path.yaml` links the lead to its offering on their first message. On the Cloud API Wingman reads the ad from Meta's webhook; a business's own system passes it as `ad_id` (above). An ad that isn't listed changes nothing.
3. **Wingman's suggestion.** When nothing above links the lead, the drafter says which offering the lead is asking about. It is shown as *suggested* until you confirm it.
4. **The current offering**, when nothing else applies.

Every change is kept, so you can see how a lead moved. The Leads page shows each lead's offering when one is linked. The drafter is told the lead's offering with each draft.

### Setup agent: a proposed path from your templates

Instead of filling in purposes, sources and `path.yaml` yourself, you can ask Claude to propose them:

```bash
uv run wingman setup ./knowledge
```

With the WhatsApp credentials set, it first reads your templates from WhatsApp (as `templates refresh` does). Then a Claude agent reads `templates.yaml`, `business.md`, `offerings.yaml` and any `path.yaml`, and proposes each template's purpose and each variable's source, and a conversion path: a business that confirms bookings on a call gets a call step before the payment link, one that sells in chat ends with `close`. Each choice comes with a one-line reason. It also lists the **missing templates**: for each of welcome, payment link, confirmation, thank you, reminder and follow-up, whether there is none or none approved on WhatsApp.

The agent can only read. Its proposal is the two files as they would be, shown as diffs against yours, and is checked with the same checks as `wingman check` (a proposal that fails is sent back to the agent once with the problems; if it still fails, it is kept and the problems are shown with it). Nothing is written to the knowledge folder: each proposal is saved in the database with its reasons, the missing templates, the model, the prompt version and what it cost, for you to review. It uses the model and effort chosen on the Settings page and needs Claude credentials, like drafting.

The **Setup** page in the dashboard does the same from a button: *Run setup* asks the agent in the background, and the page updates by itself when the proposal is ready. Each change is a card: one per template (its purpose and where its variables come from) and one for the whole conversion path, with the reason and, on demand, the change to the file. **Approve** saves just that change the way any knowledge edit is saved: checked together with everything already live, kept as a version (so it can be undone from Knowledge › Versions) and live at once. A change that doesn't pass the checks is not saved and says why; approving the templates a path needs first usually fixes it. **Reject** writes nothing. *Approve all* saves the rest, the templates together and then the path. If a knowledge file changes after a proposal was made, other than through the proposal's own approvals, the proposal is marked out of date and can only be read; run setup again.

**Drafting the missing templates.** Next to each missing template on the Setup page, *Draft it* asks Claude to write one in your tone (from `business.md`), using only facts from your files: name, language, header, message, footer, buttons, and each variable with an example and where its value comes from. Every draft is checked against Meta's rules before you see it (name format, length limits, variables numbered `{{1}}`, `{{2}}`, … with no gaps and not at the very start or end, an example for each, button limits); a draft that breaks one goes back to Claude once. Each draft says which category it suggests (utility or marketing) and why, and that Meta may change the category when it reviews it, which changes what each message costs. You can **edit** it (your version is kept next to Claude's), **regenerate** it with a note such as "shorter, mention the venue", **approve** it (ready to submit; *Copy for Meta* gives the request body for businesses that submit templates their own way) or **throw it away**.

**Submitting a draft to WhatsApp.** With `WHATSAPP_ACCESS_TOKEN` and `WHATSAPP_BUSINESS_ACCOUNT_ID` set, an approved draft has **Submit to WhatsApp**: Wingman creates the template on your WhatsApp business account, with the example values Meta asks for. If Meta refuses it (a name already taken, a rule Meta enforces that Wingman doesn't), its reason is shown and nothing is marked submitted. Meta then reviews it, usually within a day. Its decision reaches Wingman on the WhatsApp webhook (subscribe to **message_template_status_update** and **template_category_update** as well as **messages**), or with *Check with WhatsApp* on the draft if a webhook didn't arrive. You get a notification when Meta decides. An **approved** template is added to `templates.yaml` with the draft's purpose and value sources, saved as a new knowledge version, so your conversion path can send it. A **rejected** or **paused** one shows Meta's reason on the draft, next to the editor and on the Templates page: change it, approve it and submit it again. If Meta **changes the category** (utility to marketing, say), the draft says so, since that changes what each message costs. Without the credentials there is no Submit button; use *Copy for Meta* to submit the template your own way.

**From your own system.** The same steps work with the API key. `POST /api/setup/runs` starts a run (`202`, with its `id`; `409 already_running` while one is going) and `GET /api/setup/runs/{id}` gives its state, then its proposal: one item per template and one for the path, each with its reason, diff and state, plus the missing templates and the cost. `GET /api/setup/proposals/{id}` reads a proposal any time. `POST /api/setup/proposals/{id}/items/{item}/approve` (or `/reject`, or `POST .../approve-all`) decides on a change exactly as the cards do: checked with everything live and kept as a version (`422 invalid_knowledge` when it doesn't pass), and refused with `409 out_of_date` or `not_latest` like the page. Template drafts are at `/api/setup/template-drafts`: `POST` with `{"purpose": "thank_you", "note": "..."}` drafts one, `GET` reads them, `PUT /{id}` saves your own version (`{"draft": {...}, "revision": n}`), and `/{id}/regenerate` (with a `note`), `/{id}/approve`, `/{id}/discard` and `/{id}/submit` do what the buttons do; each draft carries `copy_for_meta`, the request body for businesses that submit templates their own way, and `POST /api/setup/template-drafts/check` checks with WhatsApp. Pass the `revision` you saw so an older copy can't overwrite a newer one (`409 changed`). Claude's spend for runs, drafts and regenerations counts against your key. A finished run sends `setup.proposal_ready` and Meta's decision on a submitted draft sends `template.status_changed` (see [Events](#events-what-happens-in-wingman-posted-to-your-system)).

To score the agent on three sample template sets (EventCo, ShopCo and an untidy account), which costs a few cents:

```bash
uv run python scripts/eval_setup.py
```

To draft every missing template for EventCo and ShopCo and read them by hand (a few cents):

```bash
uv run python scripts/eval_drafts.py --out drafts.md
```

## Connect WhatsApp

Wingman talks to WhatsApp through Meta's official Cloud API. You need a Meta (Facebook) account, a phone number that isn't already on the WhatsApp or WhatsApp Business app, and Wingman running at a public **HTTPS** address (Meta won't call plain HTTP or `localhost`). Start with Meta's free test number; adding your own number later changes only the phone number ID.

Meta's [WhatsApp Business Tools MCP](https://developers.facebook.com/docs/whatsapp) can do steps 1 to 4 for you from Claude. Wingman itself never depends on it: at runtime it uses its own Cloud API client.

1. **Create the app.** At [developers.facebook.com](https://developers.facebook.com/apps) create an app of type *Business*, connect it to your business portfolio and add the **WhatsApp** product. Meta gives you a test number.
2. **Note the IDs.** On *WhatsApp > API Setup*, copy the **Phone number ID** and the **WhatsApp Business Account ID**. While you use the test number, add the phones you'll test from under *To*: a test number can only message numbers on that list.
3. **Make a permanent token.** The token on *API Setup* expires after a day. In [Business settings](https://business.facebook.com/settings) > *Users > System users*, add a system user (role *Admin*), assign it your app and your WhatsApp account (full control), then **Generate new token** for the app with the permissions `whatsapp_business_messaging` and `whatsapp_business_management` and expiry *Never*. Copy it now; Meta shows it once.
4. **Copy the app secret.** *App settings > Basic > App secret*. Wingman uses it to check that every webhook call really comes from Meta.
5. **Fill in `.env`** and restart Wingman (`docker compose up -d`, or stop and start `wingman serve`):

   ```
   PUBLIC_BASE_URL=https://wingman.example.com
   WHATSAPP_ACCESS_TOKEN=...        # the system user's token
   WHATSAPP_PHONE_NUMBER_ID=...
   WHATSAPP_BUSINESS_ACCOUNT_ID=...
   WHATSAPP_APP_SECRET=...
   WHATSAPP_VERIFY_TOKEN=...        # any long random value: openssl rand -hex 24
   ```

   Set all four of token, phone number ID, app secret and verify token, or none: with only some of them `wingman serve` stops and says which are missing. The business account ID is what [templates](#whatsapp-templates) are read from; the token and the business account ID on their own read templates without connecting the number.
6. **Point Meta's webhook at Wingman.** On *WhatsApp > Configuration*, set the callback URL to `PUBLIC_BASE_URL` + `/webhooks/whatsapp` (for example `https://wingman.example.com/webhooks/whatsapp`) and the verify token to the same value as `WHATSAPP_VERIFY_TOKEN`, then **Verify and save**. Under *Webhook fields*, subscribe to **messages**, and to **message_template_status_update** and **template_category_update** if you'll submit templates from Wingman. (A Wingman that hosts several businesses gives each its own callback URL: see [workspaces](#workspaces-and-the-admin-api).)
7. **Try it.** Send a message from a phone on your list to the test number. Within a few seconds the lead appears in Wingman with a draft; press **Send** and the reply reaches the phone, with ticks on the lead page as WhatsApp reports it delivered and read.

**When nothing arrives:**

- *Verify and save fails:* Wingman isn't reachable over public HTTPS at that URL, isn't running with the WhatsApp settings (the route exists only when all four are set), or the verify token differs. `curl https://wingman.example.com/healthz` should answer from outside your network.
- *Verified, but messages don't show up:* the **messages** field isn't subscribed, or the app secret is wrong (Wingman logs `missing or wrong signature` and refuses the call). If you added your own number, make sure the app is subscribed to its WhatsApp account: `curl -X POST "https://graph.facebook.com/v23.0/<business-account-id>/subscribed_apps" -H "Authorization: Bearer <token>"`.
- *Messages arrive but replies fail:* the lead page says why in a sentence. *Access token refused*: the token expired or lacks a permission (step 3). *Test number can only message numbers on its allowed list*: add the phone under *To* (step 2). *Reply window has closed*: the lead's last message is more than 24 hours old, so only an approved template can reach them.
- *Logs:* Wingman never logs message text, phone numbers or secrets, so the log line tells you which check failed, not what was sent.

## Use Wingman from your own system

If your business already runs its own system in front of its WhatsApp number (it receives Meta's webhook, sends through a provider, runs flows), Wingman can be the conversation layer behind it: your system passes leads' messages in, Wingman drafts, and you approve in Wingman's Desk.

**Connecting a system built for Wingman** takes two steps:

1. On the Settings page, under *API keys*, make a key named after the system and copy it (see [Keys and usage](#keys-and-usage)).
2. Give your system Wingman's address and that key.

That's all. The system sets where replies and events go, with secrets it makes itself ([`PUT /api/integration`](#your-system-where-replies-and-events-go)), and sends its offerings whenever they change ([`PUT /api/offerings`](#offerings-from-your-own-system)). Nothing goes in Wingman's `.env` or `settings.yaml`, and nothing needs a restart. The Settings page then shows the relay and events as "set over the API" and the offerings as "sent by your system". The `.env` values and `offerings_url` described below are only for a system that can't make those calls.

Everything the dashboard can do, your system can do through the API, except signing in and the simulator; making and revoking keys is for the host's [admin API](#workspaces-and-the-admin-api) (a test, `tests/web/test_api_parity.py`, keeps it that way). The API is grouped by area:

| Area | What it covers |
|---|---|
| [Keys and usage](#keys-and-usage) | Your API key, and each key's calls and Claude spend (`/api/usage`) |
| [Messages](#messages) | Messages a lead sent or your system sent, replies Wingman hands to your system, and delivery reports (`/api/messages`) |
| [Approvals](#approvals-decide-drafts-in-your-own-system) | Drafts waiting for a person (`/api/drafts`) |
| [Leads](#leads) | The lead list, one lead, replying or marking it handled, its offering, events, outcomes, conversions, call brief and template proposals (`/api/leads`) |
| [Knowledge](#knowledge) | The knowledge files, their versions, reloading and the template list (`/api/knowledge`), and the offerings your system sends (`/api/offerings`) |
| [Setup](#setup) | The setup agent's runs and proposals, and template drafts for Meta (`/api/setup`) |
| [Settings](#settings) | Automatic sending, drafting, the reply wait and the WhatsApp check (`/api/settings`) |
| [Your system](#your-system-where-replies-and-events-go) | Where replies to your leads and events go, and the secrets that sign them (`/api/integration`) |
| [Metrics](#metrics) | The Overview's numbers and the events still waiting or dead (`/api/metrics`, `/api/events`) |
| [Events](#events-what-happens-in-wingman-posted-to-your-system) | What Wingman posts to your system when something happens |
| [Admin](#workspaces-and-the-admin-api) | For whoever hosts Wingman, with its own key: making, changing and suspending workspaces, and what each spent on Claude (`/api/admin`) |

The full description is the OpenAPI document at `/api/openapi.json` (it needs the key too). Errors are JSON, `{"error": {"code": "invalid_request", "message": "...", "problems": [...]}}`, with `401` for a missing, wrong or revoked key, `409` when a message id is already used for another lead, and `422` for an invalid body. The document groups the routes by these areas and has an example of every request and response.

### Keys and usage

On the Settings page, under *API keys*, give the key the name of the system that will use it (for example "Your CRM") and copy the secret it shows: it starts with `wm_live_` and is shown only this once (Wingman keeps only a hash of it). Every `/api/` call sends it as `Authorization: Bearer <key>`; a missing, wrong or revoked key gets `401`. Give each system its own key, so you can see what each one does and revoke one without touching the others; revoking takes effect at once, with no restart. A key never opens the dashboard.

`WINGMAN_API_KEY` in `.env` (at least 32 characters) still works: it is listed as the key "from .env". It is the fallback for setups from before keys; prefer keys made in the dashboard. Changing or removing it in `.env` revokes the old value at the next start.

**Usage.** Every call made with a key is recorded against it: the method, the route's pattern (such as `/api/messages/{ref}/status`, never the raw path, so no phone number or id is kept), the status and how long it took, never anything from the body. The Settings page shows calls and errors per key per day for the last 30 days, and `GET /api/usage?from=2026-12-01&to=2026-12-23&key=3` gives the same (UTC days, both included; the last 30 days by default). Usage is kept for 90 days.

**Claude spend.** Every call Wingman makes to Claude is priced at Claude's list prices and recorded against the key that caused it: a draft counts against the key that passed in the message it answers (`POST /api/messages/inbound`), and an opening line, setup run or template draft asked for through the API against the key that asked. The rest (the dashboard, Cloud API and simulator leads, the CLI) is *Wingman itself*. The Settings page and `GET /api/usage` show, per key per day, the Claude calls, their cost in US dollars and their tokens next to the API calls, so you can bill each system for what it uses. Drafts from before this release were priced from their stored tokens and count as Wingman itself. `paid_by` splits the same calls by whose Anthropic key they were made with: the workspace's `own`, or the `host`'s (see [Claude keys and caps](#claude-keys-and-caps)).

### Workspaces and the admin API

A workspace is one business in a Wingman that hosts several: its own leads, settings and API keys. A new or upgraded Wingman has one, `default`, and needs nothing from this section. To set one up for a business, step by step, see [Hosting Wingman for several businesses](#hosting-wingman-for-several-businesses).

**A key opens one workspace.** Nothing in a call says which workspace it is for: the key does. Lists and counts hold only that workspace's rows, and another workspace's id answers `404`, exactly like an id that doesn't exist. A key made on the Settings page opens the workspace the dashboard shows then; `WINGMAN_API_KEY` opens the default one.

**What a workspace has of its own.** Its knowledge, its channels, its Claude key or a budget on the host's, and its background work (its leads' drafts, stage moves, automatic templates and events), all described below. Its system does with its key what the default workspace's does.

**The dashboard is the host's.** One password opens it, for every workspace; the businesses themselves don't log in. It shows one workspace at a time:

- **Switching:** once there is a second workspace, the header names the one shown, with its status, and its menu changes it. Every page then shows and changes that workspace only. The choice goes for every tab. A page still open on another workspace says so, keeps what you typed and offers to switch back; until then nothing can be sent or saved from it. The address of a lead of another workspace answers "not found", with a button to switch.
- **A suspended workspace** can be looked at, not changed, until it is resumed.
- **The Workspaces page** (`/workspaces`, linked at the bottom of Settings) lists them with their leads, spend this month on the host's Claude key and its cap, last activity, and whether their knowledge and channels are ready. There you make a workspace (its first key and webhook URL are shown this once; the admin API also gives the URL later), change its [own settings](#configuration), make and revoke its keys, and suspend or resume it. A stored secret shows only as a hint; leaving its box blank keeps it. The settings that belong to the whole server are listed there too, read-only: they are set in `.env`.

**How background work is shared.** Each pass goes over every active workspace, with that workspace's own knowledge, channels and settings:

- **Drafting:** the workspaces take turns, one lead at a time, so many waiting leads in one don't hold up another's. After 30 seconds a pass starts no more leads once each workspace has had one; the rest are still due and the next pass takes them, again in turns. With only one active workspace a pass has no such limit. Drafts are still written one after another, so a slow answer from Claude delays the next turn by that much.
- **A workspace whose knowledge isn't ready** is skipped, with the reason in the log once, and tried again about once a minute; its leads stay due and nobody else's wait.
- **Events, offerings and repos:** each workspace's events are sent on a thread of its own, and its `offerings_url` and repo are checked on threads of their own at the host's intervals, so a slow address delays only its own workspace.
- **A suspended workspace** gets none of this. A lead picked just before is not drafted, a draft being written then is not sent, and its leads stay due and its events pending until it is resumed.
- **Setup runs:** one at a time in each workspace.

**Knowledge per workspace.** Each workspace has its own knowledge, offerings, versions, draft and pull requests:

- **A folder:** `<KNOWLEDGE_ROOT>/<slug>` on the server (`./knowledge/workspaces/acme-events`), holding the same files as any [knowledge folder](#your-own-business). Put them there, check them with `uv run wingman check --workspace acme-events`, then call `POST /api/knowledge/reload` with the workspace's key. The default workspace keeps using `KNOWLEDGE_DIR`; `knowledge_dir` can't be set for another.
- **Or a repo:** store `knowledge_repo` and `knowledge_github_token` in its settings (and `knowledge_webhook_secret` for the [webhook](#knowledge-in-a-github-repo), at the same `/webhooks/github` address); Wingman fills the folder from it. A repo belongs to one workspace: a second one that names it is refused. A delivery counts only for the workspace whose repo it names, and only when signed with that workspace's secret. Without the webhook, a merge is found by the regular check (`KNOWLEDGE_SYNC_SECONDS`), or at once with `POST /api/knowledge/reload`.
- **Offerings:** sent with that workspace's key (`PUT /api/offerings`), or fetched from the `offerings_url` in its `settings.yaml` with its own `offerings_api_token`. Its last fetched copy is kept beside `OFFERINGS_SAVED_COPY`, as `offerings.<slug>.json`.

While a workspace's knowledge doesn't load or doesn't pass its checks, the calls that need it answer `409` with the code `knowledge_not_ready` and what is wrong in `problems`; Wingman and the other workspaces keep running. Fix the files or the settings: Reload tries again at once, any other call after a few seconds. A change of a workspace's knowledge settings applies to its next call, without a restart.

**Each workspace has its own channels**, from its own settings and never another's:

- **WhatsApp:** its number is connected with its `whatsapp_*` settings, and Meta calls it on its own path: give Meta the `whatsapp_webhook_url` that the admin API shows for the workspace (`PUBLIC_BASE_URL` + `/webhooks/whatsapp/<token>`, a random token made with the workspace) and its own verify token. A delivery not signed with that workspace's app secret is `401`; one for a phone number that isn't the workspace's is refused with `403` and logged, never stored. `/webhooks/whatsapp` stays the default workspace's. So each number needs its own callback URL at Meta, for example from a Meta app of its own. A workspace without these settings has no WhatsApp channel.
- **Relay and events:** its replies and events go to the addresses its own system sets with [`PUT /api/integration`](#your-system-where-replies-and-events-go), or its settings', signed with its own secrets. Without a relay address its replies are refused; without an events address its events aren't kept. An events address that is slow or down delays nobody else's events.
- **Alerts:** they go to its own `ntfy_topic`; without one, to the `NTFY_TOPIC` in `.env`, with the workspace's name in the title.

#### Claude keys and caps

**Whose key.** A workspace with an `anthropic_api_key` in its settings is drafted for with that key: its drafts, opening lines, setup runs and template drafts all use it. One without uses the host's, the `ANTHROPIC_API_KEY` in `.env`. Its `wingman_model`, `wingman_effort` and `drafter` are its own too. Each call is recorded with who paid, `own` or `host`, never with the key. For the default workspace, the key in `.env` is the host's; one stored for it over the admin API is its own.

**A monthly cap on the host's key.** Set `host_key_monthly_cap_usd` in a workspace's settings (`HOST_KEY_MONTHLY_CAP_USD` in `.env` for the default one; blank for no cap). It counts what the workspace spent on the host's key in the calendar month (UTC), at Claude's list prices. Once that is reached:

- its drafts go to a person, with the reason "Claude budget for this month reached";
- setup runs, template drafts, trying a knowledge draft and new opening lines answer `409` with the code `budget_reached`;
- it gets one alert and one `workspace.budget_reached` event that month.

A new month, a higher cap or a key of its own applies from the next call. A workspace on its own key is never capped. The cap is a soft stop, checked before each piece of work: a call's cost is known only once Claude has answered, so two drafts written at once just under the cap both go through, a setup run that has started finishes, and a call on a model without a list price counts as nothing. Leave a little room below what you really can't exceed.

**An own key that Anthropic refuses** (`401`) is never replaced by the host's. The workspace gets an alert, its drafts go to a person until the key is changed, and `GET /api/settings` says since when in `claude.key_refused_at`, beside whose key is used, the cap and what is spent.

**What to bill.** `GET /api/admin/usage?month=2026-12` lists every workspace's calls and spend in that month, on the host's key and on its own.

**The admin API** is for whoever hosts Wingman. Set `WINGMAN_ADMIN_KEY` (`openssl rand -hex 32`) and send it as `Authorization: Bearer <key>`; unset, every route below answers `404`. It opens nothing but these routes, and a workspace's key gets `401` on them:

```bash
curl -X POST http://localhost:8000/api/admin/workspaces \
  -H "Authorization: Bearer $WINGMAN_ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"slug": "acme-events", "name": "Acme Events", "settings": {"wingman_effort": "low"}}'
```

| Route | What it does |
|---|---|
| `POST /api/admin/workspaces` | Makes a workspace and its first key, named `operator`. The key's `secret` is in this answer only. `409 slug_taken` if the slug is used |
| `GET /api/admin/workspaces`, `GET .../{slug}` | Every workspace; one with its status, stored settings (a secret only as a hint), keys, last activity and the `whatsapp_webhook_url` to give Meta |
| `PUT .../{slug}/settings` | Changes the [workspace's settings](#configuration) given, by their `.env` names in lower case; `null` clears one. `422` with `problems` if they don't pass, and then nothing changes |
| `POST .../{slug}/keys`, `DELETE .../{slug}/keys/{id}` | Makes another key (its secret shown once); revokes one at once |
| `POST .../{slug}/suspend`, `POST .../{slug}/resume` | A suspended workspace's keys get `403` with the code `workspace_suspended`, and WhatsApp messages to its number are answered `200` and dropped, not stored; its background work stops and its events wait; its data is kept |
| `GET /api/admin/usage?month=YYYY-MM` | What each workspace spent on Claude in the month (UTC; this one by default), on the host's key and on its own, with its cap |

There is no deleting a workspace. Each change is kept in that workspace's settings history (`GET /api/settings/history`) and logged, and never sent to another workspace's events address.

The same from the command line, on the server:

```bash
uv run wingman workspaces create acme-events "Acme Events" --settings settings.json
uv run wingman workspaces list
uv run wingman workspaces suspend acme-events
uv run wingman workspaces resume acme-events
```

### Your system: where replies and events go

Your system tells Wingman where to hand replies to the leads it passed in (the relay) and where to post [events](#events-what-happens-in-wingman-posted-to-your-system), with the secret that signs each, in one call. Nothing goes in Wingman's `.env` and nothing needs a restart: the next reply and the next event use the new values, and an event still waiting is signed with the secret current when it goes out.

```bash
curl -X PUT https://wingman.example.com/api/integration \
  -H "Authorization: Bearer $WINGMAN_API_KEY" -H "Content-Type: application/json" \
  -d '{"relay": {"send_url": "https://your-system.example.com/wingman/send", "secret": "..."},
       "events": {"url": "https://your-system.example.com/wingman/events", "secret": "..."}}'
```

Send both parts every time; each replaces the last, and `null` clears one. Each address must be `http://` or `https://` and each secret at least 32 characters (`openssl rand -hex 32`); anything else is `422` and changes nothing. Make the secrets in your system and keep them there: Wingman never shows one again. `GET /api/integration` says what applies now, without the secrets: `{"relay": {"send_url", "secret_set", "source"}, "events": {"url", "secret_set", "source"}, "updated_at"}`, where `source` is `api` (set here), `settings` (stored in the [workspace's settings](#configuration)), `env` (from `.env`) or null (nothing set).

Both routes are about the workspace whose key calls them. What your system sets here wins over `RELAY_SEND_URL`/`RELAY_SECRET` and `EVENTS_URL`/`EVENTS_SECRET` in `.env`, and over the same settings stored for the workspace; with a part set to `null`, those apply again. Those stay for running Wingman without a system that sets them. The Settings page shows each address and where it came from.

### Messages

1. **Pass in each message a lead sends** (repeats are safe: the same `external_message_id` is stored once and answers `"duplicate": true`):

   ```bash
   curl -X POST https://wingman.example.com/api/messages/inbound \
     -H "Authorization: Bearer $WINGMAN_API_KEY" -H "Content-Type: application/json" \
     -d '{"external_lead_id": "919812345678", "external_message_id": "wamid.HBgM...",
          "kind": "text", "body": "How much is the Saturday mixer?",
          "sent_at": "2026-12-21T10:00:00+05:30", "display_name": "Asha"}'
   # {"lead_id": 12, "message_id": 340, "duplicate": false}
   ```

   Anything that isn't text (a photo, a voice note) goes as `"kind": "other", "label": "image"`; a person answers it. If the lead came from a click-to-WhatsApp ad, pass Meta's `referral.source_id` as `"ad_id"`: a lead from an ad listed in `path.yaml` `ads` is about that ad's offering (see [Which offering a lead is about](#which-offering-a-lead-is-about)).
2. **Tell Wingman about messages your system sent itself** (a template, a flow, a person replying in your own chat), so it never drafts an answer to something already answered. A waiting draft is closed as "replied", as if you had replied yourself:

   ```bash
   curl -X POST https://wingman.example.com/api/messages/outbound \
     -H "Authorization: Bearer $WINGMAN_API_KEY" -H "Content-Type: application/json" \
     -d '{"external_lead_id": "919812345678", "external_message_id": "wamid.HBgN...",
          "text": "Hi Asha! Tickets are ₹1500.", "template": "mixer_offer",
          "sent_at": "2026-12-21T10:02:00+05:30"}'
   ```
3. **Let Wingman hand replies to your system.** When you (or an automatic category) send a reply to a lead your system passed in, Wingman posts it to your endpoint and your system delivers it. A lead that came through the Cloud API is always answered through the Cloud API; a lead your system passed in always goes through your system. Your system sets the address and its secret with [`PUT /api/integration`](#your-system-where-replies-and-events-go). Only if no system sets them over the API, set both in `.env` and restart:

   ```
   RELAY_SEND_URL=https://your-system.example.com/wingman/send
   RELAY_SECRET=...   # openssl rand -hex 32; your system checks signatures with it
   ```

   Each reply arrives as one `POST`:

   ```
   X-Wingman-Timestamp: 1766300000
   X-Wingman-Signature-256: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>" with RELAY_SECRET>
   Idempotency-Key: 3f9c…

   {"lead": {"external_id": "919812345678", "wingman_id": 12}, "text": "The mixer is ₹1500.",
    "draft_id": 87, "idempotency_key": "3f9c…"}
   ```

   A reply with [tap buttons](#reply-buttons) also has `"buttons": ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"]`: send them as WhatsApp reply buttons under the text (an interactive message of type `button`), and pass a tap back as the lead's text message.

   Answer `2xx` with `{"message_id": "<your id for it, e.g. Meta's wamid>"}` once you've accepted it. Any other answer, no `message_id`, or no answer within 10 seconds means not sent: the owner sees why in the reply box, and an automatic reply goes to the owner's queue instead. Wingman never retries by itself. If the owner sends the same reply again (same lead, same text, nothing new from the lead), it carries the **same** idempotency key, so treat a key you've already accepted as a repeat and answer the same `message_id` without sending twice.

   Check every call before trusting it, and refuse old ones (a replay):

   ```python
   import hashlib, hmac, time


   def from_wingman(secret: str, body: bytes, timestamp: str, signature: str) -> bool:
       if abs(time.time() - int(timestamp)) > 300:
           return False
       expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
       return hmac.compare_digest("sha256=" + expected.hexdigest(), signature)
   ```

4. **Report how far each reply got.** As your provider tells you, post `sent`, `delivered`, `read` or `failed` to Wingman, by your id (`?by=external_id`) or Wingman's message id:

   ```bash
   curl -X POST "https://wingman.example.com/api/messages/wamid.HBgO.../status?by=external_id" \
     -H "Authorization: Bearer $WINGMAN_API_KEY" -H "Content-Type: application/json" \
     -d '{"status": "failed", "error_code": 131026, "error": "Message undeliverable"}'
   ```

   Statuses only move forward, and the lead page shows the ticks. A failure puts the lead back in your waiting list and sends one alert; pass Meta's error code when you have it, so the owner sees what it means. Without `RELAY_SEND_URL`, a reply to a lead your system passed in is refused with a note to answer from your own system.


### Approvals: decide drafts in your own system

Your staff can approve drafts in your own UI instead of Wingman's Desk; both stay usable, and the same rules and records apply to each. With the same API key:

- `GET /api/drafts?status=pending&lead_id=&since=&limit=&cursor=` lists drafts newest first (`status` defaults to `pending`; `all` for every status). It is for catching up; the `draft.needs_approval` and `draft.decided` events push changes as they happen.
- `GET /api/drafts/{id}` has the reply, citations, failed checks, categories, why it needs a person, its status, `decided_by` and `decided_at`, and the lead's last 20 messages.
- Fact marks (the Desk's highlights): `GET /api/drafts/{id}` also has `fact_marks`, each price, date, time, link and phone number in the reply as `{start, end, kind, ok, note}`, and `checks_now`, the checks it fails against the knowledge now (`check_failures` stays what it failed when drafted, which routed it). `POST /api/drafts/{id}/check` with `{"text"}` (up to 4096 characters) answers `{fact_marks, check_failures}` for an edited reply, with the draft's citations, against the knowledge now; it stores nothing, calls no model and works on a draft in any status. Both judge relative dates at the draft's own time, as the Desk does. `start` and `end` count Unicode code points of the text as sent, not UTF-16 units: in JavaScript, slice `Array.from(text)`, not `text`, or an emoji before a price shifts the mark.
- `POST /api/drafts/{id}/send` sends it, as written or with an edited `text` (then `sent_edited`); `POST /api/drafts/{id}/reply` sends the person's own `text` instead (`replied_by_owner`); `POST /api/drafts/{id}/handled-outside` sends nothing. Each needs `decided_by`, the person's name (up to 100 characters):

  ```bash
  curl -X POST https://wingman.example.com/api/drafts/42/send \
    -H "Authorization: Bearer $WINGMAN_API_KEY" -H "Content-Type: application/json" \
    -d '{"decided_by": "Priya", "text": "Hi Asha, the mixer is ₹1500."}'
  ```

Each action acts only while that draft is still pending, so a screen that has fallen behind can't answer a lead that has moved on. Otherwise it answers `409 draft_not_pending` with the draft's current `status`, `decided_by` and `decided_at`, so a retry after a lost answer can tell its own decision from someone else's. When the lead's last message is over 24 hours old, the answer is `409 window_closed` and the draft is saved as `expired`. A channel that fails to send answers `502 send_failed` and the draft stays pending. A reply with no draft goes through `POST /api/messages/outbound`, as before.

### Leads

The lead list, in the order to deal with them, one lead as the Desk shows it, the brief before a call and the template proposals are described with [the lead list](#the-lead-list-whom-to-deal-with-first). Which offering a lead is about is set with `POST /api/leads/{id}/offering` (see [Which offering a lead is about](#which-offering-a-lead-is-about)); a call's outcome with `POST /api/leads/outcomes` and a conversion with `POST /api/leads/conversions` (see [Conversion path](#conversion-path)).

As the Desk's reply box does, `POST /api/leads/{id}/reply` with `{"decided_by": "crm", "text": "..."}` sends a person's own reply to a lead whether or not a draft is waiting (a waiting draft becomes `replied_by_owner`; `409 window_closed` after 24 hours), and `POST /api/leads/{id}/handled-outside` with `{"decided_by": "crm"}` marks it dealt with another way, sending nothing. To answer one given draft, use [the approval routes](#approvals-decide-drafts-in-your-own-system), which also check it is still waiting.

### Lead events: what happens in your system, told to Wingman

When a lead pays, cancels or reaches a step only your system sees (a ticket issued, an order shipped), tell Wingman, with the same API key:

```bash
curl -X POST https://wingman.example.com/api/leads/events \
  -H "Authorization: Bearer $WINGMAN_API_KEY" -H "Content-Type: application/json" \
  -d '{"external_lead_id": "919812345678", "external_event_id": "pay_8xQ2", "event": "payment_received",
       "occurred_at": "2026-12-21T10:00:00+05:30", "data": {"amount": 1500, "currency": "INR"}}'
```

- `external_lead_id` is the same id you use for the lead's messages; `external_event_id` is your id for the event, so a repeat answers `duplicate: true` and stores nothing new.
- `event` is `payment_received`, `cancelled`, or one of your own events listed under `events` in `path.yaml` (see [Conversion path](#conversion-path)). Anything else answers `422 unknown_event`; after you take an event out of `path.yaml` and Reload, it is refused.
- `data` is optional: a small JSON object (up to 2 KB) such as an amount or a ticket code.

A `payment_received` or `cancelled` supersedes a draft waiting for that lead, and its unanswered messages are drafted again knowing it (see [What the drafter knows about the lead](#what-the-drafter-knows-about-the-lead)); so does an outcome from `POST /api/leads/outcomes`.

The answer is `200` with `{"lead_id", "event_id", "duplicate"}`, or `404 lead_not_found` when Wingman never had a message from that lead (safe to ignore). An id already used for another lead or another event answers `409 event_id_conflict`. The event shows in the chat's info panel as "Payment received", "Ticket issued" and so on, with when it happened, and a stage that starts on it moves the lead on (see [Moving leads along the path](#moving-leads-along-the-path)).

### Insights: what Wingman notices about each lead

With each draft, Wingman reports what the lead's messages show about where they are: the signals in `signals.yaml`, or without it `interested`, `ready_to_book` (asks how to pay or wants to reserve), `objection` (`price`, `timing`, `safety` or `other`), `not_interested`, `asked_for_a_person` or `wants_a_call`, each `weak` or `clear`, with the lead's own words as the quote. A quote that isn't in the lead's messages is dropped, as a price that isn't in the knowledge fails the checks. The Desk shows the lead's latest signal of each type beside the conversation, and each new or changed signal is sent as a `lead.insight` event, so your system can act on it: for example a flow that waits for `ready_to_book` and then sends the payment link. Wingman itself takes no step on a signal.

#### Signals you define

`signals.yaml` names the signals that matter to your business, so a step in `path.yaml` can start on them: EventCo adds `asked_price`, `asked_venue` and `asked_who_comes` to the six built-in ones, ShopCo `asked_price`, `chose_product` and `ready_to_order`. Each signal has an `id` (lowercase, underscores), a `name` for the Desk, a `description` that tells the assistant what it means, and, if it is about one of a few things, its `kinds` (the built-in `objection` has `price`, `timing`, `safety` and `other`):

```yaml
- id: asked_price
  name: Asked the price
  description: asks what a ticket costs or whether there are discounts

- id: objection
  name: Objection
  description: a reason holding them back
  kinds: [price, timing, safety, other]
```

The assistant reports only the signals listed (a signal of another type is dropped) and a kind only from that signal's `kinds`. Without `signals.yaml`, Wingman looks for the six built-in signals, as before. Once the file exists, only what it lists counts, so keep the built-in ones you still want. Edit it on the Knowledge page like the other files.

#### Interest: warm, cool or cold

Each lead gets an interest level with reasons, so you can see who to talk to first. The model only notices signals, each with the lead's own words; fixed rules in `rules.yaml` decide the level, so you can read and change why. Rules are checked in order: the first that matches decides the level, and every matching rule of that level gives its reason. No rule matching: `otherwise`.

```yaml
rules:
  - level: cold
    reason: Hasn't written in two weeks
    when: {quiet_for_days: 14}

  - level: warm
    reason: Asked how to pay or to book
    when: {signals: [ready_to_book]}

  - level: warm
    reason: Clearly interested and wrote this week
    when: {signals: [interested], strength: clear, wrote_within_days: 7}

otherwise:
  level: cool
  reason: Nothing yet shows strong interest either way
```

A rule's `when` can say `signals` (any of these), `all_signals`, `without` (none of these), `strength: clear` (only what the lead said outright counts), `wrote_within_days` and `quiet_for_days`. Without `rules.yaml`, Wingman uses built-in rules over the built-in signals (the examples start from them). `wingman check` makes sure every signal a rule names is in `signals.yaml`.

Interest is worked out after each draft, again when you change the rules, and hourly, since "wrote this week" can stop being true without a new message. The Desk shows the level and its reasons; each change of level is kept with the reasons and the version of the rules that decided it, and sent as a `lead.interest_changed` event (for relay leads too). Interest only orders leads: every lead still gets a reply.

#### The lead list: whom to deal with first

The Leads page puts warm leads first, then cool (with leads not worked out yet), then cold; within each, the lead that wrote last comes first. Each row shows the level and its top reason, and the lead's offering. Filter by interest, offering and stage, as well as by status, priority, category and channel. Every lead is listed; interest only orders them.

Your own system gets the same list, in the same order, with the API key: `GET /api/leads?interest=&offering=&status=&channel=&stage=&to_call=&limit=&offset=` (`to_call=true`: only leads at a stage you do yourself). Each lead has its `status`, `stage`, `interest` (`level`, `reasons`, `rules_version`, `checked_at`, or null before it is worked out) and `offering` (`id`, `name`, `how`, `suggested`). `total` counts every match, and `next_offset` gives the next page (null on the last). An unknown offering id is refused with `422`. Interest can change while you page, so a lead can move from one page to another; the `lead.interest_changed` event tells you when it does.

One lead, as the Desk shows it: `GET /api/leads/{id}` (Wingman's lead id; or the channel's lead id with `?by=external_id`, adding `&channel=` if two channels share it). It has everything the list has, plus the offering's `history` (every link, oldest first: the owner's choice, an ad, the model's guess), the `facts` the lead has seen of its offering and those still to tell before the next stage, the latest `signals` of each type with the lead's own words, the call `outcomes`, the `conversions`, and the `pending_draft` waiting for a person. `GET /api/leads/{id}/messages?limit=&offset=` pages the conversation, newest first, with each message's delivery status and error. `POST /api/leads/{id}/offering` with `{"offering_id": "..."}` is the Desk's offering choice: it is kept in the history, wins over the ad and the model's guess, settles what the old offering had pending (a confirmation already sent counts for it), and redrafts a waiting draft for the new offering. It answers with the lead's details; an unknown offering is refused with `422`, an unknown lead with `404`.

Before a call, `GET /api/leads/{id}/brief` gives the Desk's brief as JSON: the stage, offering and interest, what the lead has been told and what is still to tell, their objections and questions in their own words, what was sent, their messages, your notes, the suggested opening line and how the last calls went. `PUT /api/leads/{id}/brief/notes` with `{"notes": "..."}` saves the notes. `POST /api/leads/{id}/brief/opening` asks Claude for the opening line now (a line already written for the conversation as it is is kept, and nothing is called); its Claude spend counts against your key.

The templates a stage proposes wait for a person: `GET /api/leads/{id}/templates/proposals` lists them, each filled in as the lead will read it, with its `values` (by key, such as `body 1`), the values still blank (`missing`) and, for a stage that asks for money, the facts the lead hasn't seen yet (`blocked_on`). `POST .../proposals/{proposal_id}/send` with `{"decided_by": "Riya", "values": {"body 1": "Asha J"}}` sends it (leave `values` out to send it as proposed), and `POST .../proposals/{proposal_id}/dismiss` with `{"decided_by": "Riya"}` dismisses it. Both work exactly as the Desk's buttons: two sends at once send once, a blank value is refused with `422`, a payment link may be sent before its facts are seen (only automatic sending waits), a failed send keeps the proposal waiting with the error (`502`, `send_failed` or `send_unclear`), one already decided answers `409 already_decided`, and each send counts towards the stage's readiness for automatic sending.

To check signals against the real model (costs a few cents; needs Claude credentials):

```bash
uv run python scripts/eval_signals.py
```

And how drafts use the lead's status (a lead who just paid asks for the ticket, one who says they paid with no payment after an hour, one whose call went unanswered):

```bash
uv run python scripts/eval_status.py
```

### Knowledge

Read and change the knowledge files with the same checks as the dashboard's editor, list and restore versions, reload after editing on disk, and fetch the template list from Meta: see [Your own business](#your-own-business). Send your offerings whenever they change with `PUT /api/offerings`, so nothing has to be set in Wingman for them: see [Offerings from your own system](#offerings-from-your-own-system).

### Setup

Start a setup run, review its proposal item by item, and draft, check and submit missing templates: see [Setup agent](#setup-agent-a-proposed-path-from-your-templates).

### Settings

Each category's and stage's mode with its readiness, the drafting model and effort, the reply wait, WhatsApp's connection (`POST /api/settings/whatsapp/check` asks Meta about the number, sending nothing) and the history of changes: see [Sending the path's templates](#sending-the-paths-templates).

### Metrics

The Overview's numbers and conversions, and the outgoing events still waiting or dead, with a retry: see [Conversions](#conversions) and [Events](#events-what-happens-in-wingman-posted-to-your-system).

### Events: what happens in Wingman, posted to your system

Once your system sets an events address and secret with [`PUT /api/integration`](#your-system-where-replies-and-events-go) (or `EVENTS_URL` and `EVENTS_SECRET` are set in `.env`: both, or neither; the secret at least 32 characters), Wingman posts each of these as it happens, whatever channel the lead is on:

| Event | When | `data` |
|---|---|---|
| `lead.created` | A lead Wingman hadn't seen before | empty |
| `message.received` | A lead's message is stored | `message` |
| `message.sent` | A reply is stored: sent by Wingman (`sender` `assistant`), the owner (`owner`) or reported by your system (`api`) | `message`, with `draft_id` |
| `message.status_changed` | A reply's delivery status moves forward | `message`, `status`, `error_code`, `error`, `at` |
| `draft.needs_approval` | A draft waits for a person | `draft`: `reply`, `categories`, `needs_human`, `reason`, `check_failures` |
| `draft.decided` | A draft leaves the waiting list | `draft`: `status` (`sent`, `sent_edited`, `auto_sent`, `replied_by_owner`, `handled_outside`, `superseded`, `expired`), `final_text`, `decided_by` (`desk`, `auto`, the name given through the approval API, or null when an event closed it) |
| `lead.stage_changed` | The lead entered a stage of `path.yaml` | `stage`: `id`, `reason`, `entered_at`; `previous`: `id` (null for its first stage) |
| `lead.outcome_recorded` | How a step you do yourself (a call) went, recorded on the Desk or with `POST /api/leads/outcomes` | `outcome`: `outcome` (`converted`, `maybe`, `not_interested`, `no_answer`), `reason`, `stage` (the lead's stage then), `source` (`desk` or `api`), `external_id`, `recorded_at` |
| `lead.converted` | The lead converted: the confirmation template was sent, or it was marked converted | `conversion`: `offering_id`, `how` (`sent`, `reported`, `desk` or `api`), `message_id`, `converted_at` |
| `lead.interest_changed` | How interested the lead looks changes (warm, cool, cold) | `interest`: `level`, `reasons`, `rules_version`, `at`; `previous`: `level`, `reasons` (null the first time) |
| `lead.insight` | Wingman notices something new about the lead, or a signal changes strength | `signal`: `type`, `strength` (`weak`, `clear`), `kind`, `objection` (the kind of an objection, kept for older systems), `quote` (the lead's own words), `message_id`; `previous` |
| `knowledge.changed` | A new version of the knowledge went live: an editor or API save, a Reload, a restore, files changed while Wingman was down, new offerings at `offerings_url`, offerings your system sent (`PUT /api/offerings`) or forgot (`DELETE`), or a sync from the knowledge repo. `lead` is null | `version` (the knowledge version id drafts record), `files` (the files that changed; empty when only the offerings did), `how` (`save`, `reload`, `restore`, `start`, `refresh`, `sync`, `sent`) |
| `knowledge.synced` | With `KNOWLEDGE_REPO` set, the knowledge was synced from a new commit on the repo's base branch (sent after `knowledge.changed` when files changed). `lead` is null | `commit` (the commit now live), `version` |
| `knowledge.draft_changed` | With `KNOWLEDGE_REPO` set, the knowledge draft changed: an edit or restore was saved into it, a new live commit rebased it or put it in conflict, or it was discarded. `lead` is null | `files` (the files the draft changes), `version` (null when it doesn't pass or was discarded), `checks` (`passed`, `failed`), `state` (`open`, `conflict`, `discarded`) |
| `knowledge.published` | A pull request Wingman opened on the knowledge repo was merged and its knowledge is live. Sent once per pull request. `lead` is null | `pr` (its number), `url`, `kind`, `commit` (the merge commit), `version` |
| `settings.changed` | A mode, the drafting choice or the reply wait changed, on the Settings page or through `/api/settings`, or a [workspace's own settings](#configuration) did. `lead` is null | `setting` (`category_mode`, `stage_mode`, `drafting`, `reply_wait`, `workspace`), `target`, `before`, `after` (for `workspace`, only the settings that changed, a secret as a hint), `by` (the key's name, or `dashboard`), `forced` |
| `setup.proposal_ready` | A setup run finished (from the Setup page or `POST /api/setup/runs`). `lead` is null | `run_id`, `proposal_id` (null when it failed before proposing), `error`, `cost_usd` |
| `template.status_changed` | Meta reviewed a submitted template draft, or changed its category; an approved one is in templates.yaml by then. `lead` is null | `draft_id`, `name`, `language`, `meta_id`, `status`, `reason`, `category`, `recategorised` |
| `workspace.budget_reached` | The workspace has spent its [monthly cap](#claude-keys-and-caps) on the host's Claude key. Sent once a month. `lead` is null | `month` (`YYYY-MM`), `cap_usd`, `spent_usd` |

Each is one JSON POST:

```json
{
  "id": "6f1c0b9e-...",
  "type": "message.received",
  "created_at": "2026-12-21T10:00:00+00:00",
  "lead": {"id": 7, "channel": "relay", "external_id": "lead-42", "display_name": "Asha", "source": null},
  "data": {"message": {"id": 31, "external_id": "msg-9", "direction": "in", "sender": "lead", "text": "Is Saturday free?", "...": "..."}}
}
```

with the headers `X-Wingman-Event`, `X-Wingman-Event-Id`, `X-Wingman-Timestamp` and `X-Wingman-Signature-256`, signed exactly like replies to the relay (check it the same way, with `EVENTS_SECRET`). Answer 2xx to accept. Anything else, or no answer, is tried again after 1, 5 and 15 minutes, then hourly; after 24 hours the event is marked dead and listed on the Settings page. To check from your side, `GET /api/events?status=dead` (or `pending`; `limit`, and `cursor` from `next_cursor`) lists them with their attempts and the last error (a status code or an error type), and `POST /api/events/{id}/retry` sends a dead one again, with a fresh 24 hours: it goes before the lead's later waiting events, so those still arrive after it (events of the lead already delivered while it was dead stay delivered). A lead's events arrive in order: a later one waits until the earlier one is delivered. An event can arrive twice (for example when your answer was lost), so de-duplicate on `id`. Each workspace's events go to its own address only: a workspace that has none writes no `knowledge.*` or `settings.changed` event, and nobody else hears of its changes. A suspended workspace's wait until it is resumed. The event is written in the same transaction as the change, so a change that was rolled back sends nothing. The OpenAPI document at `/api/openapi.json` lists the events under `webhooks`.

## Hosting Wingman for several businesses

One Wingman can serve many businesses. Each is a **workspace**, with its own leads, knowledge, WhatsApp number, relay, events and API keys, and never sees another's. You, the host, run the server, hold the dashboard's password and the admin key, and make the workspaces; each business works from its own system, over the API, with a key that opens only its workspace. This section is the steps in order; [Workspaces and the admin API](#workspaces-and-the-admin-api) has the details. Your own business, if you have one here, stays the `default` workspace, set in `.env` as before.

**1. Prepare the server, once.** Run it at a public HTTPS address, set these in `.env` and restart:

```
PUBLIC_BASE_URL=https://wingman.example.com   # the webhook URLs you hand out start with it
WINGMAN_ADMIN_KEY=...      # openssl rand -hex 32: your key to the admin API
WINGMAN_SECRETS_KEY=...    # openssl rand -base64 32: encrypts the businesses' tokens and secrets
ANTHROPIC_API_KEY=...      # your Claude key, for businesses without one of their own
```

Keep a copy of `WINGMAN_SECRETS_KEY` apart from the database: without it the stored secrets are lost and Wingman won't start. Give nobody the admin key: it opens every workspace's administration.

**2. Make a workspace.** On the dashboard, **Settings → Workspaces**; or with the admin API (or `wingman workspaces create`):

```bash
curl -X POST https://wingman.example.com/api/admin/workspaces \
  -H "Authorization: Bearer $WINGMAN_ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"slug": "acme-events", "name": "Acme Events", "settings": {"host_key_monthly_cap_usd": 20}}'
```

The slug can't be changed later. The answer has the workspace's first API key (`key.secret`, shown only this once) and its `whatsapp_webhook_url`.

**3. Give the business** three things:

- Wingman's address, `https://wingman.example.com`;
- its API key, by a safe way: it is a password to all its leads. Its developers start at [Use Wingman from your own system](#use-wingman-from-your-own-system);
- its webhook URL, `https://wingman.example.com/webhooks/whatsapp/<token>`, if Wingman is to answer on the business's own WhatsApp number. A business whose own system receives and sends its messages doesn't need it.

**4. Get back from the business** what its workspace needs. Only the knowledge is always needed:

| What | How it gets into Wingman |
|---|---|
| **Its knowledge:** the files in [Your own business](#your-own-business), in a GitHub repo | Store `knowledge_repo` and `knowledge_github_token` (a token for that repo alone), and `knowledge_branch` and `knowledge_path` if they aren't `master` and `knowledge`. For merges to go live in seconds, also a `knowledge_webhook_secret`, which the business puts in [the repo's webhook](#knowledge-in-a-github-repo) |
| **or the files themselves**, with no repo | Put them in its folder on the server (below) |
| **Relay and events:** the URLs its system receives replies and events at, with a secret of at least 32 characters for each | Its system sets them itself with its key, [`PUT /api/integration`](#your-system-where-replies-and-events-go), and you do nothing. If it can't, store `relay_send_url` and `relay_secret`, `events_url` and `events_secret` |
| **Offerings**, if its system keeps them | Its system sends them with its key, [`PUT /api/offerings`](#offerings-from-your-own-system) |
| **WhatsApp**, to answer on its own number: steps 1 to 4 of [Connect WhatsApp](#connect-whatsapp), done in its own Meta account | Store `whatsapp_access_token`, `whatsapp_phone_number_id`, `whatsapp_app_secret` and `whatsapp_verify_token` (any long random value), and `whatsapp_business_account_id` for its templates. **Then** the business does step 6, with its own webhook URL and that verify token: the URL answers `404` until the four are stored |
| **Claude:** a key of its own, or yours | Its own: store `anthropic_api_key`; it pays Anthropic itself. Yours: store nothing, and set `host_key_monthly_cap_usd`, the most it may spend on your key in a month (without one there is no limit). See [Claude keys and caps](#claude-keys-and-caps) |
| **Alerts:** an [ntfy](https://ntfy.sh) topic of its own | Store `ntfy_topic`. Without one, its alerts come to yours (with `NTFY_URL` and `NTFY_TOPIC` set), with its name in the title |

Store settings on the workspace's page of the dashboard, or with the admin API. They apply without a restart; with secrets in a file, they stay out of your shell's history:

```bash
# acme.json: {"settings": {"knowledge_repo": "acme/wingman-knowledge", "knowledge_github_token": "..."}}
curl -X PUT https://wingman.example.com/api/admin/workspaces/acme-events/settings \
  -H "Authorization: Bearer $WINGMAN_ADMIN_KEY" -H "Content-Type: application/json" -d @acme.json
```

Without a repo, the files go in `<KNOWLEDGE_ROOT>/<slug>`: `./knowledge/workspaces/acme-events`, or with Docker, inside the app's volume:

```bash
docker compose exec app mkdir -p /data/knowledge/acme-events
tar -C ./acme-events -cf - . | docker compose exec -T app tar -xf - -C /data/knowledge/acme-events
```

**5. Check that it works**, with the business's key:

```bash
curl -X POST https://wingman.example.com/api/knowledge/reload -H "Authorization: Bearer $ACME_KEY"
curl https://wingman.example.com/api/settings -H "Authorization: Bearer $ACME_KEY"
curl https://wingman.example.com/api/integration -H "Authorization: Bearer $ACME_KEY"
```

The first loads the knowledge, or answers `409 knowledge_not_ready` or `422 invalid_knowledge` with each problem to fix. The second says whether WhatsApp is connected and whose Claude key is used, the third where replies and events go. Then have a test lead write, through the business's system ([Messages](#messages)) or to its number: about half a minute later `GET /api/drafts` has a draft, and `POST /api/drafts/{id}/send` sends it through the business's relay or number. The same lead is on your dashboard once you switch to the workspace.

**6. From then on:**

- **Bill:** `GET /api/admin/usage?month=2026-12` says what each business spent on your Claude key and on its own. At its cap a business gets a `workspace.budget_reached` event, and its drafts wait for a person until next month or a higher cap.
- **Replace a key:** make another (`POST /api/admin/workspaces/acme-events/keys` with `{"name": "operator 2"}`), give it to the business, then revoke the old one.
- **Pause a business:** suspend it. Its key is refused and its background work stops; its data is kept, and resuming goes on where it stopped. WhatsApp messages that arrive meanwhile are not kept.
- **Back up** the database, the knowledge folders (`KNOWLEDGE_ROOT`) of businesses without a repo, and `WINGMAN_SECRETS_KEY`.

## Configuration

Settings come from `.env` (or the environment). [`.env.example`](.env.example) lists them with comments.

They are of two kinds. **The host's settings** are for the whole Wingman process and are only ever read from `.env`:

| Setting | Default | What it does |
|---|---|---|
| `DASHBOARD_PASSWORD` | *required* | Password for the dashboard. |
| `SESSION_SECRET` | *required* | Signs the login cookie. Any long random string. |
| `DATABASE_URL` | `sqlite:///./data/wingman.db` | SQLite or Postgres (`postgresql+psycopg://...`). `docker compose` sets its own Postgres address. |
| `NTFY_URL` | | An [ntfy](https://ntfy.sh) server (`https://ntfy.sh`, or your own) for push notifications; also needs a topic (`NTFY_TOPIC`, below). |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Where the dashboard is reachable; used in notification links. |
| `WINGMAN_API_KEY` | | An API key for your own system (at least 32 characters), kept as the key "from .env". Prefer keys made on the Settings page; see [Use Wingman from your own system](#use-wingman-from-your-own-system). |
| `WINGMAN_ADMIN_KEY` | | The host's key to the [admin API](#workspaces-and-the-admin-api) (at least 32 characters, and not the same as `WINGMAN_API_KEY`). Unset, there is no admin API. |
| `EVENTS_INTERVAL_SECONDS` | `5.0` | Seconds between passes that post waiting events. |
| `SIMULATOR_ENABLED` | `true` | Turns the built-in lead simulator on or off. |
| `WORKER_INTERVAL_SECONDS` | `2.0` | Seconds between background passes that draft replies to leads who have finished typing, in every active [workspace](#workspaces-and-the-admin-api). |
| `OFFERINGS_REFRESH_SECONDS` | `300` | How often offerings from `offerings_url` are fetched again. |
| `KNOWLEDGE_SYNC_SECONDS` | `300` | How often the base branch is checked for a new commit. |
| `WINGMAN_SECRETS_KEY` | | Encrypts the secrets workspaces store in the database: `openssl rand -base64 32`. Needed once one is stored (below). |
| `WHATSAPP_GRAPH_VERSION` | `v23.0` | Graph API version for every call. |
| `OFFERINGS_SAVED_COPY` | `./data/offerings.json` (`/data/offerings.json` in Docker) | Where the last accepted offerings are kept, for a start while the API is down. Another workspace's are beside it, as `offerings.<slug>.json`. |
| `KNOWLEDGE_ROOT` | `./knowledge/workspaces` (`/data/knowledge` in Docker) | Holds the knowledge folder of each workspace but the default, named after its slug; see [Workspaces](#workspaces-and-the-admin-api). |

**A workspace's settings** belong to one business. Those in `.env` are the default workspace's (the only one a new or upgraded Wingman has):

| Setting | Default | What it does |
|---|---|---|
| `ANTHROPIC_API_KEY` | | Claude API key. Not needed with `DRAFTER=fake`. The one in `.env` is the host's, used for every workspace that stores none of its own; see [Claude keys and caps](#claude-keys-and-caps). |
| `HOST_KEY_MONTHLY_CAP_USD` | | The most the workspace may spend on the host's Claude key in a calendar month (UTC), in US dollars at list price. Blank: no cap. Doesn't apply to a key of its own. |
| `KNOWLEDGE_DIR` | `./examples/eventco` | The default workspace's knowledge folder. `docker compose` mounts it into the app, writable, so the dashboard can save edits. |
| `WINGMAN_MODEL` | cheapest: `claude-haiku-5-5` | Starting Claude model for drafts: `claude-haiku-5-5`, `claude-sonnet-5-5` or `claude-opus-5-5`. A model chosen on the Settings page is stored in the database and takes over. |
| `WINGMAN_EFFORT` | `medium` | Starting effort: `low`, `medium` or `high`. Also changeable on the Settings page. |
| `DRAFTER` | `claude` | `claude`, or `fake` to run without an API key. |
| `NTFY_TOPIC` | | The topic a push notification goes to when a draft needs you. The one in `.env` also gets the alerts of other workspaces that have none, with the workspace's name in the title. Anyone who knows it can read them, so it is kept as a secret. |
| `RELAY_SEND_URL`, `RELAY_SECRET` | | Where replies to leads your own system passed in are handed for delivery, and the secret (at least 32 characters) that signs each one. Both, or neither. Only if no system sets them over the API: values set with `PUT /api/integration` win over these. |
| `EVENTS_URL`, `EVENTS_SECRET` | | Where events (messages, drafts, stages, outcomes, conversions, interest and insights; see [Events](#events-what-happens-in-wingman-posted-to-your-system)) are posted for your own system, and the secret (at least 32 characters) that signs each one. Both, or neither. Only if no system sets them over the API: values set with `PUT /api/integration` win over these. |
| `AUTO_READY_MIN_DECIDED` | `20` | A category is offered for automatic sending once you have decided at least this many of its drafts... |
| `AUTO_READY_MIN_UNEDITED_RATE` | `0.9` | ...and sent at least this share of them unedited. |
| `OFFERINGS_API_TOKEN` | | Sent as a bearer token when `settings.yaml` sets `offerings_url`. Only if no system sends the offerings over the API (`PUT /api/offerings`). |
| `KNOWLEDGE_REPO` | | A GitHub repo (`owner/name`) the knowledge follows; see [Knowledge in a GitHub repo](#knowledge-in-a-github-repo). Unset: the folder is the knowledge. |
| `KNOWLEDGE_BRANCH` | `master` | The repo's base branch: what is live. |
| `KNOWLEDGE_PATH` | `knowledge` | The folder in the repo that holds the knowledge files (empty for the repo's root). |
| `KNOWLEDGE_GITHUB_TOKEN` | | A fine-grained GitHub token for that one repo (Contents: Read and write; Pull requests: Read and write), required with `KNOWLEDGE_REPO`. Never shown or logged. |
| `KNOWLEDGE_DRAFT_BRANCH` | `wingman/draft` | The branch the editor's and API's changes are committed to until published. Must differ from `KNOWLEDGE_BRANCH`. |
| `KNOWLEDGE_COMMIT_NAME` | `Wingman` | The author name of Wingman's draft commits. |
| `KNOWLEDGE_COMMIT_EMAIL` | `wingman@users.noreply.github.com` | The author email of Wingman's draft commits. |
| `KNOWLEDGE_PR_LABELS` | | Labels for the pull requests Wingman opens on the knowledge repo, comma-separated. |
| `KNOWLEDGE_WEBHOOK_SECRET` | | The secret (at least 32 characters) of the repo's GitHub webhook, so a push to the base branch syncs at once. The webhook URL is `PUBLIC_BASE_URL` + `/webhooks/github`. |
| `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` | | Connect a number through Meta's WhatsApp Cloud API: all four, or none for the simulator only. Meta's webhook URL is `PUBLIC_BASE_URL` + `/webhooks/whatsapp`; [another workspace's](#workspaces-and-the-admin-api) has a token after it. |
| `WHATSAPP_BUSINESS_ACCOUNT_ID` | | The WhatsApp Business Account that holds the number and its templates. With `WHATSAPP_ACCESS_TOKEN` alone (no number connected), it lets Wingman read your templates. |

A workspace's settings can also be stored in the database, one set per workspace, through the [admin API](#workspaces-and-the-admin-api). For the default workspace a stored value wins over `.env`, and `.env` applies wherever nothing is stored, so an existing deployment changes nothing. Any other workspace has only what is stored for it: it never gets a value, a token or a folder from `.env` (without a Claude key of its own, its calls are made on the host's, but it is never shown it). They are checked by the same rules as `.env` (both or neither for the relay and the events, secrets of at least 32 characters) as a whole, and a change that doesn't pass writes nothing. Each change is kept in the settings history and sent as `settings.changed`. It applies without a restart. If the default workspace's new knowledge settings lead to knowledge that doesn't load or pass its checks, the version that was live stays and the log says why.

Stored secrets (tokens, secrets, the Claude key and the ntfy topic) are encrypted with `WINGMAN_SECRETS_KEY` and never shown again, only a hint such as their last four characters. Without the key none can be stored, and once one is, Wingman refuses to start without the key it was stored with. Keep a copy of it apart from the database: a lost key can't be recovered, and changing it isn't supported yet (the secrets would have to be set again). `wingman check` without `--workspace`, and `wingman templates refresh` with a folder argument (or without `DASHBOARD_PASSWORD` and `SESSION_SECRET` set), read only `.env`.

## How it works

1. A lead writes on WhatsApp (or through the simulator). Wingman waits until they stop typing, then drafts one reply to everything they said.
2. Claude writes the draft from the knowledge folder, labels the question's categories and cites each entry it used.
3. Checks run before you see it. Every price, date and link in the draft must match the entry it cites. A draft that fails a check, or touches a sensitive category, is marked as needing a person, with the reason.
4. You decide in the dashboard. Each category starts in approval mode. Once you have sent enough of its drafts unedited, the Settings page offers to send that category's replies automatically. You can switch it back at any time.

The design is in [docs/superpowers/specs](docs/superpowers/specs/2026-12-16-wingman-design.md), the phase 1 plan in [docs/superpowers/plans](docs/superpowers/plans/2026-12-16-wingman-phase-1-core.md), and every decision made while building it in [docs/decisions.jsonl](docs/decisions.jsonl).

## Coming next

1. ~~**Core with the simulator.**~~ Done.
2. ~~**WhatsApp Cloud API and your own systems:** receiving, sending and delivery status; an API to pass messages in, events posted to your system, and approvals from it.~~ Done (see [Use Wingman from your own system](#use-wingman-from-your-own-system)).
3. ~~**Setup agent:** reading your WhatsApp templates, proposing your conversion path, reviewing and applying it on the Setup page, drafting the templates you are missing and submitting them to WhatsApp.~~ Done (see [Setup agent](#setup-agent-a-proposed-path-from-your-templates)).
4. ~~**Conversion path:** interest levels, moving leads along the path, facts every lead must see, a call list and briefs for hand-offs, sending the path's templates, and conversion tracking.~~ Done (see [Conversion path](#conversion-path) and [Insights](#insights-what-wingman-notices-about-each-lead)).
5. ~~**APIs for outside systems:** everything the dashboard does, through the API (one lead's details and its offering, call briefs, template proposals, knowledge, the setup agent and template drafts, settings and numbers), with an API key per system and a record of each key's calls and Claude spend.~~ Done (see [Use Wingman from your own system](#use-wingman-from-your-own-system)).
6. ~~**Knowledge in a GitHub repo:** the knowledge folder follows a repo's base branch; a dashboard edit is a draft you can try against a lead, **Publish** opens a pull request, and a merge goes live. Wingman's own changes (templates refresh, the setup agent) open pull requests of their own.~~ Done (see [Knowledge in a GitHub repo](#knowledge-in-a-github-repo)).
7. **Evals, metrics and learning** from what converted.
8. ~~**Workspaces:** one Wingman for many businesses, each with its own leads, knowledge, WhatsApp number, relay and events, and API keys, created through a host admin API or the dashboard; each uses its own Claude key or the host's, with a monthly cap.~~ Done (see [Hosting Wingman for several businesses](#hosting-wingman-for-several-businesses)).
9. **MCP server**, so you can ask Claude "who's warm today?", built on the same API.

Wingman uses the official WhatsApp Cloud API. It is not affiliated with or endorsed by WhatsApp or Meta.

## License

[MIT](LICENSE)
