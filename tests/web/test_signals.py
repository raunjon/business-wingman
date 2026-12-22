"""Signals (BW-37): what the drafter noticed about a lead, kept only with the lead's own words,
stored when new or changed, shown on the Desk and sent as `lead.insight`."""

import shutil
from html import unescape

import pytest
import yaml
from sqlalchemy import select
from world import EVENTCO, World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.core import signals
from wingman_leads.db.models import Event, LeadSignal
from wingman_leads.knowledge.holder import KnowledgeHolder


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, events=True)
    w.login()
    yield w
    w.engine.dispose()


def signal(type="ready_to_book", quote="how do I pay", strength="clear", kind=None):
    return Signal(type=type, strength=strength, kind=kind, quote=quote)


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
    world.draft(result(signals=[signal(type="objection", quote="a bit pricey", kind="price")]))
    world.inbound("Hmm still thinking, a bit pricey", n=2)
    world.draft(result(signals=[signal(type="objection", quote="a bit pricey", kind="price")]))

    assert len(stored(world)) == 1
    [event] = insights(world)
    assert event["data"]["signal"]["kind"] == "price"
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
    assert second["data"]["previous"] == {"strength": "weak", "kind": None, "objection": None}
    assert second["data"]["signal"]["quote"] == "definitely coming"


def test_insight_comes_after_the_message_and_before_the_draft(world):
    world.inbound("How do I pay?")
    world.draft(result(signals=[signal()]))

    with world.factory() as session:
        types = list(session.scalars(select(Event.type).order_by(Event.id)))
    assert types == [
        "lead.created",
        "message.received",
        "lead.insight",
        "lead.interest_changed",
        "draft.needs_approval",
        # Then the worker moves it along the path: welcome, then straight to the call (BW-78).
        "lead.stage_changed",
        "lead.stage_changed",
    ]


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
                    kind="safety",
                ),
            ]
        )
    )

    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    panel = page[page.index('id="chat-info"') :]
    assert "What the lead said" in panel
    assert "Ready to book" in panel
    assert "how do I pay" in panel
    assert "Objection: safety" in panel


def test_quotes_match_ignoring_case_spacing_and_curly_quotes(world):
    world.inbound("It’s   TOO expensive for me")
    world.draft(
        result(signals=[signal(type="objection", quote="it's too expensive", kind="price")])
    )

    assert [s.type for s in stored(world)] == ["objection"]


def test_a_one_word_quote_proves_nothing(world):
    world.inbound("ok")
    world.draft(result(signals=[signal(type="interested", strength="weak", quote="ok")]))

    assert stored(world) == []


def test_a_kind_is_kept_only_for_a_signal_that_lists_it(world):
    world.inbound("How do I pay?")
    world.draft(result(signals=[signal(kind="price")]))

    [row] = stored(world)
    assert row.kind is None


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


# ---------------------------------------------------------------- signals.yaml (BW-75)


@pytest.fixture
def parking_world(tmp_path):
    """EventCo with its own signal: asked_parking, about a car or a bike."""
    folder = tmp_path / "eventco"
    shutil.copytree(EVENTCO, folder)
    listed = yaml.safe_load((folder / "signals.yaml").read_text())
    listed.append(
        {
            "id": "asked_parking",
            "name": "Asked about parking",
            "description": "asks where to park",
            "kinds": ["car", "bike"],
        }
    )
    (folder / "signals.yaml").write_text(yaml.safe_dump(listed, sort_keys=False))
    w = World(tmp_path, events=True, holder=KnowledgeHolder(folder))
    w.login()
    yield w
    w.engine.dispose()


def test_a_custom_signal_is_stored_with_its_quote_and_kind(parking_world):
    world = parking_world
    lead_id = world.inbound("Is there somewhere to park my car?")
    world.draft(
        result(signals=[signal(type="asked_parking", quote="somewhere to park my car", kind="car")])
    )

    [row] = stored(world)
    assert (row.type, row.kind, row.quote) == ("asked_parking", "car", "somewhere to park my car")
    [event] = insights(world)
    assert event["data"]["signal"]["kind"] == "car"
    assert event["data"]["signal"]["objection"] is None
    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    assert "Asked about parking: car" in page[page.index('id="chat-info"') :]


def test_an_unlisted_signal_from_the_model_is_dropped(parking_world):
    world = parking_world
    world.inbound("Is there somewhere to park? How do I pay?")
    world.draft(
        result(
            signals=[
                signal(type="asked_toilets", quote="somewhere to park"),
                signal(),
            ]
        )
    )

    assert [s.type for s in stored(world)] == ["ready_to_book"]


def test_a_kind_from_another_signal_is_cleared(parking_world):
    world = parking_world
    world.inbound("Is there somewhere to park?")
    world.draft(
        result(signals=[signal(type="asked_parking", quote="somewhere to park", kind="price")])
    )

    [row] = stored(world)
    assert row.kind is None
