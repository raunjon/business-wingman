"""Signals (BW-37): what the drafter noticed about a lead, kept only with the lead's own words,
stored when new or changed, shown on the Desk and sent as `lead.insight`."""

from html import unescape

import pytest
from sqlalchemy import select
from world import World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.core import signals
from wingman_leads.db.models import Event, LeadSignal


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, events=True)
    w.login()
    yield w
    w.engine.dispose()


def signal(type="ready_to_book", quote="how do I pay", strength="clear", objection=None):
    return Signal(type=type, strength=strength, objection=objection, quote=quote)


def stored(world: World) -> list[LeadSignal]:
    with world.factory() as session:
        return list(session.scalars(select(LeadSignal).order_by(LeadSignal.id)))


def insights(world: World) -> list[dict]:
    with world.factory() as session:
        return [
            e.payload
            for e in session.scalars(
                select(Event).where(Event.type == "lead.insight").order_by(Event.id)
            )
        ]


def test_a_quoted_signal_is_stored_with_the_message_it_came_from(world):
    lead_id = world.inbound("Sounds great! How do I pay?")
    [draft_id] = world.draft(result(signals=[signal()]))

    [row] = stored(world)
    assert (row.lead_id, row.type, row.strength) == (lead_id, "ready_to_book", "clear")
    assert row.quote == "how do I pay"
    assert row.draft_id == draft_id
    with world.factory() as session:
        from wingman_leads.db.models import Message

        assert session.get(Message, row.message_id).body == "Sounds great! How do I pay?"


def test_an_invented_quote_is_dropped(world):
    world.inbound("How much is the Saturday mixer?")
    world.draft(
        result(
            signals=[
                signal(quote="I want to book two tickets"),
                signal(type="interested", strength="weak", quote="the Saturday mixer"),
            ]
        )
    )

    assert [s.type for s in stored(world)] == ["interested"]


def test_the_business_own_words_are_not_the_lead_s(world):
    world.inbound("Hi")
    [draft_id] = world.draft(result(reply="Pay at the door, see you Saturday!"))
    world.client.post(f"/drafts/{draft_id}/send", data={"final_text": "Pay at the door"})
    world.inbound("Ok", n=2)
    world.draft(result(signals=[signal(quote="pay at the door")]))

    assert stored(world) == []


def test_the_same_signal_again_is_neither_stored_nor_sent_twice(world):
    world.inbound("Maybe next time, it's a bit pricey")
    world.draft(result(signals=[signal(type="objection", quote="a bit pricey", objection="price")]))
    world.inbound("Hmm still thinking, a bit pricey", n=2)
    world.draft(result(signals=[signal(type="objection", quote="a bit pricey", objection="price")]))

    assert len(stored(world)) == 1
    [event] = insights(world)
    assert event["data"]["signal"]["objection"] == "price"
    assert event["data"]["previous"] is None


def test_a_signal_that_changes_strength_is_sent_again(world):
    world.inbound("Maybe I'll come")
    world.draft(result(signals=[signal(type="interested", strength="weak", quote="maybe")]))
    world.inbound("Yes I'm definitely coming!", n=2)
    world.draft(
        result(signals=[signal(type="interested", strength="clear", quote="definitely coming")])
    )

    first, second = insights(world)
    assert first["data"]["signal"]["strength"] == "weak"
    assert second["data"]["signal"]["strength"] == "clear"
    assert second["data"]["previous"] == {"strength": "weak", "objection": None}
    assert second["data"]["signal"]["quote"] == "definitely coming"


def test_insight_comes_after_the_message_and_before_the_draft(world):
    world.inbound("How do I pay?")
    world.draft(result(signals=[signal()]))

    with world.factory() as session:
        types = list(session.scalars(select(Event.type).order_by(Event.id)))
    assert types == ["lead.created", "message.received", "lead.insight", "draft.needs_approval"]


def test_the_desk_shows_the_lead_s_signals_and_words(world):
    lead_id = world.inbound("Love it. How do I pay? Is it safe to come alone?")
    world.draft(
        result(
            signals=[
                signal(),
                signal(
                    type="objection",
                    strength="weak",
                    quote="safe to come alone",
                    objection="safety",
                ),
            ]
        )
    )

    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    panel = page[page.index('aria-label="What Wingman used"') :]
    assert "What the lead said" in panel
    assert "Ready to book" in panel
    assert "how do I pay" in panel
    assert "Objection: safety" in panel


def test_quotes_match_ignoring_case_spacing_and_curly_quotes(world):
    world.inbound("It’s   TOO expensive for me")
    world.draft(
        result(signals=[signal(type="objection", quote="it's too expensive", objection="price")])
    )

    assert [s.type for s in stored(world)] == ["objection"]


def test_a_one_word_quote_proves_nothing(world):
    world.inbound("ok")
    world.draft(result(signals=[signal(type="interested", strength="weak", quote="ok")]))

    assert stored(world) == []


def test_objection_kind_is_kept_only_for_objections(world):
    world.inbound("How do I pay?")
    world.draft(result(signals=[signal(objection="price")]))

    [row] = stored(world)
    assert row.objection is None


def test_current_view_is_the_latest_of_each_type(world):
    lead_id = world.inbound("Maybe I'll come")
    world.draft(result(signals=[signal(type="interested", strength="weak", quote="maybe")]))
    world.inbound("Definitely coming, how do I pay?", n=2)
    world.draft(
        result(
            signals=[
                signal(type="interested", strength="clear", quote="definitely coming"),
                signal(),
            ]
        )
    )

    with world.factory() as session:
        view = {s.type: s.strength for s in signals.current(session, lead_id)}
    assert view == {"interested": "clear", "ready_to_book": "clear"}
