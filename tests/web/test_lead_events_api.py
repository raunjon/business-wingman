"""Lead events from the business's own system (BW-73): `POST /api/leads/events` records that a
lead paid, cancelled or reached one of the path's own events, and the chat info panel shows it."""

import shutil
from datetime import timedelta

import pytest
import yaml
from sqlalchemy import func, select
from world import EVENTCO, START, World

from wingman_leads.db.models import Event, LeadEvent
from wingman_leads.knowledge.holder import KnowledgeHolder

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
EVENTS = "/api/leads/events"
INBOUND = "/api/messages/inbound"
PHONE = "919812345678"


@pytest.fixture
def folder(tmp_path):
    """EventCo's knowledge, with one event of its own: `ticket_issued`."""
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    path = yaml.safe_load((copy / "path.yaml").read_text())
    path["events"] = ["ticket_issued"]
    (copy / "path.yaml").write_text(yaml.safe_dump(path, sort_keys=False))
    return copy


@pytest.fixture
def world(tmp_path, folder):
    w = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder))
    yield w
    w.engine.dispose()


def lead_in(world: World, phone: str = PHONE) -> int:
    """A lead the business's system has passed a message in for."""
    response = world.client.post(
        INBOUND,
        json={
            "external_lead_id": phone,
            "external_message_id": f"wamid.{phone}",
            "body": "Is Saturday still on?",
            "display_name": "Asha",
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    return response.json()["lead_id"]


def event(n: int = 1, **overrides) -> dict:
    body = {
        "external_lead_id": PHONE,
        "external_event_id": f"pay-{n}",
        "event": "payment_received",
        "occurred_at": (START - timedelta(minutes=5)).isoformat(),
        "data": {"amount": 1500, "currency": "INR"},
    }
    body.update(overrides)
    return body


def post(world: World, body: dict, headers=AUTH):
    return world.client.post(EVENTS, json=body, headers=headers)


def stored(world: World) -> list[LeadEvent]:
    with world.factory() as session:
        return list(session.scalars(select(LeadEvent).order_by(LeadEvent.id)))


# ---------------------------------------------------------------- the answers


def test_a_payment_is_stored_against_the_lead(world):
    lead_id = lead_in(world)

    response = post(world, event())

    assert response.status_code == 200
    body = response.json()
    [row] = stored(world)
    assert body == {"lead_id": lead_id, "event_id": row.id, "duplicate": False}
    assert row.lead_id == lead_id
    assert row.event == "payment_received"
    assert row.external_id == "pay-1"
    assert row.occurred_at == START - timedelta(minutes=5)
    assert row.data == {"amount": 1500, "currency": "INR"}


def test_a_repeated_event_id_is_a_duplicate_and_stores_nothing_new(world):
    lead_in(world)
    first = post(world, event()).json()

    again = post(world, event(occurred_at=START.isoformat(), data={"amount": 9}))

    assert again.status_code == 200
    assert again.json() == {**first, "duplicate": True}
    [row] = stored(world)
    assert row.data == {"amount": 1500, "currency": "INR"}


def test_an_unknown_lead_is_404_lead_not_found(world):
    response = post(world, event(external_lead_id="never-heard-of"))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "lead_not_found"
    assert stored(world) == []


def test_a_lead_on_another_channel_is_not_found(world):
    # The id is the one used for the lead's messages through the API: a simulator lead with
    # the same id is someone else.
    world.inbound(lead=PHONE)

    assert post(world, event()).status_code == 404


def test_any_event_name_the_path_accepts_can_be_sent(tmp_path, folder):
    # path.yaml puts no pattern on its own events' names, so neither does the API.
    path = yaml.safe_load((folder / "path.yaml").read_text())
    path["events"] = ["Ticket-Issued", "x" * 120]
    (folder / "path.yaml").write_text(yaml.safe_dump(path, sort_keys=False))
    world = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder))
    try:
        lead_id = lead_in(world)
        assert post(world, event(1, event="Ticket-Issued")).status_code == 200
        assert post(world, event(2, event="x" * 120)).status_code == 200
        # Spelled exactly as in path.yaml.
        assert (
            post(world, event(3, event="ticket-issued")).json()["error"]["code"] == "unknown_event"
        )
        world.login()
        assert "Ticket issued" in world.client.get(f"/leads/{lead_id}").text
    finally:
        world.engine.dispose()


def test_an_event_the_path_does_not_know_is_422_unknown_event(world):
    lead_in(world)

    response = post(world, event(event="refund_issued"))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_event"
    assert "refund_issued" in response.json()["error"]["message"]
    assert stored(world) == []


@pytest.mark.parametrize("name", ["first_message", "template_sent", "outcome_positive"])
def test_wingmans_own_built_in_events_cannot_be_sent_in(world, name):
    # Wingman sees these itself; only payment_received and cancelled come from outside.
    lead_in(world)

    response = post(world, event(event=name))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_event"


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_a_missing_or_wrong_key_is_401(world, headers):
    lead_in(world)

    response = post(world, event(), headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert stored(world) == []


# ---------------------------------------------------------------- which events


@pytest.mark.parametrize("name", ["payment_received", "cancelled", "ticket_issued"])
def test_built_in_and_the_paths_own_events_are_accepted(world, name):
    lead_in(world)

    response = post(world, event(event=name))

    assert response.status_code == 200
    assert stored(world)[0].event == name


def test_an_event_taken_out_of_the_path_is_refused_after_a_reload(world, folder):
    lead_in(world)
    assert post(world, event(1, event="ticket_issued")).status_code == 200

    path = yaml.safe_load((folder / "path.yaml").read_text())
    path["events"] = []
    (folder / "path.yaml").write_text(yaml.safe_dump(path, sort_keys=False))
    assert world.holder.reload().ok

    response = post(world, event(2, event="ticket_issued"))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unknown_event"


def test_without_a_path_only_the_built_in_events_are_accepted(tmp_path, folder):
    (folder / "path.yaml").unlink()
    world = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder))
    try:
        lead_in(world)
        assert post(world, event(1, event="payment_received")).status_code == 200
        assert post(world, event(2, event="ticket_issued")).status_code == 422
    finally:
        world.engine.dispose()


# ---------------------------------------------------------------- the body


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"external_event_id": ""}, "external_event_id"),
        ({"event": ""}, "event"),
        ({"event": " "}, "event"),
        ({"occurred_at": "2026-12-16T10:00:00"}, "occurred_at"),
        ({"data": ["not", "an", "object"]}, "data"),
        ({"data": {"note": "x" * 3000}}, "data"),
        ({"extra": 1}, "extra"),
    ],
)
def test_an_invalid_body_gets_a_clear_422(world, change, field):
    lead_in(world)

    response = post(world, event(**change))

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert [p["field"] for p in error["problems"]] == [field]


@pytest.mark.parametrize(
    "missing", ["external_lead_id", "external_event_id", "event", "occurred_at"]
)
def test_every_field_but_data_is_needed(world, missing):
    lead_in(world)
    body = event()
    del body[missing]

    response = post(world, body)

    assert response.status_code == 422
    assert [p["field"] for p in response.json()["error"]["problems"]] == [missing]


def test_data_is_optional(world):
    lead_in(world)
    body = event()
    del body["data"]

    assert post(world, body).status_code == 200
    assert stored(world)[0].data is None


def test_an_event_id_used_for_another_lead_is_a_conflict(world):
    lead_in(world)
    lead_in(world, phone="919800000000")
    post(world, event())

    response = post(world, event(external_lead_id="919800000000"))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "event_id_conflict"
    assert len(stored(world)) == 1


def test_an_event_id_reused_for_another_event_is_a_conflict(world):
    lead_in(world)
    post(world, event())

    response = post(world, event(event="cancelled"))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "event_id_conflict"


def test_the_route_is_in_the_openapi_document(world):
    doc = world.client.get("/api/openapi.json", headers=AUTH).json()

    operation = doc["paths"][EVENTS]["post"]
    assert {"200", "401", "404", "409", "422"} <= set(operation["responses"])
    assert operation["requestBody"]["content"]["application/json"]["schema"]


# ---------------------------------------------------------------- the info panel


def _info(page: str) -> str:
    start = page.index('<aside class="pane-info"')
    return page[start : page.index("</aside>", start)]


def test_the_info_panel_lists_the_leads_events_with_when_they_happened(world):
    lead_id = lead_in(world)
    post(world, event(1, occurred_at="2026-12-16T09:00:00+00:00"))
    post(world, event(2, event="ticket_issued", occurred_at="2026-12-16T09:30:00+00:00"))
    world.login()

    panel = _info(world.client.get(f"/leads/{lead_id}").text)

    start = panel.index(">Events</h3>")
    section = panel[start : panel.find("<h3", start) if "<h3" in panel[start:] else len(panel)]
    # Newest first, in the business's time zone (Asia/Kolkata: +05:30).
    assert section.index("Ticket issued") < section.index("Payment received")
    assert "15:00" in section and "14:30" in section
    assert 'datetime="2026-12-16T09:30:00+00:00"' in section


def test_a_lead_without_events_has_no_events_section(world):
    lead_id = lead_in(world)
    world.login()

    panel = _info(world.client.get(f"/leads/{lead_id}").text)

    assert ">Events</h3>" not in panel


def test_wingman_posts_no_event_of_its_own_for_it(tmp_path, folder):
    # Recorded and shown only: no webhook event, and moving the lead along the path comes later.
    world = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder), events=True)
    try:
        lead_in(world)
        with world.factory() as session:
            before = session.scalar(select(func.count()).select_from(Event))

        assert post(world, event(event="cancelled")).status_code == 200

        with world.factory() as session:
            assert session.scalar(select(func.count()).select_from(Event)) == before
    finally:
        world.engine.dispose()
