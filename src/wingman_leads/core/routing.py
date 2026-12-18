"""Whether a draft goes out on its own or waits for the owner. A fixed rule, no model involved.

A draft is sent automatically only when every one of its categories is switched to `auto`,
none is sensitive or unknown, every check passed, the assistant didn't ask for a person, the
lead wrote in English and the 24-hour reply window is open. Anything else goes to the owner,
with every reason it was held.

Reasons are shown on the dashboard and sent in phone notifications, so they are fixed phrases
plus category ids found in the knowledge folder: never message text, draft text, a category id
the model made up, or a check's detail (which can quote a phone number). The details stay on
the draft.
"""

from dataclasses import dataclass, field

from wingman_leads.assistant.schema import DraftResult
from wingman_leads.checks.run import SENSITIVE_CATEGORY, UNKNOWN_CATEGORY, CheckFailure
from wingman_leads.knowledge.models import Knowledge

AUTO = "auto"
UNKNOWN_CATEGORY_REASON = "a category the business doesn't have"


@dataclass(frozen=True)
class Route:
    auto: bool
    reasons: list[str] = field(default_factory=list)


def decide(
    result: DraftResult | None,
    failures: list[CheckFailure],
    modes: dict[str, str],
    k: Knowledge,
    *,
    window_open: bool,
) -> Route:
    """Route one draft. `modes` maps category id to mode; a missing category means approval."""
    reasons: list[str] = []
    category_reasons: list[str] = []

    if result is None:
        reasons.append("no draft was produced")
    else:
        if result.needs_human:
            reasons.append("the assistant asked for a person to answer")
        if result.language != "en":
            reasons.append("the lead didn't write in English")
        if not result.categories:
            category_reasons.append("no question category was recognised")
        for category_id in dict.fromkeys(result.categories):
            category = k.category(category_id)
            if category is None:
                # The model wrote this id, so it may hold anything, even a lead's number.
                # Only ids found in the knowledge folder are safe to repeat.
                if UNKNOWN_CATEGORY_REASON not in category_reasons:
                    category_reasons.append(UNKNOWN_CATEGORY_REASON)
            elif category.sensitive:
                category_reasons.append(f"'{category_id}' is sensitive")
            elif modes.get(category_id, "approval") != AUTO:
                category_reasons.append(f"'{category_id}' is set to approval")
    reasons += category_reasons

    for code in dict.fromkeys(f.code for f in failures):
        # The checks also flag unknown and sensitive categories; say that once, by category.
        if code in (UNKNOWN_CATEGORY, SENSITIVE_CATEGORY) and category_reasons:
            continue
        reasons.append(f"check failed: {code}")

    if not window_open:
        reasons.append("the 24-hour reply window is closed")

    # Any failure blocks, even one whose reason was folded into a category reason above.
    auto = not reasons and not failures
    return Route(auto=auto, reasons=reasons)
