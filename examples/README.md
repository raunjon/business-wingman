# Example knowledge folders

Two fictional businesses showing what a business fills in to run Wingman. Every name, place, price and link here is made up; links use `example.com`.

- `eventco/`: hosted singles evenings in Mumbai. Leads are sold on a phone call with a team member.
- `shopco/`: a home bakery in Pune. Customers order and pay right in the chat.

Each folder has the same six files:

| File | What goes in it |
|---|---|
| `settings.yaml` | name, time zone, currency and how it is written, the assistant's opening disclosure |
| `business.md` | who you are, who your customers are, how you sell, tone of voice, what you never say |
| `offerings.yaml` | what you sell: name, status (`current`, `upcoming` or `past`), date and place if any, price, payment link |
| `faqs.yaml` | common questions and their answers |
| `policies.md` | refunds, age limits, house rules |
| `categories.yaml` | the kinds of questions you get; `sensitive: true` ones always go to a person |

In the Markdown files each `## ` heading starts a section the assistant can cite.

Instead of `offerings.yaml`, a business can serve its offerings from its own system as JSON by setting `offerings_url` in `settings.yaml`. [`api/eventco-offerings.json`](api/eventco-offerings.json) is what eventco's endpoint would return: the same offerings, as a JSON list with the same fields. To try it locally, delete `offerings.yaml` from a copy of `eventco`, serve that file (for example `python -m http.server 8080` in `examples/api`) and set `offerings_url: http://localhost:8080/eventco-offerings.json`.

To try one, point `KNOWLEDGE_DIR` at it in `.env`, e.g. `KNOWLEDGE_DIR=./examples/eventco`.
