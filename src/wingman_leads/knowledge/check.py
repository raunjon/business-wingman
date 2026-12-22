"""Consistency checks on loaded knowledge: problems that make it unsafe to use.

The loader already rejects files that don't parse or don't fit the schema. These
checks look at the knowledge as a whole, so they also hold for a ``Knowledge`` built
some other way than from files.
"""

from collections.abc import Sequence

from wingman_leads.knowledge.models import PLACEHOLDER, Knowledge, Template

TEMPLATES_FILE = "templates.yaml"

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
    return problems + check_templates(k.templates)


def check_templates(templates: Sequence[Template]) -> list[str]:
    """Problems in templates.yaml that need no other file: a name listed twice for one language,
    placeholders and the variables list out of step, and, once a template has a purpose, a
    variable with no source (Wingman wouldn't know what to put in it)."""
    problems: list[str] = []
    seen: set[tuple[str, str]] = set()
    reported: set[tuple[str, str]] = set()
    for t in templates:
        key = (t.name, t.language)
        if key in seen and key not in reported:
            problems.append(
                f"{TEMPLATES_FILE}: '{t.name}' in language '{t.language}' is listed more than once"
            )
            reported.add(key)
        seen.add(key)

    for t in templates:
        listed = {(v.part, v.key) for v in t.variables}
        for part in ["header", "body"] + [f"button {i}" for i in range(1, len(t.buttons) + 1)]:
            for key in _placeholders(t.part_text(part) or ""):
                if (part, key) not in listed:
                    problems.append(
                        f"{TEMPLATES_FILE}: {t.label}: {{{{{key}}}}} in {_where(part)} has no "
                        "entry under variables"
                    )
        for v in t.variables:
            text = t.part_text(v.part)
            if text is None:
                problems.append(
                    f"{TEMPLATES_FILE}: {t.label}: variables lists {{{{{v.key}}}}} in {v.part}, "
                    f"but there is no {v.part}"
                )
            elif v.key not in _placeholders(text):
                problems.append(
                    f"{TEMPLATES_FILE}: {t.label}: variables lists {{{{{v.key}}}}} in "
                    f"{_where(v.part)}, which {_where(v.part)} doesn't use"
                )
            elif t.purpose is not None and v.source is None:
                problems.append(
                    f"{TEMPLATES_FILE}: {t.label} has purpose '{t.purpose}', so "
                    f"{{{{{v.key}}}}} in {_where(v.part)} needs a source: say where its value "
                    "comes from (for example lead.name, or given)"
                )
    return problems


def _placeholders(text: str) -> list[str]:
    keys: list[str] = []
    for key in PLACEHOLDER.findall(text):
        if key not in keys:
            keys.append(key)
    return keys


def _where(part: str) -> str:
    return part if part.startswith("button") else f"the {part}"


def _duplicate_ids(file_name: str, ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: list[str] = []
    for item_id in ids:
        if item_id in seen and item_id not in duplicates:
            duplicates.append(item_id)
        seen.add(item_id)
    return [f"{file_name}: id '{item_id}' is used more than once" for item_id in duplicates]
