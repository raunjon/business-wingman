"""The messaging API a business's own system calls: an API key, lead messages passed in, and
messages the system sent itself recorded on the lead."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from world import DEBOUNCE, START, World, result

from wingman_leads.db.models import Draft, Lead, Message

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
INBOUND = "/api/messages/inbound"
OUTBOUND = "/api/messages/outbound"
PHONE = "919812345678"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY)
    yield w
    w.engine.dispose()


def message_in(n: int = 1, **overrides) -> dict:
    body = {
        "external_lead_id": PHONE,
        "external_message_id": f"wamid.in-{n}",
        "kind": "text",
        "body": "How much is the Saturday mixer?",
        "sent_at": START.isoformat(),
        "display_name": "Asha",
    }
    body.update(overrides)
    return body


def message_out(n: int = 1, **overrides) -> dict:
    body = {
        "external_lead_id": PHONE,
        "external_message_id": f"wamid.out-{n}",
        "text": "Hi Asha, the mixer is ₹1500.",
        "sent_at": START.isoformat(),
    }
    body.update(overrides)
    return body


def post(world: World, url: str, body: dict, headers=AUTH):
    return world.client.post(url, json=body, headers=headers)


def count(world: World, model) -> int:
    with world.factory() as session:
        return session.scalar(select(func.count()).select_from(model))


def lead(world: World) -> Lead:
    with world.factory() as session:
        return session.scalars(select(Lead)).one()


def drafts(world: World) -> list[Draft]:
    with world.factory() as session:
        return list(session.scalars(select(Draft).order_by(Draft.id)))


# ---------------------------------------------------------------- the key


def test_with_no_key_made_every_call_is_refused(tmp_path):
    world = World(tmp_path)
    try:
        assert post(world, INBOUND, message_in()).status_code == 401
        assert world.client.get("/api/openapi.json", headers=AUTH).status_code == 401
        assert count(world, Lead) == 0
    finally:
        world.engine.dispose()


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-key-wrong-key-wrong-key-wrong"},
        {"Authorization": KEY},  # no scheme
        {"Authorization": f"Basic {KEY}"},
    ],
)
def test_missing_or_wrong_key_is_refused(world, headers):
    response = post(world, INBOUND, message_in(), headers=headers)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"
    assert KEY not in response.text
    assert count(world, Lead) == 0


def test_the_key_is_checked_before_the_body_is_read(world):
    response = world.client.post(
        INBOUND, content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 401


def test_bearer_scheme_is_case_insensitive(world):
    response = post(world, INBOUND, message_in(), headers={"Authorization": f"bearer {KEY}"})
    assert response.status_code == 200


def test_the_key_is_needed_when_wingman_is_mounted_under_a_prefix(world):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    parent = FastAPI()
    parent.mount("/wingman", world.client.app)
    client = TestClient(parent)

    refused = client.post("/wingman/api/messages/inbound", json=message_in())
    allowed = client.post("/wingman/api/messages/inbound", json=message_in(), headers=AUTH)

    assert refused.status_code == 401
    assert allowed.status_code == 200
    assert count(world, Message) == 1


def test_the_key_does_not_open_the_dashboard(world):
    for path in ("/", "/leads", "/settings"):
        response = world.client.get(path, headers=AUTH)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"


def test_unknown_api_path_answers_json(world):
    response = world.client.get("/api/nothing-here", headers=AUTH)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_openapi_document(world):
    response = world.client.get("/api/openapi.json", headers=AUTH)

    assert response.status_code == 200
    doc = response.json()
    assert set(doc["paths"]) == {
        INBOUND,
        OUTBOUND,
        "/api/messages/{ref}/status",
        "/api/leads",
        "/api/leads/events",
        "/api/leads/outcomes",
        "/api/leads/templates",
        "/api/leads/conversions",
        "/api/leads/{ref}",
        "/api/leads/{ref}/messages",
        "/api/leads/{ref}/offering",
        "/api/leads/{ref}/brief",
        "/api/leads/{ref}/brief/notes",
        "/api/leads/{ref}/brief/opening",
        "/api/leads/{ref}/reply",
        "/api/leads/{ref}/handled-outside",
        "/api/leads/{ref}/templates/proposals",
        "/api/leads/{ref}/templates/proposals/{proposal_id}/send",
        "/api/leads/{ref}/templates/proposals/{proposal_id}/dismiss",
        "/api/drafts",
        "/api/drafts/{draft_id}",
        "/api/drafts/{draft_id}/send",
        "/api/drafts/{draft_id}/reply",
        "/api/drafts/{draft_id}/handled-outside",
        "/api/drafts/{draft_id}/check",
        "/api/usage",
        "/api/knowledge",
        "/api/knowledge/files/{name}",
        "/api/knowledge/entries",
        "/api/knowledge/versions",
        "/api/knowledge/versions/{version_id}",
        "/api/knowledge/versions/{version_id}/restore",
        "/api/knowledge/reload",
        "/api/knowledge/templates/refresh",
        "/api/knowledge/draft",
        "/api/knowledge/pulls",
        "/api/knowledge/draft/try",
        "/api/knowledge/draft/publish",
        "/api/offerings",
        "/api/setup/runs",
        "/api/setup/runs/{run_id}",
        "/api/setup/proposals/{proposal_id}",
        "/api/setup/proposals/{proposal_id}/items/{item}/approve",
        "/api/setup/proposals/{proposal_id}/items/{item}/reject",
        "/api/setup/proposals/{proposal_id}/approve-all",
        "/api/setup/template-drafts",
        "/api/setup/template-drafts/check",
        "/api/setup/template-drafts/{draft_id}",
        "/api/setup/template-drafts/{draft_id}/regenerate",
        "/api/setup/template-drafts/{draft_id}/approve",
        "/api/setup/template-drafts/{draft_id}/discard",
        "/api/setup/template-drafts/{draft_id}/submit",
        "/api/settings",
        "/api/settings/categories/{category_id}/mode",
        "/api/settings/stages/{stage_id}/mode",
        "/api/settings/drafting",
        "/api/settings/reply-wait",
        "/api/settings/whatsapp/check",
        "/api/settings/history",
        "/api/integration",
        "/api/metrics/conversions",
        "/api/metrics/overview",
        "/api/events",
        "/api/events/{event_id}/retry",
        "/api/admin/usage",
        "/api/admin/workspaces",
        "/api/admin/workspaces/{slug}",
        "/api/admin/workspaces/{slug}/settings",
        "/api/admin/workspaces/{slug}/keys",
        "/api/admin/workspaces/{slug}/keys/{key_id}",
        "/api/admin/workspaces/{slug}/suspend",
        "/api/admin/workspaces/{slug}/resume",
    }
    assert doc["components"]["securitySchemes"]["apiKey"]["scheme"] == "bearer"
    # Only the API: the dashboard's routes are not part of it.
    assert not any(path.startswith("/leads") for path in doc["paths"])
    inbound_body = doc["paths"][INBOUND]["post"]["requestBody"]["content"]["application/json"]
    assert inbound_body["schema"]


# ---------------------------------------------------------------- inbound


def test_inbound_text_creates_a_relay_lead_and_schedules_a_draft(world):
    response = post(world, INBOUND, message_in())

    assert response.status_code == 200
    data = response.json()
    assert data["duplicate"] is False
    stored = lead(world)
    assert data["lead_id"] == stored.id
    assert (stored.channel, stored.external_id, stored.display_name) == ("relay", PHONE, "Asha")
    assert stored.draft_due_at == START + timedelta(seconds=DEBOUNCE)
    with world.factory() as session:
        message = session.get(Message, data["message_id"])
        assert (message.direction, message.kind, message.sender) == ("in", "text", "lead")
        assert message.external_id == "wamid.in-1"
        assert message.body == "How much is the Saturday mixer?"
        assert message.created_at == START


def test_repeat_inbound_answers_the_same_ids_as_a_duplicate(world):
    first = post(world, INBOUND, message_in()).json()
    second = post(world, INBOUND, message_in())

    assert second.status_code == 200
    assert second.json() == {
        "lead_id": first["lead_id"],
        "message_id": first["message_id"],
        "duplicate": True,
    }
    assert count(world, Message) == 1


def test_a_burst_becomes_one_draft(world):
    post(world, INBOUND, message_in(1, body="Hi"))
    world.clock.at += timedelta(seconds=5)
    last = post(
        world,
        INBOUND,
        message_in(2, body="How much is the mixer?", sent_at=world.clock().isoformat()),
    ).json()

    world.draft(result())

    [draft] = drafts(world)
    assert draft.status == "pending"
    assert draft.covers_up_to_message_id == last["message_id"]


def test_inbound_supersedes_a_waiting_draft(world):
    post(world, INBOUND, message_in(1))
    world.draft(result())
    post(
        world,
        INBOUND,
        message_in(2, body="Also, is parking free?", sent_at=world.clock().isoformat()),
    )

    assert [d.status for d in drafts(world)] == ["superseded"]


def test_inbound_other_is_stored_with_its_label_for_a_person(world):
    data = post(world, INBOUND, message_in(kind="other", label="image", body=None)).json()

    with world.factory() as session:
        message = session.get(Message, data["message_id"])
        assert (message.kind, message.body) == ("other", "[image]")


def test_inbound_without_a_time_is_received_now(world):
    world.clock.at = START + timedelta(minutes=3)
    body = message_in()
    del body["sent_at"]
    data = post(world, INBOUND, body).json()

    with world.factory() as session:
        assert session.get(Message, data["message_id"]).created_at == world.clock()


def test_inbound_from_the_future_counts_as_now(world):
    future = START + timedelta(days=2)
    data = post(world, INBOUND, message_in(sent_at=future.isoformat())).json()

    with world.factory() as session:
        assert session.get(Message, data["message_id"]).created_at == START
    assert lead(world).draft_due_at == START + timedelta(seconds=DEBOUNCE)


def test_a_message_id_reused_for_another_lead_is_a_conflict(world):
    post(world, INBOUND, message_in())
    response = post(world, INBOUND, message_in(external_lead_id="447700900123"))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "message_id_conflict"
    assert count(world, Lead) == 1


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"body": None}, "body"),
        ({"body": "   "}, "body"),
        ({"kind": "image"}, "kind"),
        ({"external_lead_id": ""}, "external_lead_id"),
        ({"external_message_id": "x" * 256}, "external_message_id"),
        ({"sent_at": "2026-12-16T10:00:00"}, "sent_at"),  # no time zone
        ({"label": "Not A Label!"}, "label"),
        ({"surprise": 1}, "surprise"),
    ],
)
def test_invalid_inbound_gets_a_clear_422(world, change, field):
    body = message_in()
    body.update(change)
    response = post(world, INBOUND, body)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert field in error["message"]
    assert any(field in problem["field"] for problem in error["problems"])
    assert count(world, Lead) == 0


def test_malformed_json_gets_a_422(world):
    response = world.client.post(
        INBOUND, content=b"{not json", headers={**AUTH, "Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


def test_invalid_outbound_gets_a_clear_422(world):
    response = post(world, OUTBOUND, message_out(text=""))

    assert response.status_code == 422
    assert "text" in response.json()["error"]["message"]


def test_a_conflict_stored_concurrently_is_still_refused(world):
    """Another request stores the id between the pre-check and the store (a Postgres race)."""
    from wingman_leads.web.api import ApiError, _store

    with world.factory() as session:

        def racing_store():
            # The concurrent inbound request commits first...
            world.core.receive_inbound(
                session,
                channel="relay",
                external_lead_id=PHONE,
                external_message_id="wamid.race",
                kind="text",
                body="Hi",
                received_at=START,
            )
            # ...then this outbound request takes the lock and finds the id taken.
            return world.core.record_outbound(
                session,
                channel="relay",
                external_lead_id=PHONE,
                external_message_id="wamid.race",
                text="Hello",
                sent_at=START,
            )

        with pytest.raises(ApiError) as caught:
            _store(session, 1, "out", PHONE, "wamid.race", racing_store)

    assert caught.value.status == 409
    assert count(world, Message) == 0


def test_an_id_taken_concurrently_by_another_lead_is_a_conflict_not_a_failure(world):
    """Two requests for different leads pass every check; the database's unique id refuses
    the second."""
    from sqlalchemy.exc import IntegrityError

    from wingman_leads.web.api import ApiError, _store

    with world.factory() as other:
        world.core.receive_inbound(
            other,
            channel="relay",
            external_lead_id="someone-else",
            external_message_id="wamid.race",
            kind="text",
            body="Hi",
            received_at=START,
        )
        other.commit()

    def refused_store():
        raise IntegrityError("INSERT INTO messages", {}, Exception("unique"))

    with world.factory() as session, pytest.raises(ApiError) as caught:
        _store(session, 1, "in", PHONE, "wamid.race", refused_store)

    assert caught.value.status == 409
    assert caught.value.code == "message_id_conflict"


# ---------------------------------------------------------------- outbound


def test_outbound_marks_a_waiting_draft_replied_by_owner(world):
    post(world, INBOUND, message_in())
    world.draft(result())
    world.clock.at += timedelta(minutes=2)

    response = post(world, OUTBOUND, message_out(sent_at=world.clock().isoformat()))

    assert response.status_code == 200
    [draft] = drafts(world)
    assert draft.status == "replied_by_owner"
    assert draft.decided_at == world.clock()
    stored = lead(world)
    with world.factory() as session:
        message = session.get(Message, response.json()["message_id"])
        assert (message.direction, message.sender, message.kind) == ("out", "api", "text")
        assert message.body == "Hi Asha, the mixer is ₹1500."
        assert message.external_id == "wamid.out-1"
        latest_in = session.scalar(select(func.max(Message.id)).where(Message.direction == "in"))
    assert stored.resolved_up_to_message_id == latest_in
    assert stored.draft_due_at is None


def test_outbound_before_the_draft_is_written_cancels_it(world):
    post(world, INBOUND, message_in())
    world.clock.at += timedelta(seconds=5)
    post(world, OUTBOUND, message_out(sent_at=world.clock().isoformat()))

    assert world.draft(result()) == []
    assert drafts(world) == []


def test_outbound_older_than_the_leads_last_message_leaves_it_waiting(world):
    post(world, INBOUND, message_in(1))
    world.clock.at += timedelta(minutes=1)
    post(world, INBOUND, message_in(2, body="Is parking free?", sent_at=world.clock().isoformat()))
    # The system reports late a message it sent before the lead's second one.
    post(world, OUTBOUND, message_out(sent_at=(START + timedelta(seconds=30)).isoformat()))

    stored = lead(world)
    assert stored.draft_due_at is not None
    world.draft(result())
    assert [d.status for d in drafts(world)] == ["pending"]
    with world.factory() as session:
        first_in = session.scalar(select(Message.id).where(Message.external_id == "wamid.in-1"))
    assert lead(world).resolved_up_to_message_id == first_in


def test_outbound_is_idempotent(world):
    post(world, INBOUND, message_in())
    first = post(world, OUTBOUND, message_out()).json()
    second = post(world, OUTBOUND, message_out())

    assert second.status_code == 200
    assert second.json() == {**first, "duplicate": True}
    assert len(world.outbound()) == 1


def test_outbound_template_keeps_its_name_and_shows_in_the_conversation(world):
    lead_id = post(world, INBOUND, message_in()).json()["lead_id"]
    post(world, OUTBOUND, message_out(template="mixer_offer", text="Hi Asha! Tickets are ₹1500."))

    [message] = world.outbound()
    assert message.template == "mixer_offer"
    world.login()
    page = world.client.get(f"/leads/{lead_id}").text
    assert "Hi Asha! Tickets are ₹1500." in page
    assert "mixer_offer" in page
    assert "Your system" in page


def test_outbound_to_a_new_contact_creates_the_lead_without_a_draft(world):
    response = post(world, OUTBOUND, message_out(display_name="Asha"))

    assert response.status_code == 200
    stored = lead(world)
    assert (stored.channel, stored.external_id, stored.display_name) == ("relay", PHONE, "Asha")
    assert stored.draft_due_at is None
    assert stored.last_inbound_at is None


def test_outbound_does_not_touch_the_reply_window(world):
    post(world, INBOUND, message_in())
    world.clock.at += timedelta(hours=1)
    post(world, OUTBOUND, message_out(sent_at=world.clock().isoformat()))

    assert lead(world).last_inbound_at == START


def test_an_inbound_message_id_cannot_be_recorded_as_outbound(world):
    post(world, INBOUND, message_in())
    response = post(world, OUTBOUND, message_out(external_message_id="wamid.in-1"))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "message_id_conflict"


# ---------------------------------------------------------------- replies to relay leads


def test_a_reply_to_a_relay_lead_is_not_sent_yet_and_says_why(world):
    lead_id = post(world, INBOUND, message_in()).json()["lead_id"]
    [draft_id] = world.draft(result())
    world.login()

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.status_code == 502
    assert "your own system" in response.text
    assert world.outbound() == []
    assert world.draft_row(draft_id).status == "pending"
    assert world.draft_row(draft_id).lead_id == lead_id


def test_api_requests_are_never_logged_with_their_text(world, caplog):
    caplog.set_level("DEBUG")
    post(world, INBOUND, message_in(body="my secret plan"))
    assert "my secret plan" not in caplog.text
    assert PHONE not in caplog.text
    assert json.dumps(KEY) not in caplog.text and KEY not in caplog.text


# ---------------------------------------------------------------- relay sends and statuses


RELAY_URL = "https://operator.example.com/wingman/send"
RELAY_SECRET = "relay-secret-0123456789abcdef0123456789"


@pytest.fixture
def relayed(tmp_path):
    """A world whose relay accepts every reply and answers a new id for each."""
    import httpx

    from wingman_leads.channels.relay import RelayChannel

    requests: list = []

    def accept(request):
        requests.append(request)
        return httpx.Response(200, json={"message_id": f"wamid.relayed-{len(requests)}"})

    channel = RelayChannel(
        RELAY_URL, RELAY_SECRET, client=httpx.Client(transport=httpx.MockTransport(accept))
    )
    w = World(tmp_path, api_key=KEY, relay=channel)
    w.relay_requests = requests
    yield w
    w.engine.dispose()


def approved_reply(world: World) -> tuple[int, int]:
    """A relay lead whose drafted reply the owner sent: (lead id, sent message id)."""
    lead_id = post(world, INBOUND, message_in()).json()["lead_id"]
    [draft_id] = world.draft(result())
    world.login()
    assert world.client.post(f"/drafts/{draft_id}/send").status_code == 303
    [message] = world.outbound()
    return lead_id, message.id


def status(world: World, ref, body: dict, by: str | None = None):
    params = {"by": by} if by else None
    return world.client.post(f"/api/messages/{ref}/status", json=body, headers=AUTH, params=params)


def test_an_approved_reply_goes_to_the_relay_once_and_stores_its_id(relayed):
    lead_id, message_id = approved_reply(relayed)

    assert len(relayed.relay_requests) == 1
    sent = json.loads(relayed.relay_requests[0].content)
    assert sent["lead"] == {"external_id": PHONE, "wingman_id": lead_id}
    assert sent["text"] == result().reply
    [message] = relayed.outbound()
    assert (message.channel, message.external_id) == ("relay", "wamid.relayed-1")
    assert message.delivery_status == "sent"


def test_status_by_the_systems_id_moves_forward_only(relayed):
    _, message_id = approved_reply(relayed)

    assert status(relayed, "wamid.relayed-1", {"status": "read"}, by="external_id").json() == {
        "message_id": message_id,
        "delivery_status": "read",
    }
    late = status(relayed, "wamid.relayed-1", {"status": "delivered"}, by="external_id")

    assert late.status_code == 200
    assert late.json()["delivery_status"] == "read"


def test_status_by_wingmans_id(relayed):
    _, message_id = approved_reply(relayed)

    response = status(relayed, message_id, {"status": "delivered"})

    assert response.status_code == 200
    assert relayed.outbound()[0].delivery_status == "delivered"


def test_a_failed_reply_reopens_the_lead_and_alerts_the_owner_once(relayed):
    lead_id, message_id = approved_reply(relayed)
    failed = {"status": "failed", "error_code": 131026, "error": "Message undeliverable"}

    status(relayed, message_id, failed)
    status(relayed, message_id, failed)

    [message] = relayed.outbound()
    assert message.delivery_status == "failed"
    assert message.delivery_error_code == 131026
    assert [d.status for d in drafts(relayed)][-1] == "pending"
    alerts = [n for n in relayed.notifier.sent if "wasn't delivered" in n[1]]
    assert len(alerts) == 1
    assert alerts[0][2].endswith(f"/leads/{lead_id}")


def test_status_for_an_id_not_stored_yet_waits(relayed):
    response = status(relayed, "wamid.not-yet", {"status": "delivered"}, by="external_id")

    assert response.status_code == 200
    assert response.json() == {"message_id": None, "delivery_status": None}


@pytest.mark.parametrize("ref", ["999", "abc"])
def test_status_for_an_unknown_wingman_id_is_404(relayed, ref):
    response = status(relayed, ref, {"status": "delivered"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_message"


def test_status_for_a_message_not_handed_to_the_system_is_404(relayed):
    relayed.inbound()  # a simulator lead
    relayed.draft(result())
    relayed.login()
    [draft] = [d for d in drafts(relayed) if d.status == "pending"]
    relayed.client.post(f"/drafts/{draft.id}/send")
    [message] = relayed.outbound()

    assert status(relayed, message.id, {"status": "read"}).status_code == 404


def test_invalid_status_is_422(relayed):
    _, message_id = approved_reply(relayed)
    assert status(relayed, message_id, {"status": "lost"}).status_code == 422


def test_status_needs_the_key(relayed):
    response = relayed.client.post("/api/messages/1/status", json={"status": "read"})
    assert response.status_code == 401


def test_the_owner_replying_twice_the_same_way_is_one_message(tmp_path):
    """Same reply, nothing new from the lead: same key, the receiver answers the same id."""
    import httpx

    from wingman_leads.channels.relay import RelayChannel

    ids: dict[str, str] = {}

    def honour(request):
        key = json.loads(request.content)["idempotency_key"]
        ids.setdefault(key, f"wamid.{len(ids) + 1}")
        return httpx.Response(200, json={"message_id": ids[key]})

    channel = RelayChannel(
        RELAY_URL, RELAY_SECRET, client=httpx.Client(transport=httpx.MockTransport(honour))
    )
    w = World(tmp_path, api_key=KEY, relay=channel)
    try:
        lead_id = post(w, INBOUND, message_in()).json()["lead_id"]
        w.login()
        for _ in range(2):
            response = w.client.post(f"/leads/{lead_id}/reply", data={"text": "Call you at 5?"})
            assert response.status_code == 303
        assert len(w.outbound()) == 1
    finally:
        w.engine.dispose()


def test_openapi_describes_the_event_webhooks(world):
    document = world.client.get("/api/openapi.json", headers=AUTH).json()

    assert set(document["webhooks"]) == {
        "lead.created",
        "message.received",
        "message.sent",
        "message.status_changed",
        "draft.needs_approval",
        "draft.decided",
        "lead.insight",
        "lead.interest_changed",
        "lead.stage_changed",
        "lead.outcome_recorded",
        "lead.converted",
        "knowledge.changed",
        "knowledge.synced",
        "knowledge.draft_changed",
        "knowledge.published",
        "setup.proposal_ready",
        "template.status_changed",
        "settings.changed",
        "workspace.budget_reached",
    }
    headers = {p["name"] for p in document["webhooks"]["message.sent"]["post"]["parameters"]}
    assert "X-Wingman-Signature-256" in headers
