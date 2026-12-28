"""The instructions Claude follows when drafting a reply.

The system prompt is built only from the knowledge files, so it is byte-identical for every
lead while the knowledge version stays the same, and can be cached. Everything that changes
per request (the time, the offering, the lead's status, the conversation) goes in the user
turn.

Change ``PROMPT_VERSION`` whenever the wording or layout below changes: it is stored on every
draft, so results can be compared between prompt versions.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from wingman_leads.assistant.schema import HistoryItem, LeadStatus
from wingman_leads.knowledge.models import Knowledge, Offering, SignalDef

PROMPT_VERSION = "draft-v7"


def build_system_prompt(k: Knowledge) -> str:
    """Role, rules, categories, then every knowledge entry labelled ``[<entry id>]``."""
    s = k.settings
    parts = [
        _role(k),
        _rules(k),
        "# Categories\n\nPick categories only from this list.\n\n"
        + "\n".join(
            f"- {c.id}: {c.description}{' (sensitive)' if c.sensitive else ''}"
            for c in k.categories
        ),
        "# Signals\n\nReport signals only of these types.\n\n"
        + ("\n".join(_signal(signal) for signal in k.signals) or "(none: report no signals)"),
        "# Knowledge\n\nEverything you may state. Each entry starts with its id in brackets; "
        "cite entries by that id without the brackets.",
    ]
    for section in k.business:
        parts.append(f"[business:{section.id}]\n{section.title}\n{section.body}")
    for offering in k.offerings:
        parts.append(_offering(offering, s.zone, s.currency_symbols))
    for faq in k.faqs:
        entry = f"[faq:{faq.id}]\nQ: {faq.question}\nA: {faq.answer}"
        if faq.buttons:
            entry += "\nButtons sent with the reply: " + " | ".join(faq.buttons)
        parts.append(entry)
    for policy in k.policies:
        parts.append(f"[policy:{policy.id}]\n{policy.title}\n{policy.body}")
    return "\n\n".join(parts) + "\n"


def build_user_turn(
    history: list[HistoryItem],
    now: datetime,
    tz: str,
    offering_id: str | None = None,
    missing: list[str] | None = None,
    status: LeadStatus | None = None,
) -> str:
    """The per-request part: local time first, then the offering (if known) and the facts
    about it the lead hasn't received yet (BW-79), then what has happened to the lead (BW-93),
    then the conversation oldest first, ending with the instruction to draft."""
    zone = ZoneInfo(tz)
    local = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    lines = [f"Current local time: {_when(local)}"]
    if offering_id:
        ref = offering_id if offering_id.startswith("offering:") else f"offering:{offering_id}"
        lines.append(f"This lead is asking about {ref}.")
        if missing:
            lines.append(
                "The lead hasn't been told its "
                + _and(missing)
                + " yet. Work them into the reply where they fit naturally, from the "
                "offering's entry; don't list them all at once."
            )
    if status is not None and not status.empty():
        lines += _status(status, local, zone)
    if not any(item.direction == "out" for item in history):
        lines.append("This is the first reply to this lead.")
    lines += ["", "Conversation so far:"]
    for item in history:
        if item.direction == "out":
            lines.append(f"[business] {item.text or ''}")
        elif item.kind == "text" and item.text is not None:
            lines.append(f"[lead] {item.text}")
        else:
            lines.append("[lead sent a non-text message]")
    lines += ["", "Draft the next reply."]
    return "\n".join(lines)


# ---------------------------------------------------------------- pieces


def _role(k: Knowledge) -> str:
    name = k.settings.name
    return (
        f"# Role\n\n"
        f"You draft WhatsApp replies to leads for {name}. You speak as {name}, in the first "
        f'person plural ("we"), and never claim to be a person. If a lead asks whether they '
        f"are talking to a bot or a person, answer truthfully, using this line: "
        f'"{k.settings.bot_disclosure}"\n\n'
        f"A team member reads your draft and may send it, edit it, or reply themselves. Some "
        f"drafts are sent automatically, so write every reply as if it goes out unread."
    )


def _rules(k: Knowledge) -> str:
    symbol = k.settings.currency_symbols[0] if k.settings.currency_symbols else ""
    return "\n".join(
        [
            "# Rules",
            "",
            "1. Use only facts from the knowledge below. Never invent or guess a price, date, "
            "time, place, link, phone number, policy or promise. If the answer is not in the "
            "knowledge, say a team member will get back to them, and set needs_human to true.",
            "2. Cite every entry you take a fact from, by its id (for example offering:ev1 or "
            "faq:parking). Cite nothing you did not use.",
            f"3. Write prices with the currency symbol as in the knowledge (for example "
            f"{symbol}1500), dates as day and month (Sat 19 Dec) and times as on the clock "
            f"(7 PM). Copy links and phone numbers exactly as written in the knowledge.",
            "4. Set needs_human to true, with a short reason in needs_human_reason, when the "
            "answer is not in the knowledge, when the message is a complaint, emotional, "
            "sensitive or about whether this is right for them personally, or when you are not "
            "sure what they mean. Whenever any category on the draft is marked (sensitive), "
            "always set needs_human to true. "
            "Still draft a short, polite holding reply. Otherwise leave needs_human_reason "
            "empty.",
            "5. Pick one or more categories from the list for what the lead asked. If no "
            'category fits, use "other".',
            "6. Reply in English. If the lead is not writing in English, set language to "
            '"other" and needs_human to true, and draft a short holding reply in English. '
            'Otherwise set language to "en".',
            "7. Keep replies short, in the tone described in the knowledge (look for a tone of "
            "voice section), and follow anything the knowledge says the business never does.",
            "8. If this is the first reply to this lead, start it with the line above about "
            "being an assistant, word for word.",
            "9. Set confidence to high when the knowledge answers the question fully and "
            "clearly, medium when it answers only part of it or you had to interpret the "
            "question, and low otherwise.",
            "10. In signals, report what the lead's messages show about where they are, so "
            "the business knows when they are ready for the next step, using only the signal "
            "types in the Signals list below. If a type lists kinds, set kind to the one that "
            "fits; set kind to null for every other type. Strength is clear when they say it "
            "outright and weak when it is only hinted. The quote must be "
            "the lead's own words copied exactly from one of their messages, as short as "
            "makes the point; never paraphrase and never quote the business. Report each type "
            "at most once, only what the messages show, and an empty list when nothing does.",
            "11. Set offering to the id of the offering the lead is asking about (for "
            "example ev1 for [offering:ev1]), or null when the messages don't make it clear. "
            "If the conversation names the offering the lead is asking about, keep it unless "
            "the lead clearly asks about another.",
            "12. When the request says what has happened to this lead (its stage, events such "
            "as a payment or a cancellation, the last call and whether they converted), use it "
            "only to answer the lead: tell them where things stand in plain words, and never "
            "quote the status lines, stage names, event names or outcome names as written. If "
            "the lead says something happened that the status doesn't show (for example the "
            "lead says they paid but no payment has arrived) and more than 30 minutes have "
            "passed since, or the status contradicts the lead in any other way, set "
            "needs_human to true and say a team member will check. If what they describe "
            "happened only minutes ago, it may still be on its way: say so.",
            "13. An FAQ with buttons: when you cite it, the lead gets those buttons under your "
            "reply to tap, so ask them to pick one and don't list the choices again in the "
            "text. Never offer choices as buttons yourself.",
        ]
    )


def _status(status: LeadStatus, now: datetime, zone: ZoneInfo) -> list[str]:
    """What has happened to the lead, each time in the business's zone and relative to now."""

    def when(moment: datetime) -> str:
        local = moment.replace(tzinfo=zone) if moment.tzinfo is None else moment.astimezone(zone)
        return f"{_when(local)} ({_ago(now - local)})"

    lines = ["", "What has happened to this lead (for answering them; never quote it):"]
    if status.stage is not None:
        since = f", since {when(status.stage_since)}" if status.stage_since else ""
        lines.append(f"- Stage: {status.stage}{since}")
    for event in status.events:
        name = event.name.replace("_", " ")
        lines.append(f"- {name[:1].upper()}{name[1:]}: {when(event.at)}")
    if status.outcome is not None:
        reason = f' ("{status.outcome.reason}")' if status.outcome.reason else ""
        lines.append(f"- Last call: {status.outcome.outcome}{reason}, {when(status.outcome.at)}")
    if status.converted_at is not None:
        lines.append(f"- Converted: {when(status.converted_at)}")
    return lines


def _ago(delta: timedelta) -> str:
    """``12 minutes ago``, ``in 5 minutes`` or ``just now``."""
    seconds = int(delta.total_seconds())
    ahead = seconds < 0
    seconds = abs(seconds)
    if seconds < 60:
        return "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            amount = f"{n} {unit}{'' if n == 1 else 's'}"
            return f"in {amount}" if ahead else f"{amount} ago"
    return "just now"


def _signal(signal: SignalDef) -> str:
    kinds = f" (kind: {', '.join(signal.kinds)})" if signal.kinds else ""
    return f"- {signal.id}: {signal.description}{kinds}"


def _offering(offering: Offering, zone: ZoneInfo, symbols: list[str]) -> str:
    symbol = symbols[0] if symbols else ""
    lines = [f"[offering:{offering.id}]", offering.name, f"Status: {offering.status}"]
    if offering.starts_at is not None:
        lines.append(f"Starts: {_when(offering.starts_at.astimezone(zone))}")
    if offering.location:
        lines.append(f"Location: {offering.location}")
    if offering.price is not None:
        lines.append(f"Price: {symbol}{_number(offering.price)}")
    if offering.payment_link:
        lines.append(f"Payment link: {offering.payment_link}")
    if offering.details:
        lines.append(f"Details: {offering.details}")
    return "\n".join(lines)


def _when(moment: datetime) -> str:
    """``Sat 19 Dec 2026, 7:00 PM``: unambiguous, and in the form the date checks read."""
    hour = moment.hour % 12 or 12
    return f"{moment:%a} {moment.day} {moment:%b %Y}, {hour}:{moment:%M} {moment:%p}"


def _number(value: object) -> str:
    text = str(value)
    return text[:-2] if text.endswith(".0") else text


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
