"""Consistency checks on loaded knowledge: problems that make it unsafe to use.

The loader already rejects files that don't parse or don't fit the schema. These
checks look at the knowledge as a whole, so they also hold for a ``Knowledge`` built
some other way than from files.
"""

from collections.abc import Sequence

from wingman_leads.knowledge.models import Knowledge

# The classifier files a question it cannot place under "other", so a business may
# not define its own category with that name.
RESERVED_CATEGORY = "other"


def check_knowledge(k: Knowledge) -> list[str]:
    problems: list[str] = []
    for file_name, items in (
        ("business.md", k.business),
        (k.offerings_source, k.offerings),
        ("faqs.yaml", k.faqs),
        ("policies.md", k.policies),
        ("categories.yaml", k.categories),
    ):
        problems += _duplicate_ids(file_name, [item.id for item in items])

    for category in k.categories:
        if category.id.lower() == RESERVED_CATEGORY:
            problems.append(
                f"categories.yaml: '{category.id}' is reserved for questions that fit no "
                "other category; rename it"
            )

    # Only past offerings is fine: between events there is nothing to sell, and leads can still
    # ask about the ones that happened. An upcoming one with nothing current is a slip.
    statuses = {o.status for o in k.offerings}
    if statuses - {"past"} and "current" not in statuses:
        problems.append(
            f"{k.offerings_source}: no offering has status 'current', so Wingman has nothing "
            "to sell; mark the one you are selling now as current, or every one as past "
            "between events"
        )

    for offering in k.offerings:
        if offering.payment_link is not None and not offering.payment_link.startswith("https://"):
            problems.append(
                f"{k.offerings_source}: '{offering.id}' payment_link must start with https:// "
                f"(got '{offering.payment_link}')"
            )
    return problems


def _duplicate_ids(file_name: str, ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: list[str] = []
    for item_id in ids:
        if item_id in seen and item_id not in duplicates:
            duplicates.append(item_id)
        seen.add(item_id)
    return [f"{file_name}: id '{item_id}' is used more than once" for item_id in duplicates]
