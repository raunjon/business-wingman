"""Rows of another workspace, written straight to the database, change nothing Wingman shows or
does (BW-119): every page, list, count and lookup is still the default workspace's."""

from datetime import timedelta
from difflib import ndiff

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from world import World, result

from wingman_leads.core import api_keys, live
from wingman_leads.db.models import (
    ApiCall,
    ApiKey,
    CategorySetting,
    ClaudeCall,
    DeliveryReport,
    Draft,
    DraftingSetting,
    Event,
    IntegrationSetting,
    KnowledgeDraft,
    KnowledgePull,
    KnowledgeVersion,
    Lead,
    LeadBrief,
    LeadConversion,
    LeadEvent,
    LeadOffering,
    LeadOutcome,
    LeadSignal,
    Message,
    ReplyWaitSetting,
    SentOfferings,
    SettingsChange,
    SetupProposal,
    StageSetting,
    TemplateDraft,
    TemplateSend,
)

KEY = "wk_test_0123456789abcdef0123456789abcdef"
OTHER_KEY = "wm_live_the-other-workspaces-key-0123456789"
AUTH = {"Authorization": f"Bearer {KEY}"}
OTHER = 2
MARK = "Otherco"
PAGES = ["/", "/leads", "/overview", "/settings", "/setup", "/knowledge", "/knowledge/versions"]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    w.login()
    w.inbound()
    w.draft(result())
    return w


def add_other_workspace(world, workspace_id: int = OTHER) -> dict[str, int]:
    """One of everything, in workspace 2, that would show if a query weren't scoped. The lead has
    the same number and message id as the default workspace's. Returns the ids to look up."""
    now = world.clock()
    early = now - timedelta(minutes=10)

    def add(session, model, /, **fields):
        row = model(workspace_id=workspace_id, **fields)
        session.add(row)
        session.flush()
        return row

    # A plain session: Wingman's own also writes the default workspace's events for new rows.
    with sessionmaker(world.engine)() as session:
        lead = add(
            session,
            Lead,
            channel="simulator",
            external_id="lead-1",
            display_name=MARK,
            last_inbound_at=early,
            draft_due_at=early,
            stage_due=True,
            interest="warm",
            created_at=early,
        )
        message = add(
            session,
            Message,
            lead_id=lead.id,
            channel="simulator",
            external_id="lead-1-m1",
            direction="in",
            kind="text",
            body=f"{MARK} asks",
            sender="lead",
            created_at=early,
        )
        reply = add(
            session,
            Message,
            lead_id=lead.id,
            channel="simulator",
            external_id="out-1",
            direction="out",
            kind="text",
            body=f"{MARK} answers",
            sender="owner",
            delivery_status="failed",
            created_at=early,
        )
        draft = add(
            session,
            Draft,
            lead_id=lead.id,
            categories=["price"],
            reply=MARK,
            model="claude-haiku-5-5",
            prompt_version="p1",
            knowledge_version="k1",
            covers_up_to_message_id=message.id,
            created_at=early,
        )
        for status in ("dead", "pending"):
            event = add(
                session,
                Event,
                event_id=f"other-{status}",
                type="draft.created",
                payload={"name": MARK},
                status=status,
                last_error=MARK,
                created_at=early,
            )
        version = add(
            session,
            KnowledgeVersion,
            version=MARK,
            how="save",
            changed=["faqs.yaml"],
            files={"faqs.yaml": MARK},
            went_live_at=now,
        )
        key = add(
            session,
            ApiKey,
            name=MARK,
            source="dashboard",
            secret_hash=api_keys.hash_secret(OTHER_KEY),
            hint=MARK,
            created_at=now,
        )
        add(
            session,
            ApiCall,
            api_key_id=key.id,
            method="GET",
            route=f"/api/{MARK}",
            status=500,
            duration_ms=1,
            at=now - timedelta(days=200),
            day=now.date(),
        )
        add(
            session,
            ClaudeCall,
            api_key_id=key.id,
            kind="draft",
            model="claude-haiku-5-5",
            cost_usd=99.0,
            at=now,
            day=now.date(),
        )
        proposal = add(
            session,
            SetupProposal,
            model="claude-opus-5-5",
            effort="low",
            prompt_version="s1",
            summary=MARK,
            files={},
            diffs={},
            reasons=[],
            gaps=[],
            problems=[],
        )
        template_draft = add(session, TemplateDraft, purpose="welcome", note=MARK, error=MARK)
        template_send = add(
            session,
            TemplateSend,
            lead_id=lead.id,
            template="welcome",
            language="en",
            source="stage",
            stage="welcome",
            status="pending",
            external_id="send-1",
        )
        add(session, LeadOffering, lead_id=lead.id, offering_id="ev1", how="owner")
        add(session, LeadBrief, lead_id=lead.id, notes=MARK)
        add(
            session,
            LeadSignal,
            lead_id=lead.id,
            type="interested",
            strength="clear",
            quote=MARK,
            message_id=message.id,
        )
        add(
            session,
            LeadOutcome,
            lead_id=lead.id,
            outcome="converted",
            source="api",
            external_id="o-1",
        )
        add(
            session,
            LeadEvent,
            lead_id=lead.id,
            external_id="e-1",
            event="payment_received",
            occurred_at=early,
        )
        add(session, LeadConversion, lead_id=lead.id, how="desk", converted_at=early)
        add(session, CategorySetting, category_id="price", mode="auto")
        add(session, StageSetting, stage_id="welcome", mode="auto", changed_at=now)
        add(session, DraftingSetting, model="claude-opus-5-5", effort="high")
        add(session, ReplyWaitSetting, seconds=222)
        add(
            session,
            IntegrationSetting,
            relay_send_url="https://otherco.example/send",
            relay_secret="s" * 40,
            events_url="https://otherco.example/events",
            events_secret="s" * 40,
            updated_by=MARK,
        )
        add(session, SentOfferings, body="[]")
        add(
            session,
            SettingsChange,
            setting="reply_wait",
            before={},
            after={"seconds": 222},
            by=MARK,
        )
        add(
            session,
            DeliveryReport,
            channel="simulator",
            external_message_id="unknown",
            status="read",
            at=early,
            received_at=now - timedelta(days=30),
        )
        add(
            session,
            KnowledgeDraft,
            branch=MARK,
            base_commit="a",
            head_commit="b",
            files={},
            bases={},
            changed=[],
            problems=[],
            conflicts=[],
            state="open",
        )
        add(session, KnowledgePull, kind="draft", branch=MARK, title=MARK, state="open", number=7)
        session.commit()
        return {
            "lead": lead.id,
            "message": message.id,
            "reply": reply.id,
            "draft": draft.id,
            "event": event.id,
            "version": version.id,
            "key": key.id,
            "proposal": proposal.id,
            "template_draft": template_draft.id,
            "template_send": template_send.id,
        }


def api_lists(world) -> list[str]:
    """Every API GET that needs nothing in its path."""
    paths = world.client.app.openapi()["paths"]
    found = [
        p for p, ways in paths.items() if p.startswith("/api/") and "get" in ways and "{" not in p
    ]
    assert {"/api/leads", "/api/drafts", "/api/metrics/overview", "/api/settings"} <= set(found)
    return found


def read_all(world) -> dict[str, str]:
    shown = {path: world.client.get(path) for path in PAGES}
    shown |= {path: world.client.get(path, headers=AUTH) for path in api_lists(world)}
    return {path: f"{r.status_code} {r.text}" for path, r in shown.items()}


def test_every_page_and_list_shows_only_the_default_workspace(world):
    read_all(world)  # the first reads mark the chat seen
    before = read_all(world)
    with world.factory() as session:
        cursor = live.cursor(session)
    assert sum(text.startswith("200") for text in before.values()) > len(PAGES) + 5

    add_other_workspace(world)
    after = read_all(world)

    marked = [
        (path, line)
        for path, text in after.items()
        for line in text.splitlines()
        if MARK.lower() in line.lower()
    ]
    assert marked == []
    # The usage lists count the calls this test makes with the key from .env.
    changed = [
        (path, line)
        for path in before
        if "usage" not in path
        for line in ndiff(before[path].splitlines(), after[path].splitlines())
        if line[0] in "+-" and "<td>from .env</td>" not in line
    ]
    assert changed == []
    with world.factory() as session:
        assert live.cursor(session) == cursor


def test_a_row_of_another_workspace_is_not_found_by_its_id(world):
    ids = add_other_workspace(world)
    client = world.client

    for path in (
        f"/api/leads/{ids['lead']}",
        f"/api/leads/{ids['lead']}/messages",
        f"/api/leads/{ids['lead']}/brief",
        f"/api/drafts/{ids['draft']}",
        f"/api/knowledge/versions/{ids['version']}",
        f"/api/setup/proposals/{ids['proposal']}",
        f"/api/setup/template-drafts/{ids['template_draft']}",
    ):
        assert client.get(path, headers=AUTH).status_code == 404, path
    for path in (
        f"/leads/{ids['lead']}",
        f"/leads/{ids['lead']}/brief",
        f"/knowledge/versions/{ids['version']}",
        f"/setup/drafts/{ids['template_draft']}",
    ):
        assert client.get(path).status_code == 404, path
    r = client.post(f"/api/drafts/{ids['draft']}/send", headers=AUTH, json={"decided_by": "Mira"})
    assert r.status_code == 404
    assert [m.id for m in world.outbound()] == [ids["reply"]]


def test_the_same_number_is_still_the_default_workspaces_lead(world):
    add_other_workspace(world)

    lead_id = world.inbound("And the workshop?", n=2)

    with world.factory() as session:
        lead = session.get(Lead, lead_id)
        assert (lead.workspace_id, lead.display_name) == (1, "Asha")
        newest = session.scalars(select(Message).order_by(Message.id.desc())).first()
        assert (newest.workspace_id, newest.lead_id) == (1, lead_id)


def test_another_workspaces_key_is_not_the_default_ones_to_revoke(world):
    ids = add_other_workspace(world)

    assert world.client.post(f"/settings/api-keys/{ids['key']}/revoke").status_code == 404
    with world.factory() as session:
        assert api_keys.revoke(session, 1, ids["key"], world.clock()) is None
        assert api_keys.find(session, OTHER_KEY).workspace_id == OTHER


def test_the_worker_leaves_another_workspaces_rows_alone(world):
    ids = add_other_workspace(world)

    assert world.worker_pass() == []

    with world.factory() as session:
        lead = session.get(Lead, ids["lead"])
        assert lead.draft_due_at is not None and lead.stage_due and lead.stage is None
        assert session.get(Draft, ids["draft"]).status == "pending"
        assert len(session.scalars(select(ApiCall).where(ApiCall.workspace_id == OTHER)).all()) == 1
        assert len(session.scalars(select(DeliveryReport)).all()) == 1
        # The rows it did write are the default workspace's.
        written = session.scalars(select(Event).where(Event.event_id.not_like("other-%"))).all()
        assert written and {e.workspace_id for e in written} == {1}
