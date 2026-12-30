"""Call briefs and template proposals through the messaging API (BW-87): the brief as the Desk
shows it, notes, the opening line (its spend on the calling key), and a stage's proposed
template sent or dismissed exactly as the Desk does it."""

import threading
import time

import pytest
from sqlalchemy import select
from world import World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.channels.base import ChannelError
from wingman_leads.core import api_keys, template_sends
from wingman_leads.core.opening import Written
from wingman_leads.db.models import ClaudeCall, Event, Lead, Message, StageSetting, TemplateSend
from wingman_leads.web import brief_page

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
WELCOME = {"body 1": "Asha", "body 2": "Saturday Mixer, Bandra", "body 3": "Sat 19 Dec"}


def make_world(path) -> World:
    w = World(path, api_key=KEY, events=True)
    w.login()
    return w


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path)
    yield w
    w.engine.dispose()


def welcomed(world, name="Asha") -> int:
    """A lead who just wrote: at Welcome, its template proposed."""
    lead_id = world.inbound("Hi! Is the Saturday one still on?", name=name)
    world.worker_pass()
    return lead_id


def proposals(world, lead_id) -> list[dict]:
    r = world.client.get(f"/api/leads/{lead_id}/templates/proposals", headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()["proposals"]


def api(world, lead_id, proposal_id, action="send", **body):
    body.setdefault("decided_by", "Riya")
    return world.client.post(
        f"/api/leads/{lead_id}/templates/proposals/{proposal_id}/{action}", json=body, headers=AUTH
    )


def rows(world) -> list[TemplateSend]:
    with world.factory() as session:
        return list(session.scalars(select(TemplateSend).order_by(TemplateSend.id)))


# ---------------------------------------------------------------- the brief


def test_the_brief_from_the_api_equals_the_desks(world):
    lead_id = welcomed(world)
    world.client.post(f"/leads/{lead_id}/brief/notes", data={"notes": "Call after 6"})
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "maybe", "reason": "Later"})

    got = world.client.get(f"/api/leads/{lead_id}/brief", headers=AUTH)

    assert got.status_code == 200, got.text
    got = got.json()
    with world.factory() as session:
        lead = session.get(Lead, lead_id)
        desk = brief_page._context(session, lead, world.holder.current, world.clock())
    assert got["lead"] == desk["lead"]
    assert got["offering"] == desk["offering"]
    assert got["human"] == desk["human"]
    assert got["stage"]["id"] == desk["stage"]["id"]
    assert got["facts"] == {
        "seen": desk["facts"]["seen"],
        "missing": desk["facts"]["missing"],
        "next_stage": desk["facts"]["next"],
    }
    assert got["objections"] == desk["objections"]
    assert got["asked"] == desk["asked"]
    assert got["told"] == desk["told"]
    assert got["their_words"] == desk["their_words"] == ["Hi! Is the Saturday one still on?"]
    assert got["notes"] == desk["notes"] == "Call after 6"
    assert got["outcomes"] == desk["outcomes"]
    assert got["opening"] == {"line": None, "stale": False}


def test_notes_round_trip(world):
    lead_id = world.inbound()

    r = world.client.put(
        f"/api/leads/{lead_id}/brief/notes", json={"notes": "  Prefers mornings  "}, headers=AUTH
    )

    assert r.status_code == 200, r.text
    assert r.json()["notes"] == "Prefers mornings"
    got = world.client.get(f"/api/leads/{lead_id}/brief", headers=AUTH).json()
    assert got["notes"] == "Prefers mornings"
    assert got["notes_updated_at"] is not None
    assert "Prefers mornings" in world.client.get(f"/leads/{lead_id}/brief").text
    cleared = world.client.put(
        f"/api/leads/{lead_id}/brief/notes", json={"notes": ""}, headers=AUTH
    )
    assert cleared.json()["notes"] == ""


def test_notes_past_the_limit_are_refused(world):
    lead_id = world.inbound()
    long = "x" * (brief_page.MAX_NOTES + 1)

    r = world.client.put(f"/api/leads/{lead_id}/brief/notes", json={"notes": long}, headers=AUTH)

    assert r.status_code == 422


def test_the_opening_line_records_spend_against_the_key(world):
    lead_id = world.inbound()
    world.client.app.state.deps.opener.write = lambda *args: Written(
        "Hi Asha!", "claude-haiku-5-5", input_tokens=1000, output_tokens=200
    )
    with world.factory() as session:
        [key] = [k for k in api_keys.all_keys(session, 1) if k.revoked_at is None]

    r = world.client.post(f"/api/leads/{lead_id}/brief/opening", headers=AUTH)

    assert r.status_code == 200, r.text
    assert r.json()["opening"] == {"line": "Hi Asha!", "stale": False}
    with world.factory() as session:
        [call] = session.scalars(select(ClaudeCall)).all()
    assert (call.kind, call.ref_id, call.api_key_id) == ("opening", lead_id, key.id)
    assert call.cost_usd > 0


def test_the_brief_routes_find_a_lead_by_external_id_and_answer_404(world):
    world.inbound(lead="crm-7")

    r = world.client.get("/api/leads/crm-7/brief?by=external_id", headers=AUTH)
    assert r.status_code == 200
    assert world.client.get("/api/leads/999/brief", headers=AUTH).status_code == 404
    r = world.client.put("/api/leads/999/brief/notes", json={"notes": "x"}, headers=AUTH)
    assert r.status_code == 404
    assert world.client.post("/api/leads/999/brief/opening", headers=AUTH).status_code == 404


# ---------------------------------------------------------------- template proposals


def test_pending_proposals_show_the_template_as_the_lead_will_read_it(world):
    lead_id = welcomed(world)

    [p] = proposals(world, lead_id)

    assert (p["stage"], p["template"]) == ("welcome", "event_welcome")
    assert p["text"].startswith("Hi Asha! Thanks for asking about our evenings.")
    assert {v["key"]: v["value"] for v in p["values"]} == WELCOME
    assert p["missing"] == [] and p["error"] is None


def test_a_blank_value_is_listed_and_refused(world):
    lead_id = welcomed(world)
    [p] = proposals(world, lead_id)

    r = api(world, lead_id, p["id"], values={"body 3": "  "})

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "cant_send"
    [row] = rows(world)
    assert row.status == "pending" and "no value" in row.send_error
    [again] = proposals(world, lead_id)
    assert again["missing"] and again["error"]
    assert world.channel.templates == []


def snapshot(world) -> dict:
    """What a send leaves: the proposal, the message and the events, without ids and times."""
    with world.factory() as session:
        [row] = session.scalars(select(TemplateSend)).all()
        message = session.get(Message, row.message_id) if row.message_id else None
        return {
            "row": (row.status, row.values, row.proposed, row.send_error),
            "message": (message.template, message.sender, message.body) if message else None,
            "templates": [(to, name) for to, name, _, _ in world.channel.templates],
            "events": [e.type for e in session.scalars(select(Event).order_by(Event.id))],
            "stage": session.get(Lead, row.lead_id).stage,
        }


@pytest.mark.parametrize("changed", [None, {"body 1": "Asha J"}])
def test_sending_through_the_api_leaves_what_the_desk_does(tmp_path, changed):
    on_desk, by_api = make_world(tmp_path / "desk"), make_world(tmp_path / "api")
    try:
        lead_id = welcomed(on_desk)
        assert welcomed(by_api) == lead_id
        [row] = rows(on_desk)
        values = {**WELCOME, **(changed or {})}
        data = {"action": "send", **{f"v:{k}": v for k, v in values.items()}}
        assert (
            on_desk.client.post(f"/leads/{lead_id}/templates/{row.id}", data=data).status_code
            == 303
        )

        body = {"values": changed} if changed else {}
        r = api(by_api, lead_id, row.id, **body)

        assert r.status_code == 200, r.text
        assert r.json()["status"] == ("sent_edited" if changed else "sent")
        assert r.json()["decided_by"] == "Riya"
        assert snapshot(by_api) == snapshot(on_desk)
        assert snapshot(by_api)["templates"] == [("lead-1", "event_welcome")]
    finally:
        on_desk.engine.dispose()
        by_api.engine.dispose()


def test_an_api_send_counts_towards_the_stages_readiness(world):
    lead_id = welcomed(world)
    [p] = proposals(world, lead_id)

    api(world, lead_id, p["id"])

    with world.factory() as session:
        [welcome] = [
            s
            for s in template_sends.stage_stats(session, world.holder.current)
            if s.stage_id == "welcome"
        ]
    assert (welcome.decided, welcome.sent_unedited) == (1, 1)


def test_dismissing_closes_it(world):
    lead_id = welcomed(world)
    [p] = proposals(world, lead_id)

    r = api(world, lead_id, p["id"], action="dismiss")

    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["decided_by"]) == ("dismissed", "Riya")
    assert proposals(world, lead_id) == []
    assert world.channel.templates == []
    again = api(world, lead_id, p["id"])
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "already_decided"
    assert again.json()["error"]["proposal"]["status"] == "dismissed"


def test_a_proposal_of_another_lead_is_not_found(world):
    lead_id = welcomed(world)
    other = world.inbound(lead="lead-2", name="Ben")
    [p] = proposals(world, lead_id)

    r = api(world, other, p["id"])

    assert r.status_code == 404
    assert r.json()["error"]["code"] == "proposal_not_found"
    assert api(world, lead_id, 999).status_code == 404


@pytest.mark.parametrize(
    ("reason", "code"), [("timeout", "send_unclear"), ("refused", "send_failed")]
)
def test_a_failed_send_keeps_the_proposal_waiting(world, reason, code):
    lead_id = welcomed(world)
    [p] = proposals(world, lead_id)
    world.channel.fail_with = reason

    r = api(world, lead_id, p["id"])

    assert r.status_code == 502
    assert r.json()["error"]["code"] == code
    [row] = rows(world)
    assert row.status == "pending" and row.send_error
    with world.factory() as session:
        assert session.scalars(select(Message).where(Message.direction == "out")).all() == []


def at_payment(world) -> int:
    """A lead whose call went well: at Payment link, having been told nothing yet (as in
    test_template_sends)."""
    lead_id = welcomed(world)
    world.client.post(f"/leads/{lead_id}/templates/{rows(world)[0].id}", data={"action": "dismiss"})
    world.inbound("Ok how do I pay?", name="Asha", n=2)
    world.draft(
        result(
            signals=[
                Signal(type="ready_to_book", strength="clear", kind=None, quote="how do I pay")
            ]
        )
    )
    world.worker_pass()
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "converted"})
    return lead_id


def test_a_person_may_send_a_payment_proposal_before_its_facts_are_seen(world):
    """As on the Desk: only automatic sending waits for the facts a paying stage needs."""
    lead_id = at_payment(world)
    with world.factory() as session:
        session.add(StageSetting(stage_id="payment", mode="auto", changed_at=world.clock()))
        session.commit()
    world.worker_pass()
    assert world.channel.templates == []  # the automatic pass waits
    [p] = proposals(world, lead_id)
    assert p["stage"] == "payment" and p["blocked_on"]

    r = api(world, lead_id, p["id"])

    assert r.status_code == 200, r.text
    [(_, name, _, _)] = world.channel.templates
    assert name == "event_payment_link"


def test_two_sends_of_one_proposal_at_once_send_once(world, monkeypatch):
    lead_id = welcomed(world)
    [p] = proposals(world, lead_id)
    channel = world.channel
    original = channel.send_template

    def slow(*args):
        time.sleep(0.3)  # the second waits on the lead's lock meanwhile
        return original(*args)

    monkeypatch.setattr(channel, "send_template", slow)
    deps = world.client.app.state.deps
    start = threading.Barrier(2)
    results = []

    def send():
        start.wait()
        with world.factory() as session:
            try:
                results.append(
                    template_sends.act_on_proposal(
                        session,
                        deps.core,
                        world.holder.current,
                        lead_id,
                        p["id"],
                        "send",
                        None,
                        by="Riya",
                        now=world.clock(),
                        changes={},
                    )[1]
                )
            except ChannelError as error:  # pragma: no cover - would be a failure
                results.append(error)

    threads = [threading.Thread(target=send) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert sorted(results) == [False, True]
    assert len(channel.templates) == 1
    [row] = rows(world)
    assert row.status == "sent"


def test_the_proposal_routes_need_a_key(world):
    lead_id = welcomed(world)
    assert world.client.get(f"/api/leads/{lead_id}/templates/proposals").status_code == 401
    assert world.client.get(f"/api/leads/{lead_id}/brief").status_code == 401
    r = world.client.post(
        f"/api/leads/{lead_id}/templates/proposals/1/send", json={"decided_by": "Riya"}
    )
    assert r.status_code == 401


def test_the_relay_lead_has_no_proposals_to_send(world):
    with world.factory() as session:
        lead_id = world.core.receive_inbound(
            session,
            channel="relay",
            external_lead_id="crm-1",
            external_message_id="m1",
            kind="text",
            body="Hi",
            received_at=world.clock(),
        ).lead_id
        session.commit()
    world.worker_pass()

    assert proposals(world, lead_id) == []


def test_auto_is_not_a_person(world):
    lead_id = welcomed(world)
    [p] = proposals(world, lead_id)

    r = api(world, lead_id, p["id"], decided_by="auto")

    assert r.status_code == 422
    assert rows(world)[0].status == "pending"
