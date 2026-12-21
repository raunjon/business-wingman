"""The settings page's WhatsApp panel: how Wingman is connected, what it last heard from Meta,
and a button that asks Meta about the configured number."""

from datetime import timedelta
from html import unescape

import pytest
from test_webhook import deliver, payload, status_payload
from world import WHATSAPP_PHONE_NUMBER_ID, World, result

from wingman_leads.channels.whatsapp_cloud import CHECK_FAILURES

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


@pytest.fixture
def replied(world):
    """A lead wrote on WhatsApp and the owner's reply went out as wamid.out-1."""
    assert deliver(world, payload("text")).status_code == 200
    [draft_id] = world.draft(result())
    assert world.client.post(f"/drafts/{draft_id}/send").status_code == 303
    return draft_id


def report_line(html: str) -> str:
    start = html.index("Last delivery report")
    return html[start : html.index("</dd>", start)]


def test_a_send_alone_is_not_a_delivery_report(world, replied):
    html = panel(world.client.get("/settings").text)

    assert "Last lead message" in html
    assert "UTC" not in report_line(html)


def test_a_delivery_report_through_the_webhook_shows_and_stays(world, replied):
    assert deliver(world, status_payload("wamid.out-1", "delivered", 30)).status_code == 200

    assert "16 Dec 10:00:30 UTC" in report_line(panel(world.client.get("/settings").text))

    # Worker passes apply and clear waiting reports; the panel still knows.
    world.clock.at += timedelta(days=2)
    world.worker_pass()
    assert "16 Dec 10:00:30 UTC" in report_line(panel(world.client.get("/settings").text))


def test_the_latest_report_wins(world, replied):
    for value, seconds in (("sent", 5), ("delivered", 30), ("read", 90)):
        assert deliver(world, status_payload("wamid.out-1", value, seconds)).status_code == 200

    assert "16 Dec 10:01:30 UTC" in report_line(panel(world.client.get("/settings").text))


def test_a_report_still_waiting_for_its_message_counts(world):
    assert (
        deliver(world, status_payload("wamid.not-stored-yet", "delivered", 40)).status_code == 200
    )

    assert "16 Dec 10:00:40 UTC" in report_line(panel(world.client.get("/settings").text))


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
