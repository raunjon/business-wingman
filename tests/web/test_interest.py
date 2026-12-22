"""Interest (BW-76): worked out from a lead's signals by the rules, kept as snapshots when the level
changes, sent as `lead.interest_changed`, shown on the Desk, and never in the way of a reply."""

import shutil
from datetime import timedelta
from html import unescape

import pytest
import yaml
from sqlalchemy import select
from world import EVENTCO, World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.db.models import Event, Lead, LeadInterest
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import file_version


@pytest.fixture
def folder(tmp_path):
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    return copy


@pytest.fixture
def world(tmp_path, folder):
    w = World(tmp_path, events=True, holder=KnowledgeHolder(folder))
    w.login()
    yield w
    w.engine.dispose()


def signal(type="ready_to_book", quote="how do I pay", strength="clear"):
    return Signal(type=type, strength=strength, kind=None, quote=quote)


def lead_row(world: World, lead_id: int) -> Lead:
    with world.factory() as session:
        return session.get(Lead, lead_id)


def snapshots(world: World) -> list[LeadInterest]:
    with world.factory() as session:
        return list(session.scalars(select(LeadInterest).order_by(LeadInterest.id)))


def changes(world: World) -> list[dict]:
    with world.factory() as session:
        return [
            e.payload["data"]
            for e in session.scalars(
                select(Event).where(Event.type == "lead.interest_changed").order_by(Event.id)
            )
        ]


def test_signals_give_the_lead_its_level_and_reasons(world):
    lead_id = world.inbound("Sounds great! How do I pay?")
    world.draft(result(signals=[signal()]))

    lead = lead_row(world, lead_id)
    assert lead.interest == "warm"
    assert lead.interest_reasons == ["Asked how to pay or to book"]
    assert lead.interest_rules_version == world.holder.current.interest_rules.version
    [snapshot] = snapshots(world)
    assert (snapshot.level, snapshot.reasons) == ("warm", ["Asked how to pay or to book"])
    [change] = changes(world)
    assert change["interest"]["level"] == "warm"
    assert change["interest"]["reasons"] == ["Asked how to pay or to book"]
    assert change["interest"]["rules_version"] == snapshot.rules_version
    assert change["previous"] is None


def test_a_new_signal_changes_the_level_with_a_snapshot_and_an_event(world):
    world.inbound("How much is it?")
    world.draft(result(signals=[signal(type="asked_price", quote="how much is it")]))
    world.inbound("Ok how do I pay?", n=2)
    world.draft(result(signals=[signal()]))

    assert [s.level for s in snapshots(world)] == ["cool", "warm"]
    first, second = changes(world)
    assert first["interest"]["reasons"] == ["Asking about the price, venue or who comes"]
    assert second["previous"] == {
        "level": "cool",
        "reasons": ["Asking about the price, venue or who comes"],
    }


def test_previous_reasons_are_the_ones_just_before_the_change(world):
    world.inbound("Hi there")
    world.draft(result())  # cool: nothing yet
    world.inbound("How much is it?", n=2)
    world.draft(result(signals=[signal(type="asked_price", quote="how much is it")]))  # still cool
    world.inbound("Ok how do I pay?", n=3)
    world.draft(result(signals=[signal()]))

    assert [s.level for s in snapshots(world)] == ["cool", "warm"]
    assert changes(world)[-1]["previous"] == {
        "level": "cool",
        "reasons": ["Asking about the price, venue or who comes"],
    }


def test_an_unchanged_level_writes_nothing(world):
    world.inbound("How do I pay?")
    world.draft(result(signals=[signal()]))
    world.inbound("Can I pay by card? How do I pay?", n=2)
    world.draft(result(signals=[signal(type="interested", quote="can I pay by card")]))

    assert len(snapshots(world)) == 1
    assert len(changes(world)) == 1


def test_the_events_come_in_order(world):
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


def test_a_rules_edit_bumps_the_version_and_rescores(world, folder):
    lead_id = world.inbound("How much is it?")
    world.draft(result(signals=[signal(type="asked_price", quote="how much is it")]))
    before = lead_row(world, lead_id).interest_rules_version
    assert lead_row(world, lead_id).interest == "cool"

    rules = yaml.safe_load((folder / "rules.yaml").read_text())
    rules["rules"][-1]["level"] = "warm"
    content = yaml.safe_dump(rules, sort_keys=False).encode()
    opened = file_version((folder / "rules.yaml").read_bytes())
    assert world.holder.save("rules.yaml", content, opened).ok
    world.worker_pass()

    lead = lead_row(world, lead_id)
    assert lead.interest == "warm"
    assert lead.interest_rules_version != before
    assert [s.rules_version for s in snapshots(world)] == [before, lead.interest_rules_version]


def test_time_alone_can_cool_a_lead(world):
    lead_id = world.inbound("How do I pay?")
    world.draft(result(signals=[signal()]))

    world.clock.at += timedelta(days=15)
    world.worker_pass()

    assert lead_row(world, lead_id).interest == "cold"
    assert lead_row(world, lead_id).interest_reasons == ["Hasn't written in two weeks"]


def test_a_lead_waiting_for_its_draft_is_scored_by_the_draft(world):
    world.inbound("How do I pay?")
    world.worker_pass()  # before the reply wait is over

    assert snapshots(world) == []


def test_a_cold_lead_still_gets_a_reply(world):
    world.inbound("Not for me, thanks")
    world.draft(result(signals=[signal(type="not_interested", quote="not for me")]))
    world.inbound("Actually, when is the next one?", n=2)

    [draft_id] = world.draft(result())

    assert world.draft_row(draft_id).status == "pending"


def test_the_desk_shows_interest_and_reasons(world):
    lead_id = world.inbound("How do I pay?")
    world.draft(result(signals=[signal()]))

    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    panel = page[page.index('id="chat-info"') :]
    assert 'class="badge interest-warm">Warm' in panel
    assert "Asked how to pay or to book" in panel


def test_the_knowledge_page_lists_the_rules(world):
    page = unescape(world.client.get("/knowledge").text)

    assert 'id="interest-heading">Interest rules' in page
    assert "Hasn't written in two weeks" in page
    assert '/knowledge/edit?file=rules.yaml">Edit rules.yaml' in page


def test_an_open_desk_redraws_interest_changed_by_a_rules_edit(world, folder):
    from test_live_updates import _poll, _poller

    lead_id = world.inbound("How much is it?")
    world.draft(result(signals=[signal(type="asked_price", quote="how much is it")]))
    page = world.client.get(f"/leads/{lead_id}").text
    assert "interest-cool" in page

    rules = yaml.safe_load((folder / "rules.yaml").read_text())
    rules["rules"][-1].update(level="warm", reason="Asked the price")
    opened = file_version((folder / "rules.yaml").read_bytes())
    content = yaml.safe_dump(rules, sort_keys=False).encode()
    assert world.holder.save("rules.yaml", content, opened).ok
    world.worker_pass()
    update = _poll(world, _poller(page))

    assert update.status_code == 200
    section = unescape(update.text[update.text.index('id="lead-interest"') :])
    section = section[: section.index("</section>")]
    # Only the interest section, on its own: the reply card didn't change.
    assert 'hx-swap-oob="true"' in section
    assert "interest-warm" in section and "Asked the price" in section
    assert 'id="reply-area"' not in update.text


def test_interest_appears_when_first_worked_out(world):
    lead_id = world.inbound("Hi there")
    page = world.client.get(f"/leads/{lead_id}").text

    # Rendered hidden, so a live update has something to replace.
    assert '<section class="interest" id="lead-interest" hidden>' in page


def test_a_reasons_only_change_moves_the_revision(world):
    lead_id = world.inbound("Hi there")
    world.draft(result())  # cool, nothing yet
    with world.factory() as session:
        before = session.get(Lead, lead_id).interest_revision

    world.inbound("How much is it?", n=2)
    world.draft(result(signals=[signal(type="asked_price", quote="how much is it")]))
    with world.factory() as session:
        assert session.get(Lead, lead_id).interest_revision == before + 1
    world.inbound("Still thinking", n=3)
    world.draft(result())
    with world.factory() as session:
        assert session.get(Lead, lead_id).interest_revision == before + 1  # nothing changed
