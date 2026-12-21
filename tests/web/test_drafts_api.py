"""The approval API: a business's own system lists drafts and sends, edits, replies to or marks
them handled, with the same rules and records as the Desk (BW-38)."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from world import REPLY, START, World, result

from wingman_leads.db.models import Event

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY, events=True)
    yield w
    w.engine.dispose()


def pending_draft(world: World, lead="lead-1", n=1, **overrides) -> tuple[int, int]:
    """A lead with one draft waiting for a person: (lead id, draft id)."""
    lead_id = world.inbound(lead=lead, n=n)
    [draft_id] = world.draft(result(**overrides))
    return lead_id, draft_id


def get(world: World, url: str, **params):
    return world.client.get(url, params=params or None, headers=AUTH)


def act(world: World, draft_id: int, action: str, body: dict, headers=AUTH):
    return world.client.post(f"/api/drafts/{draft_id}/{action}", json=body, headers=headers)


def decided_events(world: World) -> list[dict]:
    with world.factory() as session:
        return [
            e.payload
            for e in session.scalars(
                select(Event).where(Event.type == "draft.decided").order_by(Event.id)
            )
        ]


# ---------------------------------------------------------------- the key


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("get", "/api/drafts"),
        ("get", "/api/drafts/1"),
        ("post", "/api/drafts/1/send"),
        ("post", "/api/drafts/1/reply"),
        ("post", "/api/drafts/1/handled-outside"),
    ],
)
def test_every_draft_route_needs_the_key(world, method, url):
    response = getattr(world.client, method)(url)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


# ---------------------------------------------------------------- listing


def test_lists_pending_drafts_newest_first(world):
    _, first = pending_draft(world, lead="lead-1")
    world.clock.at += timedelta(minutes=1)
    lead_two, second = pending_draft(world, lead="lead-2")

    body = get(world, "/api/drafts").json()

    assert [d["id"] for d in body["drafts"]] == [second, first]
    assert body["next_cursor"] is None
    item = body["drafts"][0]
    assert item["status"] == "pending"
    assert item["reply"] == REPLY
    assert item["categories"] == ["price"]
    assert item["lead"]["id"] == lead_two
    assert item["lead"]["external_id"] == "lead-2"
    assert item["decided_by"] is None


def test_listing_defaults_to_pending_and_filters_by_status(world):
    lead_id, sent = pending_draft(world, lead="lead-1")
    assert act(world, sent, "send", {"decided_by": "Priya"}).status_code == 200
    _, waiting = pending_draft(world, lead="lead-2")

    assert [d["id"] for d in get(world, "/api/drafts").json()["drafts"]] == [waiting]
    sent_list = get(world, "/api/drafts", status="sent").json()["drafts"]
    assert [d["id"] for d in sent_list] == [sent]
    assert sent_list[0]["decided_by"] == "Priya"
    every = get(world, "/api/drafts", status="all").json()["drafts"]
    assert [d["id"] for d in every] == [waiting, sent]


def test_listing_filters_by_lead_and_since(world):
    lead_one, first = pending_draft(world, lead="lead-1")
    world.clock.at += timedelta(hours=1)
    mark = world.clock()
    _, second = pending_draft(world, lead="lead-2")

    by_lead = get(world, "/api/drafts", lead_id=lead_one).json()["drafts"]
    assert [d["id"] for d in by_lead] == [first]
    recent = get(world, "/api/drafts", since=mark.isoformat()).json()["drafts"]
    assert [d["id"] for d in recent] == [second]


def test_listing_pages_with_a_cursor(world):
    ids = [pending_draft(world, lead=f"lead-{n}")[1] for n in range(3)]

    page = get(world, "/api/drafts", limit=2).json()
    assert [d["id"] for d in page["drafts"]] == [ids[2], ids[1]]
    assert page["next_cursor"] is not None
    rest = get(world, "/api/drafts", limit=2, cursor=page["next_cursor"]).json()
    assert [d["id"] for d in rest["drafts"]] == [ids[0]]
    assert rest["next_cursor"] is None


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 201}, {"status": "nope"}, {"since": "2026-12-16T10:00:00"}],
)
def test_invalid_listing_parameters_are_422(world, params):
    response = get(world, "/api/drafts", **params)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


# ---------------------------------------------------------------- detail


def test_detail_has_what_a_person_needs_to_judge_it(world):
    lead_id, draft_id = pending_draft(
        world, needs_human=True, needs_human_reason="Asked about a refund"
    )

    body = get(world, f"/api/drafts/{draft_id}").json()

    assert body["id"] == draft_id
    assert body["reply"] == REPLY
    assert body["citations"] == ["offering:ev1"]
    assert body["categories"] == ["price"]
    assert body["needs_human"] is True
    assert body["needs_human_reason"] == "Asked about a refund"
    assert isinstance(body["check_failures"], list)
    assert body["status"] == "pending"
    assert body["decided_by"] is None and body["decided_at"] is None
    assert body["lead"]["id"] == lead_id
    [message] = body["messages"]
    assert message["direction"] == "in"
    assert message["text"] == "How much is the Saturday mixer?"


def test_detail_shows_only_the_most_recent_messages_oldest_first(world):
    world.inbound(n=1)
    for n in range(2, 26):
        world.inbound(f"message {n}", n=n)
    [draft_id] = world.draft(result())

    messages = get(world, f"/api/drafts/{draft_id}").json()["messages"]

    assert len(messages) == 20
    assert messages[-1]["text"] == "message 25"
    assert messages[0]["text"] == "message 6"


def test_detail_shows_a_message_without_text(world):
    world.inbound()
    with world.factory() as session:
        world.core.receive_inbound(
            session,
            channel="simulator",
            external_lead_id="lead-1",
            external_message_id="lead-1-photo",
            kind="other",
            body=None,
            received_at=world.clock(),
            display_name="Asha",
        )
        session.commit()
    [draft_id] = world.draft(result())

    response = get(world, f"/api/drafts/{draft_id}")

    assert response.status_code == 200
    last = response.json()["messages"][-1]
    assert (last["kind"], last["text"]) == ("other", None)


def test_unknown_draft_is_404(world):
    for response in (
        get(world, "/api/drafts/999"),
        act(world, 999, "send", {"decided_by": "Priya"}),
        act(world, 999, "reply", {"decided_by": "Priya", "text": "Hi"}),
        act(world, 999, "handled-outside", {"decided_by": "Priya"}),
    ):
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "unknown_draft"


# ---------------------------------------------------------------- send


def test_send_as_drafted(world):
    _, draft_id = pending_draft(world)

    response = act(world, draft_id, "send", {"decided_by": "Priya"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "sent"
    assert body["decided_by"] == "Priya"
    assert body["final_text"] == REPLY
    assert world.channel.sent == [("lead-1", REPLY)]
    row = world.draft_row(draft_id)
    assert (row.status, row.decided_by, row.decided_at) == ("sent", "Priya", world.clock())


def test_send_with_an_edit_is_sent_edited(world):
    _, draft_id = pending_draft(world)

    body = act(world, draft_id, "send", {"decided_by": "Priya", "text": "  It is ₹1500.  "}).json()

    assert body["status"] == "sent_edited"
    assert body["final_text"] == "It is ₹1500."
    assert world.channel.sent == [("lead-1", "It is ₹1500.")]


def test_the_decision_event_says_who_decided(world):
    _, draft_id = pending_draft(world)

    act(world, draft_id, "send", {"decided_by": "Priya"})

    [event] = decided_events(world)
    assert event["data"]["draft"]["status"] == "sent"
    assert event["data"]["draft"]["decided_by"] == "Priya"


@pytest.mark.parametrize(
    ("action", "body", "field"),
    [
        ("send", {}, "decided_by"),
        ("send", {"decided_by": "   "}, "decided_by"),
        ("send", {"decided_by": "x" * 101}, "decided_by"),
        ("send", {"decided_by": "Priya", "text": "   "}, "text"),
        ("reply", {"decided_by": "Priya"}, "text"),
        ("reply", {"decided_by": "Priya", "text": " "}, "text"),
        ("reply", {"text": "Hi"}, "decided_by"),
        ("handled-outside", {}, "decided_by"),
    ],
)
def test_invalid_action_bodies_are_422_and_change_nothing(world, action, body, field):
    _, draft_id = pending_draft(world)

    response = act(world, draft_id, action, body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert field in [p["field"] for p in response.json()["error"]["problems"]]
    assert world.draft_row(draft_id).status == "pending"
    assert world.channel.sent == []


# ---------------------------------------------------------------- refusals


def test_a_second_send_is_refused_with_who_already_decided(world):
    _, draft_id = pending_draft(world)
    act(world, draft_id, "send", {"decided_by": "Priya"})

    response = act(world, draft_id, "send", {"decided_by": "Rahul"})

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "draft_not_pending"
    assert error["draft"]["status"] == "sent"
    assert error["draft"]["decided_by"] == "Priya"
    assert error["draft"]["decided_at"] == world.clock().isoformat()
    assert len(world.channel.sent) == 1


@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("send", {"decided_by": "Priya"}),
        ("reply", {"decided_by": "Priya", "text": "Hi Asha"}),
        ("handled-outside", {"decided_by": "Priya"}),
    ],
)
def test_a_superseded_draft_is_refused_and_the_lead_is_left_alone(world, action, body):
    lead_id, draft_id = pending_draft(world)
    world.inbound("Wait, one more thing", n=2)

    response = act(world, draft_id, action, body)

    assert response.status_code == 409
    assert response.json()["error"]["draft"]["status"] == "superseded"
    assert world.channel.sent == []
    with world.factory() as session:
        from wingman_leads.db.models import Lead

        lead = session.get(Lead, lead_id)
        # The new message is still waiting for a draft.
        assert lead.draft_due_at is not None
        assert lead.handled_at is None


def test_a_closed_window_expires_the_draft(world):
    _, draft_id = pending_draft(world)
    world.clock.at = START + timedelta(hours=25)

    response = act(world, draft_id, "send", {"decided_by": "Priya"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "window_closed"
    row = world.draft_row(draft_id)
    assert row.status == "expired"
    assert world.channel.sent == []
    [event] = decided_events(world)
    assert event["data"]["draft"]["status"] == "expired"


def test_a_reply_after_the_window_closed_expires_the_draft(world):
    _, draft_id = pending_draft(world)
    world.clock.at = START + timedelta(hours=25)

    response = act(world, draft_id, "reply", {"decided_by": "Priya", "text": "Hi Asha"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "window_closed"
    assert world.draft_row(draft_id).status == "expired"
    assert world.channel.sent == []


def test_a_channel_failure_keeps_the_draft_pending(world):
    _, draft_id = pending_draft(world)
    world.channel.fail_with = "unclear"

    response = act(world, draft_id, "send", {"decided_by": "Priya"})

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "send_failed"
    row = world.draft_row(draft_id)
    assert (row.status, row.decided_by) == ("pending", None)


# ---------------------------------------------------------------- reply and handled outside


def test_reply_sends_the_persons_own_words(world):
    lead_id, draft_id = pending_draft(world)

    response = act(world, draft_id, "reply", {"decided_by": "Priya", "text": "Hi Asha! ₹1500."})

    assert response.status_code == 200
    assert response.json()["status"] == "replied_by_owner"
    assert world.channel.sent == [("lead-1", "Hi Asha! ₹1500.")]
    row = world.draft_row(draft_id)
    assert (row.status, row.decided_by) == ("replied_by_owner", "Priya")
    [message] = world.outbound()
    assert message.sender == "owner"


def test_handled_outside_sends_nothing(world):
    _, draft_id = pending_draft(world)

    response = act(world, draft_id, "handled-outside", {"decided_by": "Priya"})

    assert response.status_code == 200
    assert response.json()["status"] == "handled_outside"
    assert response.json()["decided_by"] == "Priya"
    assert world.channel.sent == []
    [event] = decided_events(world)
    assert event["data"]["draft"]["decided_by"] == "Priya"


# ---------------------------------------------------------------- the Desk and automatic sends


def test_the_desk_records_desk_as_who_decided(world):
    _, draft_id = pending_draft(world)
    world.login()

    assert world.client.post(f"/drafts/{draft_id}/send").status_code == 303

    assert world.draft_row(draft_id).decided_by == "desk"


def test_the_desk_handled_outside_records_desk(world):
    lead_id, draft_id = pending_draft(world)
    world.login()

    world.client.post(f"/leads/{lead_id}/handled")

    assert world.draft_row(draft_id).decided_by == "desk"


def test_an_automatic_send_records_auto(world):
    world.set_auto("price")
    world.inbound()

    [draft_id] = world.draft(result())

    assert world.draft_row(draft_id).decided_by == "auto"
    [event] = decided_events(world)
    assert event["data"]["draft"]["decided_by"] == "auto"


def test_openapi_lists_the_draft_routes(world):
    paths = get(world, "/api/openapi.json").json()["paths"]
    assert {
        "/api/drafts",
        "/api/drafts/{draft_id}",
        "/api/drafts/{draft_id}/send",
        "/api/drafts/{draft_id}/reply",
        "/api/drafts/{draft_id}/handled-outside",
    } <= set(paths)
