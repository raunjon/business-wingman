"""The hand-off brief and outcomes (BW-80): one page to read before calling a lead, and how the
call went, from the Desk or the API. EventCo's path has a human Call stage (on ready_to_book),
then Payment link on `outcome_positive`."""

from html import unescape

import pytest
from sqlalchemy import select, update
from world import World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.core.opening import Written
from wingman_leads.db.models import Event, Lead, LeadBrief, LeadEvent, LeadOutcome, Message

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
PHONE = "919812345678"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    w.login()
    yield w
    w.engine.dispose()


def signal(type, quote, kind=None):
    return Signal(type=type, strength="clear", kind=kind, quote=quote)


def at_call(world, lead="lead-1", name="Asha"):
    """A lead who asked to book: at the Call stage."""
    lead_id = world.inbound(
        "I'm new in Mumbai and don't know many people. Ok how do I pay? Bit pricey though",
        lead=lead,
        name=name,
    )
    world.draft(
        result(
            signals=[
                signal("ready_to_book", "how do I pay"),
                signal("objection", "Bit pricey though", kind="price"),
            ]
        )
    )
    assert lead_row(world, lead_id).stage == "call"
    return lead_id


def lead_row(world, lead_id):
    with world.factory() as session:
        return session.get(Lead, lead_id)


def brief(world, lead_id):
    response = world.client.get(f"/leads/{lead_id}/brief")
    assert response.status_code == 200
    return unescape(response.text)


def section(page, heading):
    part = page[page.index(heading) :]
    return part[: part.index("</section>")]


def opener(world):
    return world.client.app.state.deps.opener


# ---------------------------------------------------------------- the brief


def test_the_brief_quotes_only_the_leads_own_words(world):
    lead_id = at_call(world)
    page = brief(world, lead_id)

    their = section(page, "In their own words")
    with world.factory() as session:
        inbound = session.scalars(
            select(Message.body).where(Message.direction == "in", Message.lead_id == lead_id)
        ).all()
    quoted = [q.split("</q>")[0] for q in their.split("<q>")[1:]]
    assert quoted == inbound
    objections = section(page, "Objections, in their words")
    assert "<q>Bit pricey though</q>" in objections and "price:" in objections
    asked = section(page, "What they asked")
    assert "<q>how do I pay</q>" in asked
    # Every quote on the page is the lead's own text.
    for q in page.split("<q>")[1:]:
        assert q.split("</q>")[0] in inbound[0]
    # What was sent is shown as sent, never as a quote of the lead.
    assert "What was sent" not in page  # the draft is waiting, nothing went out yet


def test_the_brief_shows_interest_stage_and_facts(world):
    lead_id = at_call(world)
    page = brief(world, lead_id)

    assert "<h1>Asha</h1>" in page
    assert "Call · Saturday Mixer, Bandra" in page
    assert 'Interest <span class="badge interest-' in page
    facts = section(page, "What they've been told")
    assert "Has seen:</span> nothing yet" in facts
    assert "Still to tell before Payment link:</span> date, price, payment link" in facts


def test_a_phone_number_gets_a_call_button(world):
    simulated = at_call(world)
    r = world.client.post(
        "/api/messages/inbound",
        json={"external_lead_id": PHONE, "external_message_id": "wamid.1", "body": "Hi"},
        headers=AUTH,
    )
    lead_id = r.json()["lead_id"]
    assert f'href="tel:+{PHONE}"' in brief(world, lead_id)
    # A simulator lead's id isn't a number to call.
    assert 'href="tel:' not in brief(world, simulated)


def test_notes_save(world):
    lead_id = at_call(world)
    r = world.client.post(f"/leads/{lead_id}/brief/notes", data={"notes": "  Call after 6  "})

    assert r.status_code == 303
    page = brief(world, lead_id)
    assert ">Call after 6</textarea>" in page
    with world.factory() as session:
        [row] = session.scalars(select(LeadBrief)).all()
        assert row.notes == "Call after 6"


def test_reading_the_brief_writes_nothing(world):
    lead_id = at_call(world)
    brief(world, lead_id)

    with world.factory() as session:
        assert session.scalars(select(LeadBrief)).all() == []
    assert opener(world).calls == []


# ---------------------------------------------------------------- the opening line


def test_the_opening_line_is_written_on_demand_and_cached(world):
    lead_id = at_call(world)
    assert "Suggest an opening line" in brief(world, lead_id)

    world.client.post(f"/leads/{lead_id}/brief/opening")
    page = brief(world, lead_id)
    opening = section(page, 'id="opening"')
    assert "(a suggestion)" in opening
    assert "Hi Asha, it's EventCo calling about Saturday Mixer, Bandra." in opening
    assert "Suggest again" not in opening
    assert len(opener(world).calls) == 1
    # Written from the conversation.
    assert opener(world).calls[0][0].who == "lead"

    world.client.post(f"/leads/{lead_id}/brief/opening")
    assert len(opener(world).calls) == 1  # still current: not written again


def test_the_opening_line_is_offered_again_when_the_conversation_changes(world):
    lead_id = at_call(world)
    world.client.post(f"/leads/{lead_id}/brief/opening")
    world.inbound("Actually can I bring a friend?", name="Asha", n=2)

    opening = section(brief(world, lead_id), 'id="opening"')
    assert "The conversation has moved on" in opening
    assert "Suggest again" in opening

    world.client.post(f"/leads/{lead_id}/brief/opening")
    assert len(opener(world).calls) == 2
    assert opener(world).calls[1][-1].text == "Actually can I bring a friend?"
    assert "moved on" not in section(brief(world, lead_id), 'id="opening"')


def test_no_write_lock_is_held_while_the_model_writes(world):
    lead_id = at_call(world)
    other_writes = []

    def write(*args):
        # Another request writes while the model is working: it must not wait on this one.
        with world.factory() as session:
            session.add(LeadBrief(lead_id=lead_id, notes="Typed meanwhile"))
            session.commit()
        other_writes.append(True)
        return Written("Hi Asha!")

    opener(world).write = write
    world.client.post(f"/leads/{lead_id}/brief/opening")

    assert other_writes == [True]
    with world.factory() as session:
        [row] = session.scalars(select(LeadBrief)).all()
    assert (row.notes, row.opening_line) == ("Typed meanwhile", "Hi Asha!")


def test_no_line_when_the_model_writes_none(world):
    lead_id = at_call(world)
    opener(world).write = lambda *args: Written(None)

    world.client.post(f"/leads/{lead_id}/brief/opening")

    assert "Suggest an opening line" in brief(world, lead_id)


# ---------------------------------------------------------------- outcomes


def test_converted_moves_the_lead_on(world):
    lead_id = at_call(world)
    r = world.client.post(
        f"/leads/{lead_id}/outcome", data={"outcome": "converted", "reason": "Booked 2 spots"}
    )

    assert r.status_code == 303
    assert r.headers["location"] == f"/leads/{lead_id}/brief?saved=outcome#outcome"
    lead = lead_row(world, lead_id)
    assert lead.stage == "payment"
    assert lead.stage_reason == "Event outcome_positive, from a call outcome"
    with world.factory() as session:
        [row] = session.scalars(select(LeadOutcome)).all()
        assert (row.outcome, row.reason, row.stage, row.source) == (
            "converted",
            "Booked 2 spots",
            "call",
            "desk",
        )
        [event] = session.scalars(select(LeadEvent)).all()
        assert event.event == "outcome_positive"
        assert event.external_id.startswith("outcome:")
        types = list(session.scalars(select(Event.type).order_by(Event.id)))
    # The draft waiting from before the call is superseded and drafted again (BW-93).
    lead_events = [t for t in types if t.startswith("lead.")]
    assert lead_events[-2:] == ["lead.outcome_recorded", "lead.stage_changed"]
    page = unescape(world.client.get(f"/leads/{lead_id}/brief?saved=outcome").text)
    assert "Outcome recorded." in page
    assert "Converted</strong>: Booked 2 spots" in page


@pytest.mark.parametrize("outcome", ["maybe", "no_answer"])
def test_maybe_and_no_answer_keep_the_lead(world, outcome):
    lead_id = at_call(world)
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": outcome})

    lead = lead_row(world, lead_id)
    assert (lead.stage, lead.lost_at) == ("call", None)
    with world.factory() as session:
        assert session.scalars(select(LeadEvent)).all() == []
    assert f'href="/leads/{lead_id}/brief"' in world.client.get("/leads?call=1").text


def test_not_interested_closes_the_lead_as_lost(world):
    lead_id = at_call(world)
    world.client.post(
        f"/leads/{lead_id}/outcome", data={"outcome": "not_interested", "reason": "Too far"}
    )

    lead = lead_row(world, lead_id)
    assert lead.lost_at is not None and lead.stage == "call"
    assert "Closed as lost" in brief(world, lead_id)
    # Off the call list, still on the Leads page.
    assert f"/leads/{lead_id}" not in world.client.get("/leads?call=1").text
    assert f"/leads/{lead_id}" in world.client.get("/leads").text

    # A later outcome reopens it.
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "maybe"})
    assert lead_row(world, lead_id).lost_at is None


def test_an_unknown_outcome_is_refused(world):
    lead_id = at_call(world)
    assert (
        world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "won"}).status_code == 422
    )
    assert world.client.post("/leads/999/outcome", data={"outcome": "maybe"}).status_code == 404
    assert world.client.get("/leads/999/brief").status_code == 404


def test_the_event_carries_the_outcome(world):
    lead_id = at_call(world)
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "maybe", "reason": "Busy"})

    with world.factory() as session:
        [event] = session.scalars(select(Event).where(Event.type == "lead.outcome_recorded"))
    data = event.payload["data"]["outcome"]
    assert data["outcome"] == "maybe" and data["reason"] == "Busy"
    assert (data["stage"], data["source"], data["external_id"]) == ("call", "desk", None)


# ---------------------------------------------------------------- through the API


def relay_at_call(world):
    r = world.client.post(
        "/api/messages/inbound",
        json={"external_lead_id": PHONE, "external_message_id": "wamid.1", "body": "How do I pay?"},
        headers=AUTH,
    )
    lead_id = r.json()["lead_id"]
    world.draft(result(signals=[signal("ready_to_book", "How do I pay")]))
    assert lead_row(world, lead_id).stage == "call"
    return lead_id


def post_outcome(world, **body):
    payload = {"external_lead_id": PHONE, "external_outcome_id": "call-1", "outcome": "converted"}
    payload.update(body)
    return world.client.post("/api/leads/outcomes", json=payload, headers=AUTH)


def test_an_outcome_through_the_api(world):
    lead_id = relay_at_call(world)
    r = post_outcome(world, reason="Paid on the call")

    assert r.status_code == 200, r.text
    assert r.json() | {"outcome_id": 0} == {
        "lead_id": lead_id,
        "outcome_id": 0,
        "duplicate": False,
        "stage": "payment",
    }
    page = brief(world, lead_id)
    assert "Converted</strong>: Paid on the call" in page and "from your system" in page


def test_an_event_id_your_system_used_cant_block_an_outcome(world):
    relay_at_call(world)
    for n in (1, 2):
        r = world.client.post(
            "/api/leads/events",
            json={
                "external_lead_id": PHONE,
                "external_event_id": f"outcome:{n}",
                "event": "cancelled" if n == 2 else "payment_received",
                "occurred_at": "2026-12-16T10:00:00Z",
            },
            headers=AUTH,
        )
        assert r.status_code == 200, r.text

    r = post_outcome(world)
    assert r.status_code == 200, r.text
    with world.factory() as session:
        assert session.scalar(select(LeadOutcome.outcome)) == "converted"


def test_a_repeated_api_outcome_changes_nothing(world):
    relay_at_call(world)
    post_outcome(world)
    again = post_outcome(world)

    assert again.json()["duplicate"] is True
    with world.factory() as session:
        assert len(session.scalars(select(LeadOutcome)).all()) == 1
        assert len(session.scalars(select(LeadEvent)).all()) == 1
    assert post_outcome(world, outcome="maybe").status_code == 409


def test_api_outcome_errors(world):
    assert post_outcome(world).status_code == 404  # never heard from this lead
    relay_at_call(world)
    assert post_outcome(world, outcome="won").status_code == 422
    assert world.client.post("/api/leads/outcomes", json={}).status_code == 401


# ---------------------------------------------------------------- getting there


def test_the_call_list_and_the_desk_open_the_brief(world):
    lead_id = at_call(world)
    assert f'href="/leads/{lead_id}/brief"' in world.client.get("/leads?call=1").text
    # Elsewhere a row opens the chat.
    assert f'href="/leads/{lead_id}/brief"' not in world.client.get("/leads").text
    page = world.client.get(f"/leads/{lead_id}").text
    assert f'href="/leads/{lead_id}/brief">Open the brief' in page

    with world.factory() as session:
        session.execute(update(Lead).where(Lead.id == lead_id).values(stage="engaged"))
        session.commit()
    assert "Open the brief" not in world.client.get(f"/leads/{lead_id}").text
