# Dashboard UI pass: composer — design

*Short design (small change). Status: awaiting owner approval. Date: 2026-12-19.*

## Intent and why

The owner found the dashboard confusing. The lead page offers four ways to answer (Send,
Edit → Send edited reply, Reply myself, Handled outside), the queue shows every reason in alarming
red, and there is no navigation back to the queue. Phase 2 puts Wingman on a real WhatsApp number
and adds sending messages and templates by hand, so the page the owner uses every day must be
clear first, and phase 2 should build on it.

## Goals

- One obvious way to answer a lead: a WhatsApp-style **composer** pre-filled with the draft.
- Navigation that always shows how to get back to the queue and how much is waiting.
- Warnings sorted by severity: red only for things that could make the draft wrong.
- The queue card says plainly which text is the suggested reply.

## Non-goals

- The full dashboard redesign (inbox / split view, conversations list, lead list): after phase 4.
- Reorganising Settings or restyling Knowledge and the Simulator beyond the shared nav.
- Template sending (phase 2 adds it to this composer).

## Anti-goals

- Pressing Send with an empty or cleared box sends the original draft. (Today `approve` falls
  back to the draft when `final_text` is blank; the composer must refuse instead.)
- The unedited-send stats change meaning: a draft sent unchanged must still count as `sent`.
- Anything needs JavaScript to work: forms still work without htmx.

## Approaches (owner picked A)

- **A. Composer (picked).** Draft pre-filled in an editable box at the foot of the chat; one Send.
  Merges Send, Edit, Send edited reply and Reply myself. Phase 2's manual send lands here.
- **B. Same four actions, reordered.** Draft card first with a big Send, others as secondary
  buttons. Less change, but keeps the four-way choice that confuses.

## Design

**Navigation** (`base.html`): links Queue (with waiting count, e.g. "Queue 2"), Knowledge,
Settings, Simulator (when enabled). Current page marked. Log out moves to the Settings page. On a
phone the links sit in a fixed bottom bar; on wider screens in the top bar. The count comes from
a small context helper so every page has it.

**Lead page** (`lead.html`), top to bottom:
1. Name, "waiting N min", category tags.
2. Conversation bubbles (lead left, Wingman/you right), as now.
3. Notes about the draft, by severity:
   - *Red* (`alert`): failed fact checks, drafter error.
   - *Neutral* (`note`): needs-a-person reason (sensitive category, photo, etc.).
   - Muted line: "Based on: …" and "Written by …".
4. **Composer**: a textarea labelled "Reply to {name}", pre-filled with the draft reply (empty
   when there is no draft text), and one **Send** button.
   - With a pending draft, it posts `final_text` to `/drafts/{id}/send`. Unchanged → `sent`;
     changed → `sent_edited` (existing `approve` logic).
   - Without a draft, it posts `text` to `/leads/{id}/reply` (existing `reply_myself`).
   - An empty or whitespace-only box is refused with the existing "empty" error, on both routes.
5. A small quiet link-button **Handled outside the chat**.

When the 24-hour window has closed, the composer is replaced by the existing notice; Handled
outside stays.

**Queue** (`queue.html`, `_draft.html`): each card shows name, waiting time and tags, the notes
with the same severity split, then "Suggested reply" above the draft text (or "No suggested
reply: write one yourself" when there is none). "Knowledge version" moves off the queue (it
is on Settings already).

**Styles** (`app.css`): new `.note` (neutral) and `.alert` (red) styles, composer and bottom-bar
styles; existing tokens and light/dark themes kept.

## Builder's calls

- A send from the composer where the owner rewrote the whole draft counts as `sent_edited`, not
  `replied_by_owner`: the route can't tell a heavy edit from a rewrite, and both mean "draft not
  good enough as is".
- The `/drafts/{id}/send` route refuses blank `final_text` itself (before calling `approve`), so
  `approve`'s fallback for API callers is unchanged. A POST with no `final_text` at all still
  sends the draft as is, keeping the route usable by tests and future API callers.
- Tests in `tests/web/test_dashboard.py` that look for "Edit" / "Reply myself" are updated to the
  composer; new tests cover the blank-box refusal and the nav count.
- README screenshots in `docs/images` are retaken.
