"""The settings page's WhatsApp panel: how Wingman is connected, what it last heard from Meta,
and a button that asks Meta about the configured number."""

from datetime import timedelta
from html import unescape

import pytest
from world import START, WHATSAPP_PHONE_NUMBER_ID, World

from wingman_leads.channels.whatsapp_cloud import CHECK_FAILURES
from wingman_leads.db.models import DeliveryReport

LEAD = "919812345678"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, whatsapp=True)
    w.login()
    yield w
    w.engine.dispose()


@pytest.fixture
def simulator_only(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def panel(page: str) -> str:
    start = page.index('id="whatsapp-heading"')
    return unescape(page[start : page.index("</section>", start)])


def receive_whatsapp(world: World, at) -> None:
    with world.factory() as session:
        world.core.receive_inbound(
            session,
            channel="whatsapp_cloud",
            external_lead_id=LEAD,
            external_message_id="wamid.in-1",
            kind="text",
            body="How much?",
            received_at=at,
        )
        session.commit()


def test_without_whatsapp_the_panel_says_simulator_only(simulator_only):
    html = panel(simulator_only.client.get("/settings").text)

    assert "Not connected" in html
    assert "WHATSAPP_ACCESS_TOKEN" in html
    assert "Check connection" not in html


def test_connected_panel_shows_number_id_version_and_webhook_url(world):
    html = panel(world.client.get("/settings").text)

    assert "Connected" in html
    assert WHATSAPP_PHONE_NUMBER_ID in html
    assert "v23.0" in html
    assert "http://localhost:8000/webhooks/whatsapp" in html
    assert "Nothing received from WhatsApp yet" in html
    assert "Check connection" in html


def test_panel_never_shows_a_secret(world):
    html = world.client.get("/settings").text

    assert "EAAG-test-token" not in html
    assert "test-app-secret" not in html
    assert "test-verify-token" not in html


def test_panel_shows_the_last_message_and_delivery_report(world):
    receive_whatsapp(world, START)
    with world.factory() as session:
        session.add(
            DeliveryReport(
                channel="whatsapp_cloud",
                external_message_id="wamid.out-1",
                status="delivered",
                at=START + timedelta(minutes=5),
                received_at=START + timedelta(minutes=5, seconds=2),
            )
        )
        session.commit()

    html = panel(world.client.get("/settings").text)

    assert "Last lead message" in html
    assert "16 Dec 10:00:00 UTC" in html
    assert "Last delivery report" in html
    assert "16 Dec 10:05:02 UTC" in html


def test_simulator_messages_do_not_count_as_whatsapp(world):
    world.inbound()

    html = panel(world.client.get("/settings").text)

    assert "Nothing received from WhatsApp yet" in html


def test_check_connection_shows_what_meta_says(world):
    response = world.client.post("/settings/whatsapp/check")

    assert response.status_code == 200
    html = panel(response.text)
    assert "WhatsApp answered" in html
    assert "+91 98100 00000" in html
    assert "EventCo" in html
    assert "GREEN" in html
    assert world.channel.checks == 1


def test_check_connection_failure_says_what_to_do(world):
    world.channel.check_fails_with = "token"

    response = world.client.post("/settings/whatsapp/check")

    assert response.status_code == 502
    assert CHECK_FAILURES["token"] in panel(response.text)


def test_check_connection_without_whatsapp_is_refused(simulator_only):
    response = simulator_only.client.post("/settings/whatsapp/check")

    assert response.status_code == 400
    assert "isn't connected" in unescape(response.text)


def test_check_connection_needs_login(tmp_path):
    w = World(tmp_path, whatsapp=True)
    try:
        response = w.client.post("/settings/whatsapp/check")
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert w.channel.checks == 0
    finally:
        w.engine.dispose()
