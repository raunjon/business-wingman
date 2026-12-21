"""What a chat is about, as the owner reads it: its question categories by name.

A chat's categories are those of its newest draft (see `ChatSummary.categories`). A category the
knowledge files no longer have keeps its id, marked "(removed)". "other" is the drafter's own
category for a question that fits none of the business's, so it is never removed.
"""

from dataclasses import dataclass

from wingman_leads.knowledge.check import RESERVED_CATEGORY
from wingman_leads.knowledge.models import Knowledge

NOT_SORTED = "Not sorted yet"
OTHER_LABEL = "Other"


@dataclass(frozen=True)
class CategoryTag:
    id: str
    label: str
    sensitive: bool = False
    removed: bool = False


def tag(k: Knowledge, category_id: str) -> CategoryTag:
    category = k.category(category_id)
    if category is None and category_id == RESERVED_CATEGORY:
        return CategoryTag(category_id, OTHER_LABEL)
    if category is None:
        return CategoryTag(category_id, f"{category_id} (removed)", removed=True)
    return CategoryTag(category_id, category.label, sensitive=category.sensitive)


def tags(k: Knowledge, category_ids: list[str] | None) -> list[CategoryTag]:
    """Each category once, in the draft's order."""
    return [tag(k, c) for c in dict.fromkeys(category_ids or [])]
