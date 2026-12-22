# Setup page mockups (BW-68)

Three directions for the dashboard's Setup page, where the owner runs the setup agent (BW-67) and approves or
rejects what it proposes. Open `index.html` in a browser and use the bar at the top to switch the direction, the
screen (review, a change refused, running, out of date), phone or laptop width, and light or dark.

| Direction | In one line |
|---|---|
| **A: Cards** | One card per change with its reason and what changes; Approve or Reject on each saves it at once; Approve all pinned below. |
| **B: Before → after** | Changes grouped by file and shown as "not set → Welcome"; tick the ones you want and save them together as one version. |
| **C: One at a time** | A review queue: one change fills the screen with its diff and big Approve / Reject buttons; the queue sits on the left on a laptop. |

All three use one change per template (its purpose and sources) and one for the whole conversion path, the app's
own colours and Manrope, and EventCo's first proposal. The page is static: nothing in it talks to a server.

**Picked: A, Cards** (decision 87). Built in BW-68 as the dashboard's Setup page.
