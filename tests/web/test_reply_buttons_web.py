"""Reply buttons on the Desk, in the approval API and in the simulator (BW-94)."""

import pytest
from world import World, result

SLOTS = ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"]
CALL = dict(
    categories=["booking"],
    reply="We call between 11 AM and 9 PM. Which slot suits you?",
    citations=["faq:call-time"],
)
KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


@pytest.fixture
def waiting(world):
    lead_id = world.inbound("When will you call me?")
    [draft_id] = world.draft(result(**CALL))
    return lead_id, draft_id


def _card(page: str) -> str:
    start = page.index('<article class="reply-card')
    return page[start : page.index("</article>", start)]


# ---------------------------------------------------------------- the Desk


def test_the_card_shows_the_buttons_and_offers_to_leave_them_out(world, waiting):
    lead_id, draft_id = waiting

    card = _card(world.client.get(f"/leads/{lead_id}").text)

    assert 'aria-label="Buttons sent with this reply"' in card
    for slot in SLOTS:
        assert f'<li class="reply-button">{slot}</li>' in card
    assert 'name="without_buttons"' in card


def test_a_card_without_buttons_has_no_buttons_row(world):
    lead_id = world.inbound()
    world.draft(result())

    page = world.client.get(f"/leads/{lead_id}").text

    assert "reply-button" not in page
    assert "without_buttons" not in page


def test_send_from_the_desk_sends_the_buttons(world, waiting):
    lead_id, draft_id = waiting

    r = world.client.post(f"/drafts/{draft_id}/send")

    assert r.status_code == 303
    assert world.channel.sent == [("lead-1", CALL["reply"])]
    assert world.channel.buttons == [SLOTS]
    [message] = world.outbound()
    assert message.buttons == SLOTS


def test_an_edit_keeps_the_buttons(world, waiting):
    lead_id, draft_id = waiting
    composer = world.client.get(f"/leads/{lead_id}?draft=edit").text

    assert 'name="without_buttons"' in composer
    assert '<li class="reply-button">3 – 6 PM</li>' in composer
    world.client.post(f"/drafts/{draft_id}/send", data={"final_text": "Pick a slot:"})

    assert world.channel.sent == [("lead-1", "Pick a slot:")]
    assert world.channel.buttons == [SLOTS]


def test_the_owner_removes_the_buttons_before_sending(world, waiting):
    lead_id, draft_id = waiting

    world.client.post(
        f"/drafts/{draft_id}/send", data={"final_text": CALL["reply"], "without_buttons": "on"}
    )

    assert world.channel.buttons == [None]
    assert world.draft_row(draft_id).status == "sent"
    [message] = world.outbound()
    assert message.buttons is None


def _without_box(page: str) -> str:
    start = page.index('id="composer-without"')
    return page[page.rindex("<input", 0, start) : page.index(">", start)]


@pytest.mark.parametrize("ticked", [True, False])
def test_a_failed_send_keeps_the_without_buttons_choice(world, waiting, ticked):
    lead_id, draft_id = waiting
    world.channel.fail_with = "cannot_receive"
    data = {"final_text": "Pick a slot:"} | ({"without_buttons": "true"} if ticked else {})

    r = world.client.post(f"/drafts/{draft_id}/send", data=data)

    assert r.status_code == 502
    assert ("checked" in _without_box(r.text)) is ticked
    # Retrying from that page sends what the owner chose.
    world.channel.fail_with = None
    world.client.post(f"/drafts/{draft_id}/send", data=data)
    assert world.channel.buttons[-1] == (None if ticked else SLOTS)


def test_the_thread_shows_the_buttons_that_went_out(world, waiting):
    lead_id, draft_id = waiting
    world.client.post(f"/drafts/{draft_id}/send")

    page = world.client.get(f"/leads/{lead_id}").text

    assert '<ul class="msg-buttons" aria-label="Buttons">' in page
    assert '<li class="msg-button">6 – 9 PM</li>' in page


# ---------------------------------------------------------------- the approval API


def test_the_api_shows_the_drafts_buttons(world, waiting):
    _, draft_id = waiting

    body = world.client.get(f"/api/drafts/{draft_id}", headers=AUTH).json()

    assert body["buttons"] == SLOTS


def test_the_api_sends_with_the_buttons_or_without(world, waiting, tmp_path):
    _, draft_id = waiting

    r = world.client.post(
        f"/api/drafts/{draft_id}/send",
        json={"decided_by": "Priya", "without_buttons": True},
        headers=AUTH,
    )

    assert r.status_code == 200, r.text
    assert r.json()["buttons"] == SLOTS
    assert world.channel.buttons == [None]
    detail = world.client.get(f"/api/drafts/{draft_id}", headers=AUTH).json()
    assert detail["messages"][-1]["buttons"] is None


def test_the_api_sends_the_buttons_by_default(world, waiting):
    lead_id, draft_id = waiting

    world.client.post(f"/api/drafts/{draft_id}/send", json={"decided_by": "Priya"}, headers=AUTH)

    assert world.channel.buttons == [SLOTS]
    detail = world.client.get(f"/api/drafts/{draft_id}", headers=AUTH).json()
    assert detail["messages"][-1]["buttons"] == SLOTS
    page = world.client.get(f"/api/leads/{lead_id}/messages", headers=AUTH).json()
    assert page["messages"][0]["buttons"] == SLOTS  # newest first
    assert page["messages"][1]["buttons"] is None  # the lead's question


def test_the_lead_detail_shows_the_pending_drafts_buttons(world, waiting):
    lead_id, _ = waiting

    lead = world.client.get(f"/api/leads/{lead_id}", headers=AUTH).json()

    assert lead["pending_draft"]["buttons"] == SLOTS


# ---------------------------------------------------------------- the simulator


def test_simulator_round_trip(world):
    world.client.post(
        "/simulator/send", data={"lead_name": "Asha Rao", "text": "When will you call me?"}
    )
    world.queue_drafts(result(**CALL))
    world.client.post("/simulator/run-due", data={"lead": "asha-rao"})
    [draft_id] = [d.id for d in _drafts(world)]
    world.client.post(f"/drafts/{draft_id}/send")

    page = world.client.get("/simulator?lead=asha-rao").text

    for slot in SLOTS:
        assert f'name="text" value="{slot}"' in page
    assert page.count('action="/simulator/send"') >= 3

    r = world.client.post("/simulator/send", data={"lead": "asha-rao", "text": "3 – 6 PM"})

    assert r.status_code == 303
    last = _messages(world)[-1]
    assert (last.direction, last.kind, last.body) == ("in", "text", "3 – 6 PM")


def _drafts(world):
    from sqlalchemy import select

    from wingman_leads.db.models import Draft

    with world.factory() as session:
        return list(session.scalars(select(Draft).order_by(Draft.id)))


def _messages(world):
    from sqlalchemy import select

    from wingman_leads.db.models import Message

    with world.factory() as session:
        return list(session.scalars(select(Message).order_by(Message.id)))
