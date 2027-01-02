"""Sending the path's templates to leads on Wingman's own Cloud API number (BW-81).

A template goes out three ways: the owner sends one from the Desk, the business's system asks
for one through the messaging API, or an assistant stage with a template proposes it when the
lead reaches the stage. A proposal waits for the owner until that stage is switched to automatic
on the Settings page, which is offered once the owner has sent enough of them unchanged (like a
category). A stage that asks for money (its template carries the payment link) never sends by
itself before the lead has seen the stage's other required facts.

Relay leads get nothing: their own system sends, and the stage change event is its cue.

Each variable has a key, "<part> <key>" ("body 1", "header 1", "button 1 1"), and its value is
filled from the variable's `source` in templates.yaml: the lead's name or number, the business's
name, or a fact of the lead's offering. A `given` value, or one the offering doesn't have, must
be typed in before it can be sent.
"""

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import get_args

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from wingman_leads.channels.base import UNKNOWN_OUTCOMES, ChannelError
from wingman_leads.core import lead_facts, lead_offerings
from wingman_leads.db.models import CategoryMode, Lead, StageSetting, TemplateSend
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace
from wingman_leads.db.workspaces import active
from wingman_leads.knowledge.models import PLACEHOLDER, Knowledge, Offering, Stage, Template

log = logging.getLogger(__name__)

# Like a category (core/automation.py): automatic sending is offered once the owner has decided
# this many of a stage's proposals and sent at least this share of them unchanged.
MIN_DECIDED = 20
MIN_UNEDITED_RATE = 0.9
MAX_VALUE = 1000

_SOURCE_LABELS = {
    "lead.name": "the lead's name",
    "lead.phone": "the lead's number",
    "business.name": "the business's name",
    "offering.name": "the offering's name",
    "offering.date": "the offering's date",
    "offering.time": "the offering's time",
    "offering.location": "the offering's location",
    "offering.price": "the offering's price",
    "offering.payment_link": "the offering's payment link",
    "given": "a value you give",
}

# The owner's verdict on a stage's proposal. Automatic sends and superseded proposals aren't.
_DECIDED = ("sent", "sent_edited", "dismissed")


class CantSend(Exception):
    """A template can't be sent to this lead; the message says why, for the owner."""


@dataclass(frozen=True)
class Field:
    """One variable of a template, as the Desk shows it."""

    key: str
    label: str
    value: str
    source: str | None


def key(part: str, variable: str) -> str:
    return f"{part} {variable}"


# Channels whose leads get their templates from the business's own system, not Wingman.
NOT_SENDING = frozenset({"relay"})


def sends_templates(core, lead: Lead) -> bool:
    """Whether Wingman can send templates to this lead: not a relay lead (its system sends)."""
    channel = core.channels.get(lead.channel)
    return channel is not None and hasattr(channel, "send_template")


def approved(k: Knowledge) -> list[Template]:
    """Templates that can be sent, one per name: the first approved language in the file."""
    found: dict[str, Template] = {}
    for t in k.templates:
        if t.status == "approved":
            found.setdefault(t.name, t)
    return list(found.values())


def pick(k: Knowledge, name: str | None) -> Template | None:
    return next((t for t in approved(k) if t.name == name), None)


def fill(template: Template, lead: Lead, offering: Offering | None, k: Knowledge) -> dict[str, str]:
    """Each variable's value from its source; "" where there is none."""
    return {key(v.part, v.key): _value(v.source, lead, offering, k) for v in template.variables}


def fields(template: Template, values: dict[str, str]) -> list[Field]:
    return [
        Field(
            key=key(v.part, v.key),
            label=_label(v.part, v.key, v.source),
            value=values.get(key(v.part, v.key), ""),
            source=v.source,
        )
        for v in template.variables
    ]


def missing(template: Template, values: dict[str, str]) -> list[str]:
    """The labels of variables with no value."""
    return [
        _label(v.part, v.key, v.source, capital=False)
        for v in template.variables
        if not values.get(key(v.part, v.key), "").strip()
    ]


def render(template: Template, values: dict[str, str]) -> str:
    """The template's text as the lead reads it: header, body, footer and its link buttons,
    values filled in. Stored as the message's body, so what a button links to (a payment link)
    counts as seen like any link in the text."""
    parts = [
        _fill(template.header, "header", values) if template.header_format == "text" else "",
        _fill(template.body, "body", values),
        template.footer,
    ]
    for index, button in enumerate(template.buttons, start=1):
        if button.url:
            url = _fill(button.url, f"button {index}", values)
            parts.append(f"{button.text}: {url}" if button.text else url)
    return "\n".join(p for p in parts if p)


def fresh(
    session: Session, row: TemplateSend, lead: Lead, template: Template, k: Knowledge
) -> dict:
    """A proposal's values as they would go out now: filled again from the lead's offering as it
    is now (the owner may have moved the lead to another offering since it was proposed). Values
    the owner changed by hand (a failed send keeps them) stay as they are."""
    if row.values != row.proposed:
        return dict(row.values)
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    return fill(template, lead, link.offering if link else None, k)


def header_note(template: Template) -> str | None:
    """What goes with the text when the header is an image, video or document (BW-109), for the
    Desk; None for any other header."""
    media = template.media_header
    if media is None:
        return None
    if template.header_media is None:
        return f"Its {media} header has no link: add header_media to it in templates.yaml"
    return f"With the {media}: {template.header_media}"


def media_gap(template: Template) -> str | None:
    """Why the template can't be sent as it stands in templates.yaml: a media header with no
    link (BW-109). None when nothing is missing."""
    media = template.media_header
    if media is None or template.header_media is not None:
        return None
    return (
        f"Not sent: {template.name} has {_a(media)} header, and WhatsApp won't send it "
        f"without the {media}. Add its link as header_media in templates.yaml."
    )


def components(template: Template, values: dict[str, str]) -> list[dict]:
    """The `components` of a Cloud API template message. A media header goes as its link
    (BW-109); Meta refuses a send without it."""
    found: list[dict] = []
    media = template.media_header
    if media is not None and template.header_media is not None:
        found.append(
            {
                "type": "header",
                "parameters": [{"type": media, media: {"link": template.header_media}}],
            }
        )
    for part in ("header", "body"):
        params = [
            _param(v.key, values.get(key(part, v.key), "")) for v in _in_order(template, part)
        ]
        if params:
            found.append({"type": part, "parameters": params})
    for index, _button in enumerate(template.buttons):
        part = f"button {index + 1}"
        params = [
            {"type": "text", "text": values.get(key(part, v.key), "")}
            for v in _in_order(template, part)
        ]
        if params:
            found.append(
                {"type": "button", "sub_type": "url", "index": str(index), "parameters": params}
            )
    return found


def clean(template: Template, given: dict[str, str]) -> dict[str, str]:
    """The values for the template's variables from what the owner or the API sent."""
    return {
        key(v.part, v.key): str(given.get(key(v.part, v.key), "")).strip()[:MAX_VALUE]
        for v in template.variables
    }


def blocked_on(session: Session, lead: Lead, stage: Stage, k: Knowledge) -> list[str]:
    """The facts a stage asking for money still waits on: its required facts the lead hasn't
    seen, less those its own template carries. Empty for any other stage."""
    if not lead_facts.asks_for_money(stage, k):
        return []
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    if link is None:
        return []
    offering = link.offering
    seen = lead_facts.seen_facts(session, lead.id, offering, k, lead.workspace_id)
    carried = lead_facts.sent_facts(k, stage.template)
    return [
        f
        for f in lead_facts.ORDER
        if f in stage.required_facts
        and lead_facts._has(offering, f)
        and f not in seen
        and f not in carried
    ]


def propose(session: Session, lead: Lead, stage_id: str, k: Knowledge, now: datetime) -> None:
    """The lead moved to `stage_id`: a proposal still waiting from an earlier stage is
    superseded (it would be out of date), and an assistant stage with a template proposes it.
    Nothing is proposed for a relay lead or a template that can't be sent (not approved).
    Flushes; the caller commits."""
    session.execute(
        for_workspace(update(TemplateSend), TemplateSend, lead.workspace_id)
        .where(
            TemplateSend.lead_id == lead.id,
            TemplateSend.status == "pending",
            TemplateSend.source == "stage",
        )
        .values(status="superseded", decided_at=now, revision=TemplateSend.revision + 1)
    )
    path = k.path
    stage = next((s for s in path.stages if s.id == stage_id), None) if path else None
    if stage is None or stage.kind != "assistant" or stage.template is None:
        return
    if lead.channel in NOT_SENDING:
        return
    template = pick(k, stage.template)
    if template is None:
        log.warning(
            "stage %s: template %s isn't approved; nothing proposed", stage_id, stage.template
        )
        return
    link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
    values = fill(template, lead, link.offering if link else None, k)
    session.add(
        TemplateSend(
            workspace_id=lead.workspace_id,
            lead_id=lead.id,
            template=template.name,
            language=template.language,
            source="stage",
            stage=stage.id,
            status="pending",
            proposed=values,
            values=values,
            created_at=now,
        )
    )
    session.flush()


def send(
    session: Session,
    core,
    lead: Lead,
    template: Template,
    values: dict[str, str],
    *,
    sender: str,
    now: datetime,
) -> int:
    """Send `template` with `values` to `lead`; return the stored message's id. Raises
    `CantSend` (nothing sent) when a value is missing or the lead's channel sends no
    templates, and `ChannelError` when the channel failed. Flushes; the caller commits."""
    gap = media_gap(template)
    if gap is not None:
        raise CantSend(gap)
    if not sends_templates(core, lead):
        raise CantSend(
            "Not sent: this lead writes through your own system, which sends its templates. "
            "Wingman tells it when the lead reaches a stage."
        )
    gaps = missing(template, values)
    if gaps:
        raise CantSend(f"Not sent: no value for {_and(gaps)}. Fill it in and send again.")
    return core.send_template(
        session,
        lead_id=lead.id,
        name=template.name,
        language=template.language,
        components=components(template, values),
        text=render(template, values),
        sender=sender,
        now=now,
    )


def decide(
    session: Session,
    core,
    row: TemplateSend,
    lead: Lead,
    k: Knowledge,
    values: dict[str, str] | None,
    *,
    by: str,
    now: datetime,
) -> None:
    """Send a stage's proposal, as proposed or with the owner's values. On failure the
    proposal stays waiting with the reason, and the error is raised. The caller commits."""
    template = pick(k, row.template)
    if template is None:
        raise CantSend(f"Not sent: {row.template} isn't an approved template any more.")
    chosen = clean(template, values) if values is not None else dict(row.values)
    try:
        message_id = send(session, core, lead, template, chosen, sender=_sender(by), now=now)
    except (CantSend, ChannelError) as error:
        row.values = chosen
        row.send_error = str(error)
        raise
    row.values = chosen
    row.message_id = message_id
    row.send_error = None
    row.decided_at = now
    row.decided_by = by
    if by == "auto":
        row.status = "auto_sent"
    else:
        row.status = "sent" if chosen == row.proposed else "sent_edited"


def retire(
    session: Session,
    lead_id: int,
    template: str,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """The template was just sent to the lead by hand or through the API: a stage proposal
    waiting to send it is done with (else the automatic pass could send it again)."""
    for row in session.scalars(
        for_workspace(select(TemplateSend), TemplateSend, workspace_id).where(
            TemplateSend.lead_id == lead_id,
            TemplateSend.status == "pending",
            TemplateSend.source == "stage",
            TemplateSend.template == template,
        )
    ):
        row.status = "superseded"
        row.decided_at = now


def dismiss(row: TemplateSend, now: datetime, by: str = "desk") -> None:
    row.status = "dismissed"
    row.decided_at = now
    row.decided_by = by


def act_on_proposal(
    session: Session,
    core,
    k: Knowledge,
    lead_id: int,
    send_id: int,
    action: str,
    values: dict[str, str] | None,
    *,
    by: str,
    now: datetime,
    changes: dict[str, str] | None = None,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> tuple[TemplateSend, bool] | None:
    """Send or dismiss a stage's proposal, the one way the Desk and the API both do it (BW-87):
    with the lead locked, so two at once act once. `values` is the whole set (the Desk's form);
    `changes` only those changed, over the values as they would go out now (`fresh`).

    Returns None for a proposal that isn't this lead's, else the row and whether this call
    acted: False when it was already decided (or the stage's template changed since, which
    supersedes it). A failed send keeps the proposal waiting with the values tried and why,
    commits that, and raises `CantSend` or `ChannelError`. Commits."""
    lead = lock_lead(session, lead_id, workspace_id)
    row = get_in_workspace(session, TemplateSend, send_id, workspace_id, populate_existing=True)
    if lead is None or row is None or row.lead_id != lead_id or row.source != "stage":
        session.rollback()
        return None
    if row.status == "pending" and stale(row, k):
        # path.yaml changed the stage's template since: this proposal is no longer its.
        row.status = "superseded"
    if row.status != "pending":
        # Already sent, dismissed or replaced, maybe in another tab or by another system.
        session.commit()
        return row, False
    if action == "dismiss":
        dismiss(row, now, by)
        session.commit()
        return row, True
    if changes is not None:
        template = pick(k, row.template)
        current = fresh(session, row, lead, template, k) if template else dict(row.values)
        values = {**current, **changes}
    try:
        decide(session, core, row, lead, k, values, by=by, now=now)
    except (CantSend, ChannelError):
        session.commit()
        raise
    session.commit()
    return row, True


def pending(
    session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> TemplateSend | None:
    return session.scalars(
        for_workspace(select(TemplateSend), TemplateSend, workspace_id)
        .where(TemplateSend.lead_id == lead_id, TemplateSend.status == "pending")
        .order_by(TemplateSend.id.desc())
    ).first()


def send_due(session: Session, core, k: Knowledge, now: datetime) -> int:
    """Send every waiting proposal of the core's workspace whose stage is automatic, unless
    it asks for money before the lead has seen the rest, or a value is missing (those
    wait for the owner). A failed send stays waiting with its reason and is not tried again by
    itself. Commits each."""
    return sum(send_each(session, core, k, now))


def send_each(session: Session, core, k: Knowledge, now: datetime) -> Iterator[bool]:
    """`send_due`, stopping after each send tried (whether it went out), with nothing open in the
    database: the worker lets other workspaces have a turn in between (BW-124)."""
    modes = _stored_modes(session, core.workspace_id)
    auto = [s for s in (k.path.stages if k.path else []) if modes.get(s.id) == "auto"]
    if not auto:
        return
    ids = session.scalars(
        for_workspace(select(TemplateSend.id), TemplateSend, core.workspace_id).where(
            TemplateSend.status == "pending",
            TemplateSend.source == "stage",
            TemplateSend.stage.in_([s.id for s in auto]),
            TemplateSend.send_error.is_(None),
        )
    ).all()
    session.commit()
    for row_id in ids:
        sent = False
        try:
            lead = _locked_lead_for(session, row_id, core.workspace_id)
            row = get_in_workspace(session, TemplateSend, row_id, core.workspace_id)
            # Checked again under the lead's lock: another pass may have sent it, or tried and
            # failed (after a timeout it may have reached the lead: never sent twice by itself).
            if lead is None or row is None or row.status != "pending" or row.send_error:
                session.rollback()
                continue
            # Suspended since this pass began (BW-124): nothing of its goes out.
            if not active(session, core.workspace_id):
                session.rollback()
                return
            stage = next(s for s in auto if s.id == row.stage)
            if stale(row, k):
                # path.yaml gave the stage another template since: never send the old one
                # (its prerequisites were checked against the new one).
                row.status = "superseded"
                session.commit()
                continue
            if lead.stage != row.stage or blocked_on(session, lead, stage, k):
                session.rollback()
                continue
            template = pick(k, row.template)
            if template is None:
                session.rollback()
                continue
            values = fresh(session, row, lead, template, k)
            if values != row.values:
                row.proposed = row.values = values
            if missing(template, row.values):
                session.commit()
                continue
            try:
                decide(session, core, row, lead, k, None, by="auto", now=now)
            except (CantSend, ChannelError) as error:
                unknown = isinstance(error, ChannelError) and error.reason in UNKNOWN_OUTCOMES
                log.warning(
                    "automatic template send failed (%s)", "unknown" if unknown else "not sent"
                )
                session.commit()
            else:
                session.commit()
                sent = True
        except Exception:
            session.rollback()
            log.exception("sending template proposal %d failed", row_id)
        yield sent


@dataclass(frozen=True)
class StageStats:
    stage_id: str
    name: str
    template: str
    mode: CategoryMode
    decided: int
    sent_unedited: int
    sent_edited: int
    dismissed: int
    unedited_rate: float | None
    ready_for_auto: bool
    asks_for_money: bool


def stage_stats(
    session: Session,
    k: Knowledge,
    *,
    min_decided: int = MIN_DECIDED,
    min_unedited_rate: float = MIN_UNEDITED_RATE,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> list[StageStats]:
    """One row per assistant stage with a template, in path order."""
    stages = [s for s in (k.path.stages if k.path else []) if s.kind == "assistant" and s.template]
    counts = {s.id: dict.fromkeys(_DECIDED, 0) for s in stages}
    for stage_id, status in session.execute(
        for_workspace(
            select(TemplateSend.stage, TemplateSend.status), TemplateSend, workspace_id
        ).where(TemplateSend.source == "stage", TemplateSend.status.in_(_DECIDED))
    ):
        if stage_id in counts:
            counts[stage_id][status] += 1
    stored = _stored_modes(session, workspace_id)
    result = []
    for s in stages:
        c = counts[s.id]
        decided = sum(c.values())
        rate = c["sent"] / decided if decided else None
        mode = stored.get(s.id, "approval")
        result.append(
            StageStats(
                stage_id=s.id,
                name=s.name,
                template=s.template or "",
                mode=mode,
                decided=decided,
                sent_unedited=c["sent"],
                sent_edited=c["sent_edited"],
                dismissed=c["dismissed"],
                unedited_rate=rate,
                ready_for_auto=mode == "approval"
                and decided >= min_decided
                and rate is not None
                and rate >= min_unedited_rate,
                asks_for_money=lead_facts.asks_for_money(s, k),
            )
        )
    return result


def set_mode(
    session: Session,
    stage_id: str,
    mode: str,
    *,
    k: Knowledge,
    now: datetime,
    workspace_id: int = DEFAULT_WORKSPACE_ID,
) -> None:
    """Switch a stage's template action between "approval" and "auto", and commit."""
    if mode not in get_args(CategoryMode):
        raise ValueError(f"unknown mode {mode!r}; use 'approval' or 'auto'")
    stage = next((s for s in (k.path.stages if k.path else []) if s.id == stage_id), None)
    if stage is None or stage.kind != "assistant" or not stage.template:
        raise ValueError(f"no assistant stage {stage_id!r} with a template in path.yaml")
    try:
        key = (workspace_id, stage_id)
        setting = get_in_workspace(session, StageSetting, key, workspace_id)
        if setting is None:
            session.add(
                StageSetting(
                    workspace_id=workspace_id, stage_id=stage_id, mode=mode, changed_at=now
                )
            )
        else:
            setting.mode = mode
            setting.changed_at = now
        session.commit()
    except Exception:
        session.rollback()
        raise


def _stored_modes(session: Session, workspace_id: int) -> dict[str, CategoryMode]:
    return dict(
        session.execute(
            for_workspace(
                select(StageSetting.stage_id, StageSetting.mode), StageSetting, workspace_id
            )
        ).all()
    )


def _locked_lead_for(session: Session, row_id: int, workspace_id: int) -> Lead | None:
    lead_id = session.scalar(
        for_workspace(select(TemplateSend.lead_id), TemplateSend, workspace_id).where(
            TemplateSend.id == row_id
        )
    )
    if lead_id is None:
        return None
    return lock_lead(session, lead_id, workspace_id)


def stale(row: TemplateSend, k: Knowledge) -> bool:
    """A stage's proposal whose stage is gone from the path or now names another template."""
    if row.source != "stage":
        return False
    stage = next((s for s in k.path.stages if s.id == row.stage), None) if k.path else None
    return stage is None or stage.template != row.template


def lock_lead(
    session: Session, lead_id: int, workspace_id: int = DEFAULT_WORKSPACE_ID
) -> Lead | None:
    """Lock the lead for the rest of the transaction and read it afresh; None if there's none.

    SQLite ignores `FOR UPDATE`, so a no-op write takes the lock first (SQLite's write lock; the
    row lock on Postgres), as `actions._locked_lead` does for drafts. Without it two sends of
    one proposal could both see it pending and both reach WhatsApp."""
    session.execute(
        for_workspace(update(Lead), Lead, workspace_id)
        .where(Lead.id == lead_id)
        .values(id=Lead.id)
        .execution_options(synchronize_session=False)
    )
    return session.scalar(
        for_workspace(select(Lead), Lead, workspace_id)
        .where(Lead.id == lead_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _sender(by: str) -> str:
    return {"auto": "assistant", "api": "api"}.get(by, "owner")


def _value(source: str | None, lead: Lead, offering: Offering | None, k: Knowledge) -> str:
    if source == "lead.name":
        return (lead.display_name or "").strip()
    if source == "lead.phone":
        return lead.external_id if lead.channel != "simulator" else ""
    if source == "business.name":
        return k.settings.name
    if offering is None or source is None or not source.startswith("offering."):
        return ""
    if source in ("offering.date", "offering.time"):
        if offering.starts_at is None:
            return ""
        local = offering.starts_at.astimezone(k.settings.zone)
        if source == "offering.date":
            return f"{local:%a} {local.day} {local:%b}"
        hour = local.hour % 12 or 12
        return f"{hour}:{local:%M} {local:%p}"
    if source == "offering.price":
        return _number(offering.price) if offering.price is not None else ""
    value = getattr(offering, source.removeprefix("offering."), None)
    return str(value) if value else ""


def _number(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _label(part: str, variable: str, source: str | None, *, capital: bool = True) -> str:
    where = f"{{{{{variable}}}}} in the {part}"
    if source not in _SOURCE_LABELS:
        return where
    what = _SOURCE_LABELS[source]
    if capital:
        what = what[:1].upper() + what[1:]
    return f"{what} ({where})"


def _fill(text: str, part: str, values: dict[str, str]) -> str:
    return PLACEHOLDER.sub(lambda m: values.get(key(part, m.group(1)), m.group(0)), text)


def _in_order(template: Template, part: str) -> list:
    # WhatsApp fills numbered parameters by position, and templates.yaml may list {{2}} before
    # {{1}}: numbered ones go by number (named ones are sent with their names, in any order).
    found = [v for v in template.variables if v.part == part]
    return sorted(found, key=lambda v: (not v.key.isdigit(), int(v.key) if v.key.isdigit() else 0))


def _param(variable: str, value: str) -> dict:
    # A named parameter ({{first_name}}) is sent with its name; a numbered one by position.
    if variable.isdigit():
        return {"type": "text", "text": value}
    return {"type": "text", "parameter_name": variable, "text": value}


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _a(noun: str) -> str:
    return f"an {noun}" if noun[0] in "aeiou" else f"a {noun}"
