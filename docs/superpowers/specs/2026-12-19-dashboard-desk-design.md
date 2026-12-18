# Dashboard Desk redesign — design

*Short design. Ticket BW-27. Status: approved by the owner in conversation (direction "Desk" picked from three
mockups; server-rendered + hx-boost; on top of PR #30). Date: 2026-12-19.*

## Intent and why

PR #30 fixed how the dashboard works (one reply box, notes by severity, nav with a count) but kept the old look,
and the owner saw no difference. They want a dashboard that looks and feels like a work inbox they'd use every day
once phase 2 puts Wingman on a real number.

## Goals

- Laptop: the waiting list, the conversation with the reply box, and **What Wingman used** side by side, so the
  owner can check price, date and venue before sending without leaving the page.
- Phone: list → chat, with a one-line "Based on …" summary above the reply box.
- A distinct look: cool light canvas, white panels, indigo for actions, marigold for waiting time; dark mode kept.
- Keep every PR #30 behaviour (blank refusal, unchanged = `sent`, CRLF, superseded keeps the owner's text).

## Non-goals

- "All chats" (past conversations): phase 2. Keyboard shortcuts. New layouts for Settings, Knowledge, Simulator
  (they only take the new colours and type).

## Anti-goals

- Moving between leads reloads and loses scroll or typed text. Forms that send never go through htmx swaps (a 409
  re-render must show).
- The facts panel shows something the draft didn't cite, or hides a failed check.

## Approaches (owner picked the first)

- **Server-rendered pages + `hx-boost` on links (picked):** every page renders the list; `/` opens the oldest lead.
  Same stack, one template path.
- **htmx swaps only the chat pane:** smoother, two template paths to keep in sync.

## Design

**One template, `desk.html`**, rendered by `/` and `/leads/{id}`:

```
laptop ≥ 1100px:  [ list 300px ][ conversation + reply box ][ What Wingman used 260px ]
tablet 760–1100:  [ list 280px ][ conversation + reply box, facts summary line above it ]
phone  < 760:     "/" → list only;  "/leads/{id}" → conversation only, back link to the list
```

- The page carries `class="desk mode-list"` on `/` and `mode-lead` on `/leads/{id}`; CSS decides what a phone
  shows. `/` selects the oldest waiting lead, so a laptop opens straight into it; with nothing waiting the list says
  "Nothing waiting. New messages land here." and links to the simulator when it is on.
- **List item** (`_desk_list.html`): name, the lead's latest message (first line, "Photo, voice note or file" for
  non-text), "N min" and a marigold bar whose width grows to full at 60 minutes. Selected item has an indigo edge.
  Links carry `hx-boost`.
- **Conversation:** header with name and category pills; bubbles (lead left, Wingman/you right); notes (routing
  reasons) as a marigold "Needs you: …" line; the reply box from PR #30 (label "Wingman's draft, edit freely", or
  "No draft. Write your reply." when empty), Send, "Handled outside the chat".
- **What Wingman used** (`_facts.html`): one card per citation. Offering: name, date (`Sat 19 Dec, 7 PM`), place,
  price with the currency symbol. FAQ: the question. Section: its title. Unknown id: "… (not in the knowledge
  files)". Under the cards: "✓ Checks passed" when the draft has text and no alerts, else each alert in red.
  "Written by …" in muted text at the bottom.
- **Tokens:** see `app.css` `:root` (light) and the dark block. Font stack `Manrope, ui-sans-serif, system-ui`;
  Manrope itself is self-hosted only if the owner approves downloading the font files.
- Nav (top bar on wide screens, bottom bar on phones) renames Queue to **Waiting**.

## Builder's calls

- The queue tests that looked for "Suggested reply" move to the composer label; the old queue card template
  (`_draft.html`) is removed.
- Bar scale (full at 60 min) and breakpoints (760 / 1100) are mine.
