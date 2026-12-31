"""Call briefs and template proposals on the messaging API (BW-87): what a person working in
another system needs to prepare for a call and to handle Wingman's proposed template sends,
without opening the Desk.

The brief is the Desk's (`web/brief_page.py`) as JSON; saving notes and asking for the opening
line do what the Desk's buttons do, and the opening line's Claude spend counts against the
calling key. Proposals are sent and dismissed through `template_sends.act_on_proposal`, the
Desk's own function, so the rows, events and the stage's automatic-sending readiness come out
the same. Auth and error shape are the messaging API's (`web/api.py`); `{ref}` finds a lead as
`GET /api/leads/{ref}` does.
"""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from wingman_leads.assistant.claude import BudgetReached
from wingman_leads.channels.base import UNKNOWN_OUTCOMES, ChannelError
from wingman_leads.core import actions, lead_facts, lead_offerings, opening, template_sends
from wingman_leads.core.messaging import WindowClosed
from wingman_leads.db.models import Lead, LeadBrief, TemplateSend
from wingman_leads.db.scope import for_workspace
from wingman_leads.knowledge.models import Knowledge
from wingman_leads.web import brief_page
from wingman_leads.web.api import (
    MAX_TEXT,
    PREFIX,
    ApiError,
    ErrorBody,
    budget_reached,
    holder_of,
    needs,
    workspace_of,
)
from wingman_leads.web.approvals import DecidedBy
from wingman_leads.web.leads_api import _BY, _CHANNEL, _LOOKUP, Interest, LeadStageOut, _lookup

router = APIRouter(prefix=PREFIX)

_AUTH = {401: {"model": ErrorBody, "description": "Missing or wrong API key."}}


# ---------------------------------------------------------------- the brief


class BriefLead(BaseModel):
    id: int
    name: str
    phone: str | None = Field(description="The lead's number, when its id is one.")
    lost: bool = Field(description="Closed as lost (a call outcome of not interested).")


class BriefFacts(BaseModel):
    seen: list[str] = Field(description="What the lead has been told, as the Desk says it.")
    missing: list[str] = Field(description="What is still to tell before the next stage.")
    next_stage: str | None = Field(description="The next stage's name.")


class Quote(BaseModel):
    label: str
    quote: str = Field(description="The lead's own words.")


class Objection(BaseModel):
    kind: str | None
    quote: str = Field(description="The lead's own words.")


class Told(BaseModel):
    text: str
    delivered: bool


class OpeningOut(BaseModel):
    line: str | None = Field(
        description="A suggested first line for the call, written by Claude when asked; null "
        "until asked, or when it couldn't be written."
    )
    stale: bool = Field(description="The conversation has a newer message than the line's.")


class BriefOutcome(BaseModel):
    label: str
    reason: str
    source: str | None = Field(description="`your system` when recorded through the API.")
    at: str = Field(description="As the Desk shows it, in the business's time zone.")


class Brief(BaseModel):
    lead: BriefLead
    stage: LeadStageOut | None
    human: bool = Field(description="The lead is at a stage a person does (a call).")
    offering: str | None = Field(description="The offering's name.")
    interest: Interest | None
    facts: BriefFacts | None
    objections: list[Objection] = Field(description="Every objection, oldest first.")
    asked: list[Quote] = Field(description="The latest of each other signal, newest first.")
    told: list[Told] = Field(description="What was sent to the lead, oldest first.")
    their_words: list[str] = Field(description="The lead's own messages, oldest first.")
    opening: OpeningOut
    notes: str
    notes_updated_at: datetime | None
    outcomes: list[BriefOutcome] = Field(description="How the last calls went, newest first.")


class NotesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes: Annotated[str, StringConstraints(max_length=brief_page.MAX_NOTES)] = Field(
        description="Replaces the notes; empty clears them."
    )


@router.get(
    "/leads/{ref}/brief",
    dependencies=[needs("knowledge")],
    response_model=Brief,
    responses={**_AUTH, **_LOOKUP},
    summary="The call brief, as the Desk shows it",
    description="Everything quoted is the lead's own words or what was sent to them; the only "
    "model-written part is the opening line, written only when asked "
    "(`POST /api/leads/{ref}/brief/opening`).",
)
def get_brief(
    request: Request, ref: str, by: _BY = "wingman_id", channel: _CHANNEL = None
) -> Brief:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        return _brief(session, lead, holder_of(request).current, deps.clock())


@router.put(
    "/leads/{ref}/brief/notes",
    dependencies=[needs("knowledge")],
    response_model=Brief,
    responses={**_AUTH, **_LOOKUP},
    summary="Save the brief's notes",
)
def save_notes(
    request: Request,
    ref: str,
    body: NotesBody,
    by: _BY = "wingman_id",
    channel: _CHANNEL = None,
) -> Brief:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        row = opening.brief_row(session, lead.id, lead.workspace_id)
        row.notes = body.notes.strip()
        row.notes_updated_at = deps.clock()
        session.commit()
        return _brief(session, lead, holder_of(request).current, deps.clock())


@router.post(
    "/leads/{ref}/brief/opening",
    dependencies=[needs("knowledge")],
    response_model=Brief,
    responses={
        **_AUTH,
        **_LOOKUP,
        409: {
            "model": ErrorBody,
            "description": "`budget_reached`: this month's budget on the host's Claude key is "
            "spent, and there is no line for the conversation as it is.",
        },
    },
    summary="Ask for the suggested opening line",
    description="Claude writes it now, for the conversation as it is; a line already written "
    "for it is kept, and nothing is called. The call's Claude spend counts against your key.",
)
def suggest_opening(
    request: Request, ref: str, by: _BY = "wingman_id", channel: _CHANNEL = None
) -> Brief:
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        link = lead_offerings.current(session, lead.id, k, lead.workspace_id)
        try:
            opening.suggest(
                session,
                lead.id,
                lead.display_name,
                link.offering if link else None,
                k,
                deps.opener_for(lead.workspace_id),
                deps.clock(),
                api_key_id=request.state.api_key.id,
                workspace_id=lead.workspace_id,
            )
        except BudgetReached as exc:
            raise budget_reached(exc) from None
        session.commit()
        return _brief(session, lead, k, deps.clock())


# ---------------------------------------------------------------- replying with no draft


class LeadReplyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decided_by: DecidedBy
    text: str = Field(max_length=MAX_TEXT, description="The person's own reply.")

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("the reply can't be blank")
        return value


class LeadHandledBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decided_by: DecidedBy


class LeadClosed(BaseModel):
    lead_id: int
    action: Literal["reply", "handled-outside"]


@router.post(
    "/leads/{ref}/reply",
    response_model=LeadClosed,
    responses={
        **_AUTH,
        **_LOOKUP,
        409: {
            "model": ErrorBody,
            "description": "`window_closed`: the lead's last message is over 24 hours old.",
        },
        502: {
            "model": ErrorBody,
            "description": "`send_failed`, or `send_unclear` when it may have gone out.",
        },
    },
    summary="Reply to a lead in a person's own words",
    description="As the Desk's reply box: sent as the owner, whether or not a draft is "
    "waiting. A waiting draft becomes `replied_by_owner`; one not yet written is cancelled. "
    "To answer a given draft, `POST /api/drafts/{draft_id}/reply` also checks it is still "
    "waiting.",
)
def reply_to_lead(
    request: Request,
    ref: str,
    body: LeadReplyBody,
    by: _BY = "wingman_id",
    channel: _CHANNEL = None,
) -> LeadClosed:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        try:
            actions.reply_myself(
                session,
                lead.id,
                body.text.strip(),
                core=deps.core_for(lead.workspace_id),
                now=deps.clock(),
                decided_by=body.decided_by,
            )
        except WindowClosed:
            raise ApiError(
                409,
                "window_closed",
                "The lead's last message is more than 24 hours old, so WhatsApp allows no free "
                "text.",
            ) from None
        except ChannelError as error:
            raise ApiError(
                502,
                "send_unclear" if error.reason in UNKNOWN_OUTCOMES else "send_failed",
                str(error),
                extra={"reason": error.reason},
            ) from None
        return LeadClosed(lead_id=lead.id, action="reply")


@router.post(
    "/leads/{ref}/handled-outside",
    response_model=LeadClosed,
    responses={**_AUTH, **_LOOKUP},
    summary="Mark a lead handled outside the chat",
    description="As the Desk's button: nothing is sent; a waiting draft becomes "
    '`handled_outside`, one not yet written is cancelled, and a late "not delivered" won\'t '
    "reopen the lead.",
)
def lead_handled_outside(
    request: Request,
    ref: str,
    body: LeadHandledBody,
    by: _BY = "wingman_id",
    channel: _CHANNEL = None,
) -> LeadClosed:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        actions.handled_outside(
            session,
            lead.id,
            now=deps.clock(),
            decided_by=body.decided_by,
            workspace_id=lead.workspace_id,
        )
        return LeadClosed(lead_id=lead.id, action="handled-outside")


def _brief(session: Session, lead: Lead, k: Knowledge, now: datetime) -> Brief:
    c = brief_page._context(session, lead, k, now)
    updated = session.scalar(
        for_workspace(select(LeadBrief.notes_updated_at), LeadBrief, lead.workspace_id).where(
            LeadBrief.lead_id == lead.id
        )
    )
    return Brief(
        lead=BriefLead(**c["lead"]),
        stage=LeadStageOut(**c["stage"]) if c["stage"] else None,
        human=c["human"],
        offering=c["offering"],
        interest=Interest(
            level=lead.interest,
            reasons=c["interest"]["reasons"],
            rules_version=lead.interest_rules_version,
            checked_at=lead.interest_checked_at,
        )
        if c["interest"]
        else None,
        facts=BriefFacts(
            seen=c["facts"]["seen"], missing=c["facts"]["missing"], next_stage=c["facts"]["next"]
        )
        if c["facts"]
        else None,
        objections=[Objection(**o) for o in c["objections"]],
        asked=[Quote(**a) for a in c["asked"]],
        told=[Told(**t) for t in c["told"]],
        their_words=c["their_words"],
        opening=OpeningOut(line=c["opening"].line, stale=c["opening"].stale),
        notes=c["notes"],
        notes_updated_at=updated,
        outcomes=[BriefOutcome(**o) for o in c["outcomes"]],
    )


# ---------------------------------------------------------------- template proposals


class ValueOut(BaseModel):
    key: str = Field(description="`<part> <variable>`, e.g. `body 1`: the key for `values`.")
    label: str = Field(description="What it is, as the Desk labels it.")
    value: str = Field(description="Empty when Wingman has no value for it.")


class Proposal(BaseModel):
    id: int
    stage: str = Field(description="The stage's id on path.yaml.")
    stage_name: str
    template: str
    language: str | None
    text: str = Field(description="The template filled in, as the lead will read it.")
    values: list[ValueOut]
    missing: list[str] = Field(description="Values still blank: it can't be sent without them.")
    blocked_on: list[str] = Field(
        description="Facts the lead hasn't seen yet, for a stage that asks for money. Automatic "
        "sending waits for them; a person may send anyway, as on the Desk."
    )
    error: str | None = Field(description="Why the last try to send it failed.")
    created_at: datetime


class ProposalList(BaseModel):
    proposals: list[Proposal] = Field(description="Waiting for a person, newest first.")


def _person(value: str) -> str:
    # "auto" marks Wingman's own automatic sends, which the stage's readiness counts apart.
    if value.lower() == "auto":
        raise ValueError("`auto` is kept for Wingman's automatic sends; name the person")
    return value


class ProposalSendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decided_by: DecidedBy
    values: dict[str, Annotated[str, StringConstraints(max_length=template_sends.MAX_VALUE)]] | (
        None
    ) = Field(
        None,
        description="Changed values by key (see `values[].key`); left out, it goes as proposed. "
        "Keys you leave out keep the proposed value.",
    )

    @field_validator("decided_by")
    @classmethod
    def _a_person(cls, value: str) -> str:
        return _person(value)


class ProposalDismissBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decided_by: DecidedBy

    @field_validator("decided_by")
    @classmethod
    def _a_person(cls, value: str) -> str:
        return _person(value)


class ProposalResult(BaseModel):
    id: int
    status: str = Field(
        description="`sent`, `sent_edited` or `dismissed`; `superseded` when a newer proposal "
        "or a hand send replaced it."
    )
    decided_by: str | None
    decided_at: datetime | None
    message_id: int | None = Field(description="The message sent, for a sent proposal.")


_PROPOSAL = {
    404: {"model": ErrorBody, "description": "`lead_not_found` or `proposal_not_found`."},
    409: {
        "model": ErrorBody,
        "description": "`ambiguous_lead`, or `already_decided` (`error.proposal` has its state).",
    },
}


@router.get(
    "/leads/{ref}/templates/proposals",
    dependencies=[needs("knowledge")],
    response_model=ProposalList,
    responses={**_AUTH, **_LOOKUP},
    summary="Template sends a stage proposes, waiting for a person",
)
def list_proposals(
    request: Request, ref: str, by: _BY = "wingman_id", channel: _CHANNEL = None
) -> ProposalList:
    deps = request.app.state.deps
    k = holder_of(request).current
    with deps.session_factory() as session:
        lead = _lookup(session, workspace_of(request), ref, by, channel)
        rows = session.scalars(
            for_workspace(select(TemplateSend), TemplateSend, lead.workspace_id)
            .where(
                TemplateSend.lead_id == lead.id,
                TemplateSend.status == "pending",
                TemplateSend.source == "stage",
            )
            .order_by(TemplateSend.id.desc())
        )
        shown = [_proposal(session, lead, row, k) for row in rows]
    return ProposalList(proposals=[p for p in shown if p is not None])


@router.post(
    "/leads/{ref}/templates/proposals/{proposal_id}/send",
    dependencies=[needs("knowledge")],
    response_model=ProposalResult,
    responses={
        **_AUTH,
        **_LOOKUP,
        **_PROPOSAL,
        422: {
            "model": ErrorBody,
            "description": "`cant_send`: a value is blank, the template is no longer approved, "
            "or the lead's own system sends its templates. Still waiting.",
        },
        502: {
            "model": ErrorBody,
            "description": "`send_failed`: the channel didn't send; `send_unclear`: it may "
            "have (`error.reason` says which). Either way the proposal is still waiting, with "
            "the error; after `send_unclear`, check with the lead before sending again.",
        },
    },
    summary="Send a proposed template, as proposed or with changed values",
    description="As the Desk's Send: the lead is locked, so two sends at once send once. It "
    "counts towards the stage's automatic-sending readiness like a Desk send (`sent` when "
    "unchanged, `sent_edited` when not).",
)
def send_proposal(
    request: Request,
    ref: str,
    proposal_id: int,
    body: ProposalSendBody,
    by: _BY = "wingman_id",
    channel: _CHANNEL = None,
) -> ProposalResult:
    return _act(request, ref, by, channel, proposal_id, "send", body.values, body.decided_by)


@router.post(
    "/leads/{ref}/templates/proposals/{proposal_id}/dismiss",
    dependencies=[needs("knowledge")],
    response_model=ProposalResult,
    responses={**_AUTH, **_LOOKUP, **_PROPOSAL},
    summary="Dismiss a proposed template",
)
def dismiss_proposal(
    request: Request,
    ref: str,
    proposal_id: int,
    body: ProposalDismissBody,
    by: _BY = "wingman_id",
    channel: _CHANNEL = None,
) -> ProposalResult:
    return _act(request, ref, by, channel, proposal_id, "dismiss", None, body.decided_by)


def _act(
    request: Request,
    ref: str,
    by: str,
    channel: str | None,
    proposal_id: int,
    action: str,
    changes: dict[str, str] | None,
    decided_by: str,
) -> ProposalResult:
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead_id = _lookup(session, workspace_of(request), ref, by, channel).id
        session.rollback()  # the lookup's read ends before the lead is locked
        try:
            acted = template_sends.act_on_proposal(
                session,
                deps.core_for(workspace_of(request)),
                holder_of(request).current,
                lead_id,
                proposal_id,
                action,
                None,
                by=decided_by,
                now=deps.clock(),
                changes=(changes or {}) if action == "send" else None,
                workspace_id=workspace_of(request),
            )
        except template_sends.CantSend as error:
            raise ApiError(422, "cant_send", str(error)) from None
        except ChannelError as error:
            # As the draft API answers: the channel's own sentence, and its reason.
            raise ApiError(
                502,
                "send_unclear" if error.reason in UNKNOWN_OUTCOMES else "send_failed",
                str(error),
                extra={"reason": error.reason},
            ) from None
        if acted is None:
            raise ApiError(404, "proposal_not_found", "This lead has no such proposal.")
        row, done = acted
        result = _result(row)
    if not done:
        raise ApiError(
            409,
            "already_decided",
            "This proposal was already sent, dismissed or replaced.",
            extra={"proposal": result.model_dump(mode="json")},
        )
    return result


def _result(row: TemplateSend) -> ProposalResult:
    return ProposalResult(
        id=row.id,
        status=row.status,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        message_id=row.message_id,
    )


def _proposal(session: Session, lead: Lead, row: TemplateSend, k: Knowledge) -> Proposal | None:
    """As the Desk shows it (`dashboard._proposal`); None for one the path no longer has."""
    template = template_sends.pick(k, row.template)
    stage = next((s for s in k.path.stages if s.id == row.stage), None) if k.path else None
    if template is None or stage is None or template_sends.stale(row, k):
        return None
    values = template_sends.fresh(session, row, lead, template, k)
    return Proposal(
        id=row.id,
        stage=stage.id,
        stage_name=stage.name,
        template=template.name,
        language=template.language,
        text=template_sends.render(template, values),
        values=[
            ValueOut(key=f.key, label=f.label, value=f.value)
            for f in template_sends.fields(template, values)
        ],
        missing=template_sends.missing(template, values),
        blocked_on=lead_facts.labels(template_sends.blocked_on(session, lead, stage, k)),
        error=row.send_error,
        created_at=row.created_at,
    )
