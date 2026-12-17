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

To try one, point `KNOWLEDGE_DIR` at it in `.env`, e.g. `KNOWLEDGE_DIR=./examples/eventco`.
