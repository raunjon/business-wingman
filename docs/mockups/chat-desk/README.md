# Chat-style Desk mockups (BW-48)

Three directions for making the Desk work like a messaging app (epic BW-47). **The owner picked C: Checked facts** (decision 59 in `docs/decisions.jsonl`); A and B stay here for reference. Open `index.html` in a browser and use
the bar at the top to switch the direction, the screen, phone or laptop width, and light or dark. The notes beside
each direction cover how it handles a long draft and a long chat, and what's good and risky about it.

| Direction | In one line |
|---|---|
| **A: Thread** | Wingman's draft is a dashed "suggested" bubble on our side of the chat; the composer below is always the owner's own. |
| **B: Draft in the box** | The composer opens holding the draft, as today, with its check result and sources in the box. |
| **C: Checked facts** | The draft hangs under the question it answers, and every price, date, place and link in it is marked green (matches the knowledge) or red (doesn't). |

All three use the app's own colours and Manrope from `src/wingman_leads/web/static`, and EventCo data from
`examples/eventco`, with "now" set to Thu 17 Dec 2026 so the Saturday Mixer is still ahead.

The page is static: nothing in it talks to a server, and none of it is used by the app.

## Screens

`screens/` holds three screens per direction: a passing suggestion on a phone (light), a failing one on a phone
(dark), and the chat list on a laptop (light).

| | Phone, checks pass | Phone, checks fail (dark) | Laptop |
|---|---|---|---|
| A | ![](screens/A-pass-phone-light.png) | ![](screens/A-fail-phone-dark.png) | ![](screens/A-list-laptop-light.png) |
| B | ![](screens/B-pass-phone-light.png) | ![](screens/B-fail-phone-dark.png) | ![](screens/B-list-laptop-light.png) |
| C | ![](screens/C-pass-phone-light.png) | ![](screens/C-fail-phone-dark.png) | ![](screens/C-list-laptop-light.png) |

To capture any other screen, add `&only=1` to the page's address (it hides the controls), for example
`index.html#dir=C&screen=info&device=laptop&theme=dark&only=1`, and take a screenshot at 470 × 904 (phone) or
1336 × 856 (laptop).
