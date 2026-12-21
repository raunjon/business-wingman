"""The chat info panel behind the ⓘ button in the chat header (BW-53)."""

from datetime import timedelta

import pytest
from world import World, result


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def _info(page):
    """The info panel's markup, so assertions don't match the thread or the reply box."""
    start = page.index('<aside class="pane-info"')
    return page[start : page.index("</aside>", start)]


def _section(panel, heading):
    """One section of the panel, from its heading to the next."""
    start = panel.index(f">{heading}</h3>")
    end = panel.find("<h3", start)
    return panel[start : end if end != -1 else len(panel)]


# ---------------------------------------------------------------- the button


def test_the_header_has_an_info_button_for_the_panel(world):
    lead_id = world.inbound()

    page = world.client.get(f"/leads/{lead_id}").text

    start = page.index('<header class="chat-head"')
    head = page[start : page.index("</header>", start)]
    assert 'id="info-toggle"' in head
    assert 'aria-controls="chat-info"' in head
    assert 'aria-label="Chat info"' in head
    assert 'aria-expanded="false"' in head
    assert 'id="chat-info"' in page


def test_the_panel_is_open_on_laptops_when_the_owner_left_it_open(world):
    lead_id = world.inbound()
    world.client.cookies.set("chat_info", "open")

    page = world.client.get(f"/leads/{lead_id}").text

    assert "info-open" in page[: page.index("<aside")]
    assert 'aria-expanded="true"' in page


def test_no_chat_open_means_no_panel(world):
    page = world.client.get("/").text

    assert 'id="chat-info"' not in page
    assert 'id="info-toggle"' not in page


# ---------------------------------------------------------------- a pending draft


def test_with_a_pending_draft_the_panel_shows_the_lead_this_reply_and_the_chat(world):
    lead_id = world.inbound(name="Asha Rao")
    world.inbound("And is it near the station?", name="Asha Rao", n=2)
    world.draft(result(categories=["price"]))

    panel = _info(world.client.get(f"/leads/{lead_id}").text)

    lead = _section(panel, "Lead")
    assert "Asha Rao" in panel
    assert "Simulator" in lead
    assert "<dt>Messages</dt><dd>2</dd>" in lead
    # The test world's leads arrive as live ones; the simulator page marks its own.
    assert "<dt>Source</dt><dd>Live</dd>" in lead
    # The lead row is stamped by the database's clock, not the world's.
    assert "<dt>First contact</dt><dd>" in lead
    assert "Window closes in 23 h" in lead

    reply = _section(panel, "This reply")
    assert '<div class="fact">' in reply
    assert "✓ Checks passed" in reply
    assert "Written by" in reply

    about = _section(panel, "About this chat")
    assert "price" in about.lower()
    assert "Priority" in about

    assert "No earlier drafts" in _section(panel, "Past drafts")


def test_failed_checks_are_listed_in_this_reply(world):
    lead_id = world.inbound()
    world.draft(result(reply="It's ₹999, see you there."))

    reply = _section(_info(world.client.get(f"/leads/{lead_id}").text), "This reply")

    assert "Checks failed" in reply
    assert '<ul class="alert">' in reply


# ---------------------------------------------------------------- only past drafts


def test_with_only_past_drafts_the_panel_lists_what_became_of_each_newest_first(world):
    lead_id = world.inbound()
    [first] = world.draft(result())
    world.client.post(f"/drafts/{first}/send")
    world.clock.at += timedelta(minutes=5)
    world.inbound("One more thing", n=2)
    [second] = world.draft(result())
    world.client.post(f"/drafts/{second}/send", data={"final_text": "Edited by me."})
    world.clock.at += timedelta(minutes=5)
    world.inbound("And another", n=3)
    world.draft(result())
    world.client.post(f"/leads/{lead_id}/handled")

    panel = _info(world.client.get(f"/leads/{lead_id}").text)

    assert "This reply" not in panel
    history = _section(panel, "Past drafts")
    handled = history.index("Handled outside the chat")
    edited = history.index("Edited, then sent")
    sent = history.index("Sent as drafted")
    assert handled < edited < sent
    assert history.count("<time") == 3


def test_a_superseded_draft_says_the_lead_wrote_again(world):
    lead_id = world.inbound()
    world.draft(result())
    world.inbound("Actually, two tickets", n=2)

    history = _section(_info(world.client.get(f"/leads/{lead_id}").text), "Past drafts")

    assert "Replaced: the lead wrote again" in history


def test_a_reply_the_owner_wrote_and_an_automatic_send_are_named(world):
    world.set_auto("price")
    lead_id = world.inbound()
    world.draft(result())
    world.inbound("Do you do refunds?", n=2)
    world.draft(result(categories=["refunds"]))
    world.client.post(f"/leads/{lead_id}/reply", data={"text": "Yes, up to a day before."})

    history = _section(_info(world.client.get(f"/leads/{lead_id}").text), "Past drafts")

    assert history.index("You replied yourself") < history.index("Sent by Wingman")


# ---------------------------------------------------------------- no drafts


def test_with_no_drafts_the_panel_shows_only_the_lead(world):
    lead_id = world.inbound(name="Bina")

    panel = _info(world.client.get(f"/leads/{lead_id}").text)

    assert "Bina" in panel
    assert "<dt>Messages</dt><dd>1</dd>" in panel
    assert "This reply" not in panel
    assert "No drafts yet" in _section(panel, "Past drafts")


def test_the_phone_based_on_line_is_gone(world):
    lead_id = world.inbound()
    world.draft(result())

    page = world.client.get(f"/leads/{lead_id}").text

    assert "Based on" not in page
