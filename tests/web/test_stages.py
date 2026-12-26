"""Moving leads along the path (BW-78): a lead enters a stage of path.yaml when its signals or an
event say so, only ever forward; each move is kept, sent as `lead.stage_changed` and shown on
the Desk and the Leads page. EventCo's path: welcome (first message), engaged (price, venue or
who comes), call (ready to book; a person), payment (the call went well), ticket (paid)."""

import shutil
from datetime import timedelta
from html import unescape

import pytest
import yaml
from sqlalchemy import select
from world import EVENTCO, START, World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.core import stages
from wingman_leads.db.models import Event, Lead, LeadEvent, LeadStage
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import file_version

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
PHONE = "919812345678"


@pytest.fixture
def folder(tmp_path):
    """EventCo's knowledge with more stages to reach: its own `ticket_issued` event after the
    ticket, a follow-up on the welcome template going out, and a stage for cancellations."""
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    path = yaml.safe_load((copy / "path.yaml").read_text())
    path["events"] = ["ticket_issued"]
    path["stages"].insert(
        1,
        {
            "id": "followup",
            "name": "Follow up",
            "kind": "assistant",
            "when": {"event": "template_sent"},
        },
    )
    path["stages"] += [
        {
            "id": "issued",
            "name": "Ticket issued",
            "kind": "assistant",
            "when": {"event": "ticket_issued"},
        },
        {"id": "lost", "name": "Cancelled", "kind": "human", "when": {"event": "cancelled"}},
    ]
    (copy / "path.yaml").write_text(yaml.safe_dump(path, sort_keys=False))
    return copy


@pytest.fixture
def world(tmp_path, folder):
    w = World(tmp_path, events=True, api_key=KEY, holder=KnowledgeHolder(folder))
    w.login()
    yield w
    w.engine.dispose()


def signal(type="ready_to_book", quote="how do I pay"):
    return Signal(type=type, strength="clear", kind=None, quote=quote)


def lead_row(world, lead_id: int) -> Lead:
    with world.factory() as session:
        return session.get(Lead, lead_id)


def moves(world, lead_id: int | None = None) -> list[str]:
    with world.factory() as session:
        query = select(LeadStage).order_by(LeadStage.id)
        if lead_id is not None:
            query = query.where(LeadStage.lead_id == lead_id)
        return [m.stage for m in session.scalars(query)]


def stage_events(world) -> list[dict]:
    with world.factory() as session:
        return [
            e.payload["data"]
            for e in session.scalars(
                select(Event).where(Event.type == "lead.stage_changed").order_by(Event.id)
            )
        ]


def relay_lead(world, phone: str = PHONE) -> int:
    r = world.client.post(
        "/api/messages/inbound",
        json={
            "external_lead_id": phone,
            "external_message_id": f"wamid.{phone}",
            "body": "Is Saturday still on?",
        },
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()["lead_id"]


def lead_event(world, event: str, n: int, at=None, phone: str = PHONE):
    r = world.client.post(
        "/api/leads/events",
        json={
            "external_lead_id": phone,
            "external_event_id": f"ev-{n}",
            "event": event,
            "occurred_at": (at or world.clock()).isoformat(),
        },
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- moving in


def test_the_first_message_puts_a_lead_on_the_path(world):
    lead_id = world.inbound("Hi")
    world.worker_pass()

    lead = lead_row(world, lead_id)
    assert (lead.stage, lead.stage_reason) == ("welcome", "First message")
    assert lead.stage_entered_at == START
    assert not lead.stage_due
    [event] = stage_events(world)
    assert event["stage"]["id"] == "welcome"
    assert event["previous"] is None


def test_signals_move_a_lead_in(world):
    lead_id = world.inbound("How much is it?")
    world.draft(result(signals=[signal("asked_price", "how much is it")]))
    assert lead_row(world, lead_id).stage == "engaged"

    world.inbound("Ok how do I pay?", n=2)
    world.draft(result(signals=[signal()]))

    lead = lead_row(world, lead_id)
    assert lead.stage == "call"
    assert lead.stage_reason == "Signal ready_to_book: “how do I pay”"
    assert moves(world) == ["welcome", "engaged", "call"]
    assert [e["previous"] for e in stage_events(world)][1:] == [
        {"id": "welcome"},
        {"id": "engaged"},
    ]


def test_template_sent_moves_on_when_the_stage_befores_template_went_out(world):
    lead_id = relay_lead(world)
    world.worker_pass()
    assert lead_row(world, lead_id).stage == "welcome"

    r = world.client.post(
        "/api/messages/outbound",
        json={
            "external_lead_id": PHONE,
            "external_message_id": "wamid.out-1",
            "text": "Welcome to EventCo!",
            "template": "event_welcome",
        },
        headers=AUTH,
    )
    assert r.status_code == 200
    world.worker_pass()

    lead = lead_row(world, lead_id)
    assert lead.stage == "followup"
    assert lead.stage_reason == "Sent template event_welcome"


def test_another_template_moves_nothing(world):
    lead_id = relay_lead(world)
    world.client.post(
        "/api/messages/outbound",
        json={
            "external_lead_id": PHONE,
            "external_message_id": "wamid.out-1",
            "text": "Here's the link",
            "template": "event_payment_link",
        },
        headers=AUTH,
    )
    world.worker_pass()

    assert lead_row(world, lead_id).stage == "welcome"


def test_outcome_positive_moves_a_lead_on_from_its_call(world):
    lead_id = world.inbound("Ok how do I pay?")
    world.draft(result(signals=[signal()]))
    assert lead_row(world, lead_id).stage == "call"
    # The call's outcome is recorded by BW-80; here, stored as that ticket will.
    with world.factory() as session:
        session.add(
            LeadEvent(
                lead_id=lead_id,
                external_id="outcome-1",
                event="outcome_positive",
                occurred_at=world.clock(),
            )
        )
        session.commit()
    world.worker_pass()

    assert lead_row(world, lead_id).stage == "payment"


def test_payment_and_cancellation_from_the_businesss_system(world):
    paid = relay_lead(world)
    lead_event(world, "payment_received", 1)
    cancelled = relay_lead(world, "919800000002")
    lead_event(world, "cancelled", 2, phone="919800000002")
    world.worker_pass()

    # Paying skips the stages in between.
    assert moves(world, paid) == ["welcome", "ticket"]
    assert lead_row(world, paid).stage_reason == "Event payment_received, from your system"
    assert lead_row(world, cancelled).stage == "lost"


def test_a_custom_event_from_the_api_moves_the_lead(world):
    lead_id = relay_lead(world)
    lead_event(world, "payment_received", 1)
    lead_event(world, "ticket_issued", 2)
    world.worker_pass()

    assert lead_row(world, lead_id).stage == "issued"


def test_a_repeated_event_moves_nothing_twice(world):
    lead_id = relay_lead(world)
    world.worker_pass()
    lead_event(world, "payment_received", 1)
    world.worker_pass()
    assert lead_event(world, "payment_received", 1)["duplicate"]
    world.worker_pass()

    assert moves(world, lead_id) == ["welcome", "ticket"]
    assert [e["stage"]["id"] for e in stage_events(world)] == ["welcome", "ticket"]


def test_events_apply_in_the_order_they_happened(world):
    lead_id = relay_lead(world)
    # Sent in the wrong order: the ticket was issued after the payment.
    lead_event(world, "ticket_issued", 2, at=START + timedelta(minutes=10))
    lead_event(world, "payment_received", 1, at=START + timedelta(minutes=5))
    world.worker_pass()

    assert moves(world, lead_id) == ["welcome", "ticket", "issued"]
    with world.factory() as session:
        entered = [m.entered_at for m in session.scalars(select(LeadStage).order_by(LeadStage.id))]
    assert entered == [START, START + timedelta(minutes=5), START + timedelta(minutes=10)]


def test_a_lead_never_moves_back(world):
    lead_id = world.inbound("Hi")
    world.client.post(f"/leads/{lead_id}/events", data={"event": "payment_received"})
    assert lead_row(world, lead_id).stage == "ticket"

    # A later question about the price is no reason to go back to "engaged".
    world.inbound("How much was it again?", n=2)
    world.draft(result(signals=[signal("asked_price", "how much was it")]))

    assert lead_row(world, lead_id).stage == "ticket"
    assert moves(world, lead_id) == ["welcome", "ticket"]


def test_relay_leads_move_and_send_the_event(world):
    lead_id = relay_lead(world)
    world.worker_pass()

    assert lead_row(world, lead_id).channel == "relay"
    assert lead_row(world, lead_id).stage == "welcome"
    with world.factory() as session:
        [event] = session.scalars(select(Event).where(Event.type == "lead.stage_changed"))
        assert event.payload["lead"]["channel"] == "relay"


# ---------------------------------------------------------------- the Desk


def test_mark_paid_moves_the_lead_at_once(world):
    lead_id = world.inbound("Hi")
    world.worker_pass()

    r = world.client.post(f"/leads/{lead_id}/events", data={"event": "payment_received"})

    assert r.status_code == 303
    assert lead_row(world, lead_id).stage == "ticket"
    assert lead_row(world, lead_id).stage_reason == "Event payment_received, from the Desk"
    with world.factory() as session:
        [row] = session.scalars(select(LeadEvent))
        assert row.external_id.startswith(stages.DESK_PREFIX)
    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    assert "Payment received (on the Desk)" in page
    assert "<strong>Ticket</strong>" in page


def test_cancelled_on_the_desk_and_unknown_events_refused(world):
    lead_id = world.inbound("Hi")
    world.client.post(f"/leads/{lead_id}/events", data={"event": "cancelled"})
    assert lead_row(world, lead_id).stage == "lost"

    assert (
        world.client.post(f"/leads/{lead_id}/events", data={"event": "ticket_issued"}).status_code
        == 422
    )
    assert world.client.post("/leads/999/events", data={"event": "cancelled"}).status_code == 404


def test_the_desk_shows_the_stage_and_why(world):
    lead_id = world.inbound("How much is it?")
    world.draft(result(signals=[signal("asked_price", "how much is it")]))

    page = unescape(world.client.get(f"/leads/{lead_id}").text)

    section = page[page.index('id="lead-stage"') :]
    section = section[: section.index("</section>")]
    assert "<strong>Answer questions</strong>" in section
    assert "Step 3 of 8" in section
    assert "Signal asked_price: “how much is it”" in section
    assert "Mark paid" in section


# ---------------------------------------------------------------- path edits


def test_a_path_edit_keeps_leads_where_they_are(world, folder):
    lead_id = world.inbound("How much is it?")
    world.draft(result(signals=[signal("asked_price", "how much is it")]))
    assert lead_row(world, lead_id).stage == "engaged"

    path = yaml.safe_load((folder / "path.yaml").read_text())
    path["stages"] = [s for s in path["stages"] if s["id"] != "engaged"]
    opened = file_version((folder / "path.yaml").read_bytes())
    saved = world.holder.save("path.yaml", yaml.safe_dump(path, sort_keys=False).encode(), opened)
    assert saved.ok, saved
    world.worker_pass()

    assert lead_row(world, lead_id).stage == "engaged"
    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    assert "(no longer in the path)" in page
    assert "(removed)" in world.client.get("/leads").text

    # Something new moves it on again.
    world.inbound("Ok how do I pay?", n=2)
    world.draft(result(signals=[signal()]))
    assert lead_row(world, lead_id).stage == "call"


# ---------------------------------------------------------------- the lead list


def test_the_call_list_and_the_stage_filter(world):
    calling = world.inbound("Ok how do I pay?", lead="a", name="Asha")
    world.draft(result(signals=[signal()]))
    asking = world.inbound("How much?", lead="b", name="Ben")
    world.draft(result(signals=[signal("asked_price", "how much")]))
    world.inbound("Hi", lead="c", name="Cara")
    world.worker_pass()

    to_call = world.client.get("/leads?call=1").text
    # On the call list a row opens the lead's brief (BW-80).
    assert f'href="/leads/{calling}/brief"' in to_call
    assert f'href="/leads/{asking}' not in to_call
    assert "<h1>To call" in to_call
    engaged = world.client.get("/leads?stage=engaged").text
    assert f'href="/leads/{asking}"' in engaged and f'href="/leads/{calling}"' not in engaged
    assert "Answer questions" in world.client.get("/leads").text

    body = world.client.get("/api/leads", params={"to_call": "true"}, headers=AUTH).json()
    assert [r["id"] for r in body["leads"]] == [calling]
    assert body["leads"][0]["stage"]["id"] == "call"
    assert body["leads"][0]["stage"]["kind"] == "human"
    one = world.client.get("/api/leads", params={"stage": "engaged"}, headers=AUTH).json()
    assert [r["id"] for r in one["leads"]] == [asking]
    bad = world.client.get("/api/leads", params={"stage": "nope"}, headers=AUTH)
    assert bad.status_code == 422


def test_without_a_path_nothing_moves(tmp_path):
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    (copy / "path.yaml").unlink()
    w = World(tmp_path, holder=KnowledgeHolder(copy))
    try:
        lead_id = w.inbound("Hi")
        w.worker_pass()
        with w.factory() as session:
            lead = session.get(Lead, lead_id)
            assert lead.stage is None and not lead.stage_due
    finally:
        w.engine.dispose()


def test_an_open_desk_redraws_the_stage_when_a_payment_arrives(world):
    from test_live_updates import _poll, _poller

    lead_id = relay_lead(world)
    world.worker_pass()
    # Handled already, so the payment has no waiting draft to supersede (BW-93) and only the
    # stage changes.
    world.client.post(f"/leads/{lead_id}/handled")
    page = world.client.get(f"/leads/{lead_id}").text
    assert "<strong>Welcome</strong>" in unescape(page)

    lead_event(world, "payment_received", 1)
    world.worker_pass()
    update = _poll(world, _poller(page))

    assert update.status_code == 200
    part = unescape(update.text[update.text.index('id="lead-path"') :])
    # The stage and the events, on their own: the reply card didn't change.
    assert 'hx-swap-oob="true"' in part[:40]
    assert "<strong>Ticket</strong>" in part
    assert "Payment received" in part
    assert 'id="reply-area"' not in update.text
