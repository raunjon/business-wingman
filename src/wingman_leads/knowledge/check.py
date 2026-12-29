"""Consistency checks on loaded knowledge: problems that make it unsafe to use.

The loader already rejects files that don't parse or don't fit the schema. These
checks look at the knowledge as a whole, so they also hold for a ``Knowledge`` built
some other way than from files.
"""

from collections.abc import Sequence

from wingman_leads.knowledge.models import (
    BUILTIN_EVENTS,
    MAX_BUTTON_TITLE,
    MAX_BUTTONS,
    PLACEHOLDER,
    REQUIRED_FACTS,
    Knowledge,
    Template,
)

TEMPLATES_FILE = "templates.yaml"
PATH_FILE = "path.yaml"
SIGNALS_FILE = "signals.yaml"
RULES_FILE = "rules.yaml"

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
        (SIGNALS_FILE, k.signals),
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
    problems += check_faq_buttons(k)
    return problems + check_templates(k.templates) + check_path(k) + check_rules(k)


def check_faq_buttons(k: Knowledge) -> list[str]:
    """An FAQ's tap buttons (BW-94) within WhatsApp's limits: at most three, each at most 20
    characters, none blank, no two alike (ignoring case)."""
    problems: list[str] = []
    for faq in k.faqs:
        where = f"faqs.yaml: '{faq.id}'"
        if len(faq.buttons) > MAX_BUTTONS:
            problems.append(
                f"{where} has {len(faq.buttons)} buttons; WhatsApp allows at most {MAX_BUTTONS}"
            )
        seen: dict[str, str] = {}
        for title in faq.buttons:
            if not title:
                problems.append(f"{where} has a blank button title")
                continue
            if len(title) > MAX_BUTTON_TITLE:
                problems.append(
                    f"{where} button '{title}' has {len(title)} characters; WhatsApp allows at "
                    f"most {MAX_BUTTON_TITLE}"
                )
            key = title.casefold()
            if key in seen:
                problems.append(f"{where} has the button '{seen[key]}' more than once")
            else:
                seen[key] = title
    return problems


def check_rules(k: Knowledge) -> list[str]:
    """The interest rules name only signals signals.yaml lists (or the built-in ones)."""
    known = {s.id for s in k.signals}
    where = RULES_FILE if k.rules is not None else f"the built-in interest rules (no {RULES_FILE})"
    problems = []
    for number, rule in enumerate(k.interest_rules.rules, start=1):
        for signal in rule.when.named:
            if signal not in known:
                problems.append(
                    f"{where}: rule {number} ('{rule.reason}') names signal '{signal}', which "
                    f"isn't listed in {SIGNALS_FILE}"
                )
    return problems


def check_path(k: Knowledge) -> list[str]:
    """path.yaml against itself, templates.yaml, signals.yaml and the offerings: unique stage and
    event names, signals that are listed, events that exist and make sense where they are used,
    templates that can be sent, required facts every current offering can supply, and ads that
    map to real offerings."""
    path = k.path
    if path is None:
        return []
    problems: list[str] = []

    seen: set[str] = set()
    for stage in path.stages:
        if stage.id in seen:
            problems.append(f"{PATH_FILE}: stage id '{stage.id}' is used more than once")
        seen.add(stage.id)

    listed: set[str] = set()
    for event in path.events:
        if event in BUILTIN_EVENTS:
            problems.append(f"{PATH_FILE}: '{event}' is a built-in event; take it out of events")
        elif event in listed:
            problems.append(f"{PATH_FILE}: event '{event}' is listed more than once under events")
        listed.add(event)

    known = {s.id for s in k.signals}
    for stage in path.stages:
        for signal in dict.fromkeys(stage.when.signals):
            if signal not in known:
                problems.append(
                    f"{PATH_FILE}: stage '{stage.id}' starts on signal '{signal}', which isn't "
                    f"listed in {SIGNALS_FILE}; add it there"
                )

    for index, stage in enumerate(path.stages):
        event = stage.when.event
        if event is None:
            continue
        if event not in BUILTIN_EVENTS and event not in listed:
            problems.append(
                f"{PATH_FILE}: stage '{stage.id}' starts on event '{event}', which is neither a "
                "built-in event nor listed under events"
            )
        if event not in ("template_sent", "outcome_positive"):
            continue
        if index == 0:
            problems.append(
                f"{PATH_FILE}: stage '{stage.id}' starts on {event}, but it is the first stage"
            )
            continue
        before = path.stages[index - 1]
        if event == "template_sent" and before.template is None:
            problems.append(
                f"{PATH_FILE}: stage '{stage.id}' starts on template_sent, but the stage before "
                f"it ('{before.id}') sends no template"
            )
        if event == "outcome_positive" and before.kind != "human":
            problems.append(
                f"{PATH_FILE}: stage '{stage.id}' starts on outcome_positive, but the stage "
                f"before it ('{before.id}') is not a human step"
            )

    problems += _path_templates(k)

    current = [o for o in k.offerings if o.status == "current"]
    for stage in path.stages:
        for fact in stage.required_facts:
            field = REQUIRED_FACTS[fact]
            for offering in current:
                if getattr(offering, field) in (None, ""):
                    problems.append(
                        f"{PATH_FILE}: stage '{stage.id}' needs {fact}, but current offering "
                        f"'{offering.id}' has no {field} in {k.offerings_source}"
                    )

    offering_ids = {o.id for o in k.offerings}
    mapped: set[str] = set()
    for ad in path.ads:
        if ad.ad_id in mapped:
            problems.append(f"{PATH_FILE}: ad '{ad.ad_id}' is mapped more than once")
        mapped.add(ad.ad_id)
        if ad.offering not in offering_ids:
            problems.append(
                f"{PATH_FILE}: ad '{ad.ad_id}' maps to offering '{ad.offering}', which isn't in "
                f"{k.offerings_source}"
            )
    return problems


def _path_templates(k: Knowledge) -> list[str]:
    path = k.path
    assert path is not None
    sent = [s for s in path.stages if s.template is not None]
    named = path.template_names
    if not k.templates:
        return [
            f"{PATH_FILE}: names templates ({', '.join(named)}), but there is no "
            f"{TEMPLATES_FILE}; add it, or run `wingman templates refresh`"
        ]
    problems: list[str] = []
    for stage in sent:
        what = f"stage '{stage.id}' sends template '{stage.template}'"
        problems += _sendable(k.templates, stage.template, what, f"{what}, which")
    confirmation = path.confirmation_template
    if confirmation not in {s.template for s in sent}:
        what = f"the confirmation template '{confirmation}'"
        problems += _sendable(k.templates, confirmation, what, what)
    return problems


def path_notices(k: Knowledge) -> list[str]:
    """Things about the path worth knowing that don't make the knowledge unsafe: a template the
    path sends with a media header and no link to send in it (BW-109), or one that isn't
    approved on WhatsApp right now. Meta approves, pauses and disables
    templates on its own, so that can't stop a Reload, a refresh or an edit; phase 4 won't send
    such a template, and this says so."""
    path = k.path
    if path is None or not k.templates:
        return []
    notices: list[str] = []
    stage_templates = {s.template for s in path.stages}
    named = [
        (f"stage '{s.id}' sends template '{s.template}', which", s.template)
        for s in path.stages
        if s.template is not None
    ]
    if path.confirmation_template not in stage_templates:
        confirmation = path.confirmation_template
        named.append((f"the confirmation template '{confirmation}'", confirmation))
    for which, name in named:
        entries = [t for t in k.templates if t.name == name]
        for t in entries:
            # Meta refuses a media header sent without its file (BW-109). A notice, so knowledge
            # that loaded before this check still does.
            if t.media_header is not None and t.header_media is None:
                language = f" ({t.language})" if len(entries) > 1 else ""
                notices.append(
                    f"{PATH_FILE}: {which}{language} has {_a(t.media_header)} header but no "
                    f"header_media link in {TEMPLATES_FILE}, so WhatsApp would refuse it"
                )
        if entries and not any(t.status == "approved" for t in entries):
            statuses = " or ".join(sorted({t.status for t in entries}))
            notices.append(
                f"{PATH_FILE}: {which} isn't approved on WhatsApp (it is {statuses}), so it "
                "can't be sent yet"
            )
    return notices


def _sendable(templates: Sequence[Template], name: str, what: str, which: str) -> list[str]:
    """Problems with sending template `name`: not there, not approved, or a variable Wingman
    wouldn't know how to fill. `what` names it in a message, `which` starts one about it."""
    entries = [t for t in templates if t.name == name]
    if not entries:
        return [f"{PATH_FILE}: {which} isn't in {TEMPLATES_FILE}"]
    # Approval is Meta's to give and take away, so it is a notice (path_notices), not a problem.
    # Sources are the owner's: every language needs them, whatever its status, so a status change
    # on WhatsApp never changes what this reports.
    problems = []
    for t in entries:
        language = f" ({t.language})" if len(entries) > 1 else ""
        for v in t.variables:
            if v.source is None:
                where = v.part if v.part.startswith("button") else f"the {v.part}"
                problems.append(
                    f"{PATH_FILE}: {what}{language}, but {{{{{v.key}}}}} in {where} has no "
                    f"source in {TEMPLATES_FILE}: say where its value comes from"
                )
    return problems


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


def _a(noun: str) -> str:
    return f"an {noun}" if noun[0] in "aeiou" else f"a {noun}"
