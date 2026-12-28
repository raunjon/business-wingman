"""A three-way merge of templates.yaml, one template at a time (BW-116).

Wingman's own pull requests change templates.yaml on a branch while other changes go live on the
base. Catching such a branch up with the base keeps both sides' changes: each template (by name
and language) is taken from whichever side changed it since the two parted, and from the branch
when both did, so the change under review is never silently dropped.
"""

from wingman_leads.knowledge.loader import load_templates
from wingman_leads.knowledge.models import KnowledgeError, Template


def merge_templates(base: bytes | None, ours: bytes | None, theirs: bytes | None) -> bytes | None:
    """`ours` is the branch's file, `theirs` the live one, `base` the file where they parted.
    None when a side's file can't be read as templates: the caller keeps its own version."""
    from wingman_leads.knowledge.templates_refresh import to_yaml

    try:
        sides = [_keyed(content) for content in (base, ours, theirs)]
    except KnowledgeError:
        return None
    was, mine, live = sides
    merged: dict[tuple[str, str], Template] = {}
    for key in [*live, *(k for k in mine if k not in live), *(k for k in was if k not in live)]:
        if key in merged:
            continue
        old, new = _dump(was.get(key)), _dump(mine.get(key))
        pick = live.get(key) if new == old else mine.get(key)
        if pick is not None:
            merged[key] = pick
    return to_yaml(list(merged.values()))


def _keyed(content: bytes | None) -> dict[tuple[str, str], Template]:
    templates = load_templates(content) if content is not None else []
    return {(t.name, t.language): t for t in templates}


def _dump(template: Template | None) -> dict | None:
    return template.model_dump(mode="json") if template is not None else None
