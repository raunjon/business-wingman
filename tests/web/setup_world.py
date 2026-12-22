"""A knowledge folder as the setup agent finds it on a first run, and EventCo's proposal for it."""

import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from world import EVENTCO

from wingman_leads.db.models import SetupProposal
from wingman_leads.knowledge.loader import load_templates, read_folder
from wingman_leads.knowledge.templates_refresh import to_yaml
from wingman_leads.setup_agent.proposal import Proposal, build


def unlabelled_folder(tmp_path: Path) -> Path:
    """EventCo with every purpose and source cleared and no path.yaml."""
    folder = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, folder)
    templates = load_templates((folder / "templates.yaml").read_bytes())
    for t in templates:
        t.purpose = None
        for v in t.variables:
            v.source = None
    (folder / "templates.yaml").write_bytes(to_yaml(templates))
    (folder / "path.yaml").unlink()
    return folder


def _var(part, key, source):
    return {"part": part, "key": key, "source": source}


TEMPLATES = [
    {
        "name": "event_welcome",
        "language": "en",
        "purpose": "welcome",
        "reason": "Greets a new lead and names the next evening.",
        "variables": [
            _var("body", "1", "lead.name"),
            _var("body", "2", "offering.name"),
            _var("body", "3", "offering.date"),
        ],
    },
    {
        "name": "event_payment_link",
        "language": "en",
        "purpose": "payment_link",
        "reason": "Sends the booking link with the price.",
        "variables": [
            _var("body", "1", "lead.name"),
            _var("body", "2", "offering.name"),
            _var("body", "3", "offering.payment_link"),
            _var("body", "4", "offering.price"),
        ],
    },
    {
        "name": "ticket_confirmation",
        "language": "en",
        "purpose": "confirmation",
        "reason": "Confirms the ticket after payment.",
        "variables": [
            _var("header", "1", "offering.name"),
            _var("body", "1", "lead.name"),
            _var("body", "2", "offering.date"),
            _var("body", "3", "offering.time"),
            _var("body", "4", "offering.location"),
            _var("button 1", "1", "given"),
        ],
    },
    {
        "name": "event_reminder",
        "language": "en",
        "purpose": "reminder",
        "reason": "Reminds a booked guest the day before.",
        "variables": [
            _var("body", "1", "offering.location"),
            _var("body", "2", "lead.name"),
            _var("body", "3", "offering.time"),
        ],
    },
]


def _stage(sid, name, kind, when, template=None, facts=()):
    return {
        "id": sid,
        "name": name,
        "kind": kind,
        "when": when,
        "template": template,
        "required_facts": list(facts),
        "reason": f"{name} fits the business.",
    }


PATH = {
    "ending": "close",
    "confirmation_template": "ticket_confirmation",
    "events": [],
    "reason": "Guests book after a short call, then pay by link.",
    "stages": [
        _stage(
            "welcome",
            "Welcome",
            "assistant",
            {"event": "first_message", "signals": []},
            "event_welcome",
            ["offering.name", "offering.date"],
        ),
        _stage("call", "Call", "human", {"event": None, "signals": ["ready_to_book"]}),
        _stage(
            "payment",
            "Payment link",
            "assistant",
            {"event": "outcome_positive", "signals": []},
            "event_payment_link",
            ["offering.price", "offering.payment_link"],
        ),
        _stage(
            "ticket",
            "Ticket",
            "assistant",
            {"event": "payment_received", "signals": []},
            "ticket_confirmation",
        ),
    ],
}

PROPOSAL = {"summary": "EventCo closes on a call.", "templates": TEMPLATES, "path": PATH}


def save_proposal(world, folder: Path, raw: dict = PROPOSAL, *, error: str | None = None) -> int:
    """Build `raw` against the folder as it is now and keep it as a proposal, like a run would."""
    built = build(Proposal.model_validate(raw), read_folder(folder))
    row = SetupProposal(
        created_at=datetime(2026, 12, 22, 10, 0, tzinfo=UTC),
        model="claude-haiku-5-5",
        effort="medium",
        prompt_version="setup-v1",
        summary="" if error else raw["summary"],
        files={} if error else built.files,
        diffs={} if error else built.diffs,
        reasons=[] if error else built.reasons,
        gaps=[] if error else built.gaps,
        problems=[] if error else built.problems,
        attempts=1,
        error=error,
        cost_usd=0.0123,
    )
    with world.factory() as session:
        session.add(row)
        session.commit()
        return row.id


def tool_use(name, tool_input, call_id):
    return SimpleNamespace(type="tool_use", id=call_id, name=name, input=tool_input)


def response(*blocks, stop_reason="tool_use"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=None,
        content=list(blocks),
        model="claude-haiku-5-5",
        usage=SimpleNamespace(
            input_tokens=1000,
            output_tokens=500,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


class StubClient:
    """Stands in for ``anthropic.Anthropic``: replays queued responses."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self.replies.pop(0)
