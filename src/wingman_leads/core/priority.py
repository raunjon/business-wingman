"""How urgently a chat needs the owner: high, normal or low, with every reason that applied.

Fixed rules over what Wingman already stores, no model involved. Worked out on every read and
never stored, so it can't go stale. The thresholds come from `priority` in settings.yaml.

Reasons are shown on the dashboard, so they are fixed sentences: never message or draft text.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from wingman_leads.checks.run import (
    DATE_MISMATCH,
    PRICE_MISMATCH,
    SENSITIVE_CATEGORY,
    TIME_MISMATCH,
    UNKNOWN_CATEGORY,
    UNKNOWN_CITATION,
    UNKNOWN_PHONE,
    UNKNOWN_URL,
)
from wingman_leads.core.messaging import REPLY_WINDOW
from wingman_leads.core.views import ChatSummary, PriorityRules
from wingman_leads.knowledge.models import Knowledge

Level = Literal["high", "normal", "low"]
_RANK: dict[str, int] = {"high": 0, "normal": 1, "low": 2}

# Check failures that only send a draft to a person.
ROUTING_CODES = frozenset({UNKNOWN_CATEGORY, SENSITIVE_CATEGORY})
# Check failures that mean the draft may state something wrong: every other code the checks give.
ALERT_CODES = frozenset(
    {UNKNOWN_CITATION, PRICE_MISMATCH, DATE_MISMATCH, TIME_MISMATCH, UNKNOWN_URL, UNKNOWN_PHONE}
)


@dataclass(frozen=True)
class Priority:
    level: Level
    reasons: list[str] = field(default_factory=list)

    @property
    def rank(self) -> int:
        """Sorts high before normal before low."""
        return _RANK[self.level]


def chat_priority(chat: ChatSummary, *, k: Knowledge, now: datetime) -> Priority:
    lead = chat.lead
    if not (chat.waiting or chat.unanswered):
        handled = lead.handled_at is not None and (
            chat.last_message is None or lead.handled_at >= chat.last_message.created_at
        )
        return Priority("low", ["Handled outside the chat" if handled else "Answered"])
    if lead.last_inbound_at is None or now - lead.last_inbound_at > REPLY_WINDOW:
        return Priority("low", ["The 24-hour reply window has closed"])

    rules = k.settings.priority
    reasons: list[str] = []
    closes_in = lead.last_inbound_at + REPLY_WINDOW - now
    if closes_in <= timedelta(hours=rules.window_warning_hours):
        reasons.append(f"The reply window closes in {duration(closes_in)}")

    draft = chat.pending_draft
    if draft is not None:
        if any(f.get("code") in ALERT_CODES for f in draft.check_failures):
            reasons.append("The draft failed a fact check")
        if any(_sensitive(k, c) for c in draft.categories):
            reasons.append("It's about a sensitive topic")
        if draft.needs_human:
            reasons.append("The assistant asked for a person")
    if chat.last_reply is not None and chat.last_reply.delivery_status == "failed":
        reasons.append("Our last reply wasn't delivered")
    if draft is not None and draft.send_error:
        reasons.append("An automatic send failed")

    if chat.waiting_since is not None:
        waited = now - chat.waiting_since
        if waited > timedelta(minutes=rules.slow_minutes):
            reasons.append(f"Waiting {duration(waited)}")

    return Priority("high" if reasons else "normal", reasons)


def rules(k: Knowledge, now: datetime) -> PriorityRules:
    """The same rules, for filtering by priority in the database (`all_chats`)."""
    return PriorityRules(
        now=now,
        window_warning_hours=k.settings.priority.window_warning_hours,
        slow_minutes=k.settings.priority.slow_minutes,
        sensitive=frozenset(c.id for c in k.categories if c.sensitive),
        alert_codes=ALERT_CODES,
    )


def _sensitive(k: Knowledge, category_id: str) -> bool:
    category = k.category(category_id)
    return category is not None and category.sensitive


def duration(span: timedelta) -> str:
    """25 min, 2 h, 1 h 20 min, 1 d 3 h: as an owner would say it."""
    minutes = max(0, int(span.total_seconds() // 60))
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    return f"{hours // 24} d {hours % 24} h"
