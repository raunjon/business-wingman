"""The approval queue and lead pages, driven through the web app like the owner's phone would.

Drafts come from the real worker with `FakeDrafter`, sent over a recording simulator channel.
"""

from datetime import timedelta

import pytest
from markupsafe import escape
from world import REPLY, World, result

from wingman_leads.channels.base import SEND_FAILURES


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


@pytest.fixture
def waiting(world):
    """Asha asked about the price; a draft waits for the owner."""
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    return lead_id, draft_id


# ---------------------------------------------------------------- login


def test_simulator_replies_show_as_delivered(world, waiting):
    lead_id, draft_id = waiting
    world.client.post(f"/drafts/{draft_id}/send")

    page = world.client.get(f"/leads/{lead_id}").text

    assert 'class="delivery delivery-delivered"' in page
    assert 'aria-label="Delivered"' in page


def test_requires_login(tmp_path):
    w = World(tmp_path)
    for path in ("/", "/leads/1"):
        response = w.client.get(path)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
    for path in ("/drafts/1/send", "/leads/1/reply", "/leads/1/handled"):
        assert w.client.post(path, data={"text": "x"}).status_code == 303
    assert w.channel.sent == []
    w.engine.dispose()


# ---------------------------------------------------------------- queue


def test_empty_queue(world):
    response = world.client.get("/")
    assert response.status_code == 200
    assert "No chats yet" in response.text


def test_queue_shows_pending_draft(world, waiting):
    lead_id, _ = waiting
    world.clock.at += timedelta(minutes=5)

    response = world.client.get("/")

    assert response.status_code == 200
    assert "Asha" in response.text
    assert "price" in response.text
    # The draft, with its price marked as a checked fact (BW-51).
    assert " Mixer is <mark" in response.text
    assert ">₹1500<" in response.text
    assert ", one drink included." in response.text
    assert f'href="/leads/{lead_id}"' in response.text
    assert "5 min" in response.text


def test_queue_shows_why_it_needs_the_owner(world):
    world.inbound("Is it safe to come alone?")
    world.draft(
        result(
            categories=["safety"],
            reply="Many guests come alone.",
            citations=["faq:coming-alone"],
            needs_human=True,
            needs_human_reason="Asks about personal safety",
        )
    )

    text = world.client.get("/").text

    assert "Asks about personal safety" in text
    assert "&#39;safety&#39; is sensitive" in text or "'safety' is sensitive" in text


def test_queue_is_oldest_first(world):
    world.inbound(lead="lead-1", name="Asha")
    world.draft(result())
    world.inbound(lead="lead-2", name="Bina")
    world.draft(result())

    text = world.client.get("/").text

    assert text.index("Asha") < text.index("Bina")


def test_high_priority_comes_first_then_oldest_first(world):
    # Asha and Bina wait with plain drafts; Cara's, the newest, is about safety (sensitive).
    world.inbound(lead="lead-1", name="Asha")
    world.draft(result())
    world.inbound(lead="lead-2", name="Bina")
    world.draft(result())
    world.inbound("Is it safe to come alone?", lead="lead-3", name="Cara")
    world.draft(result(categories=["safety"], reply="Many guests come alone."))

    text = world.client.get("/").text

    assert text.index("Cara") < text.index("Asha") < text.index("Bina")
    assert "High priority" in text
    assert "It&#39;s about a sensitive topic" in text
    # The page opens on the first in the list.
    assert "<h2>Cara</h2>" in text


def test_queue_shows_a_drafter_error(world):
    world.inbound()
    world.draft("refused", "refused")

    text = world.client.get("/").text

    assert "Asha" in text
    assert "refused" in text


def test_queue_labels_the_suggested_reply(world, waiting):
    assert "Suggested by Wingman" in world.client.get("/").text


def test_queue_without_reply_asks_owner_to_write(world):
    world.inbound()
    world.draft("refused", "refused")

    assert "No draft" in world.client.get("/").text


def test_routing_failures_are_notes_not_alerts(world):
    world.inbound("Is it safe to come alone?")
    world.draft(
        result(
            categories=["safety"],
            reply="Many guests come alone.",
            citations=["faq:coming-alone"],
            needs_human=True,
            needs_human_reason="Asks about personal safety",
        )
    )

    text = world.client.get("/").text

    assert 'class="note"' in text
    assert 'class="alert"' not in text


def test_fact_failures_are_alerts(world):
    world.inbound()
    world.draft(result(reply="It is ₹999.", citations=["offering:ev1"]))

    text = world.client.get("/").text

    assert 'class="alert"' in text
    assert "₹999" in text


def test_queue_hides_knowledge_version(world, waiting):
    assert "Knowledge version" not in world.client.get("/").text


# ---------------------------------------------------------------- lead page


def test_lead_page_offers_the_draft_as_a_reply_card(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.get(f"/leads/{lead_id}")

    assert response.status_code == 200
    text = response.text
    assert "How much is the Saturday mixer?" in text
    # The cited entry by its name, not only its id.
    assert "Saturday Mixer, Bandra" in text
    assert "Reply to Asha" in text
    # One send form, the card's: it sends the draft as drafted, so it carries no text.
    assert text.count(f'action="/drafts/{draft_id}/send"') == 1
    assert 'name="final_text"' not in text
    # The composer below is for the owner's own words, empty.
    assert f'action="/leads/{lead_id}/reply"' in text
    assert "></textarea>" in text
    assert f'action="/leads/{lead_id}/handled"' in text


def test_lead_page_composer_without_reply_posts_own_reply(world):
    lead_id = world.inbound()
    world.draft("refused", "refused")

    text = world.client.get(f"/leads/{lead_id}").text

    assert f'action="/leads/{lead_id}/reply"' in text
    assert 'name="text"' in text
    assert "/send" not in text


def test_send_unchanged_from_composer_counts_as_sent(world, waiting):
    _, draft_id = waiting

    world.client.post(f"/drafts/{draft_id}/send", data={"final_text": REPLY})

    assert world.draft_row(draft_id).status == "sent"


def test_blank_composer_is_refused(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/drafts/{draft_id}/send", data={"final_text": "   "})

    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}?error=empty"
    assert world.channel.sent == []
    assert world.draft_row(draft_id).status == "pending"


def test_lead_page_shows_failed_checks_in_plain_words(world):
    lead_id = world.inbound()
    world.draft(result(reply="It is ₹999.", citations=["offering:ev1"]))

    text = world.client.get(f"/leads/{lead_id}").text

    assert "₹999" in text
    assert "Checks failed" in text


def test_lead_page_unknown_lead_is_404(world):
    assert world.client.get("/leads/999").status_code == 404


def test_lead_page_window_closed_hides_send(world, waiting):
    lead_id, draft_id = waiting
    world.clock.at += timedelta(hours=25)

    text = world.client.get(f"/leads/{lead_id}").text

    assert "24-hour" in text
    assert f'action="/drafts/{draft_id}/send"' not in text
    assert f'action="/leads/{lead_id}/reply"' not in text
    # The owner can still clear it from the queue.
    assert f'action="/leads/{lead_id}/handled"' in text


# ---------------------------------------------------------------- actions


def test_send_from_dashboard(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/drafts/{draft_id}/send")

    # Sending keeps the owner in the chat, where the reply now shows (BW-62).
    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}"
    assert REPLY in world.client.get(response.headers["location"]).text
    assert world.draft_row(draft_id).status == "sent"
    assert [m.body for m in world.outbound()] == [REPLY]
    assert world.channel.sent == [("lead-1", REPLY)]
    # Answered: off the waiting group, still in the list under Recent.
    page = world.client.get("/").text
    assert "Nothing waiting" in page
    assert page.index("Recent") < page.index("Asha", page.index("Recent"))


def test_edit_from_dashboard(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(
        f"/drafts/{draft_id}/send", data={"final_text": "₹1500, see you Saturday!"}
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}"
    draft = world.draft_row(draft_id)
    assert draft.status == "sent_edited"
    assert draft.final_text == "₹1500, see you Saturday!"
    assert world.channel.sent == [("lead-1", "₹1500, see you Saturday!")]


def test_reply_myself_from_dashboard(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "Call me?"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}"
    assert "Call me?" in world.client.get(response.headers["location"]).text
    assert world.draft_row(draft_id).status == "replied_by_owner"
    assert world.channel.sent == [("lead-1", "Call me?")]


def test_reply_myself_empty_is_refused(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "  "})

    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}?error=empty"
    assert world.draft_row(draft_id).status == "pending"
    assert world.channel.sent == []


def test_handled_from_dashboard(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/leads/{lead_id}/handled")

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert world.draft_row(draft_id).status == "handled_outside"
    assert world.channel.sent == []
    assert "Nothing waiting" in world.client.get("/").text


def test_send_superseded_shows_error(world, waiting):
    lead_id, draft_id = waiting
    # The lead writes again before the owner taps Send on the old draft.
    world.inbound("Also, is there parking?", n=2)

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}?error=superseded"
    assert world.channel.sent == []
    page = world.client.get(response.headers["location"])
    assert "wrote again" in page.text
    assert 'role="alert"' in page.text


def test_send_after_window_closed_shows_error(world, waiting):
    lead_id, draft_id = waiting
    world.clock.at += timedelta(hours=25)

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.headers["location"] == f"/leads/{lead_id}?error=window_closed"
    assert world.draft_row(draft_id).status == "expired"
    assert world.channel.sent == []
    assert "24-hour" in world.client.get(response.headers["location"]).text


def test_reply_after_window_closed_shows_error(world, waiting):
    lead_id, _ = waiting
    world.clock.at += timedelta(hours=25)

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "Hi"})

    assert response.headers["location"] == f"/leads/{lead_id}?error=window_closed"
    assert world.channel.sent == []


def test_send_twice_shows_already_sent(world, waiting):
    lead_id, draft_id = waiting
    world.client.post(f"/drafts/{draft_id}/send")

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.headers["location"] == f"/leads/{lead_id}?error=already_decided"
    assert len(world.channel.sent) == 1
    assert "already" in world.client.get(response.headers["location"]).text


def test_unknown_draft_or_lead_is_404(world):
    assert world.client.post("/drafts/999/send").status_code == 404
    assert world.client.post("/leads/999/reply", data={"text": "hi"}).status_code == 404
    assert world.client.post("/leads/999/handled").status_code == 404


def test_unknown_error_code_is_ignored(world, waiting):
    lead_id, _ = waiting
    response = world.client.get(f"/leads/{lead_id}?error=<script>")
    assert response.status_code == 200
    assert "<script>" not in response.text


# ---------------------------------------------------------------- navigation


def test_nav_shows_waiting_count(world, waiting):
    settings = world.client.get("/settings").text
    knowledge = world.client.get("/knowledge").text

    assert '<span class="count">1</span>' in settings
    assert '<a href="/" class="nav-link">Chats' in knowledge


def test_nav_marks_the_current_page(world):
    text = world.client.get("/settings").text

    assert '<a href="/settings" class="nav-link" aria-current="page">' in text


def test_nav_hides_zero_count(world):
    assert 'class="count"' not in world.client.get("/").text


# ---------------------------------------------------------------- review fixes


def test_multiline_draft_sent_unchanged_counts_as_sent(world):
    world.inbound()
    [draft_id] = world.draft(result(reply="Hi Asha!\nThe mixer is ₹1500."))

    # Browsers submit a textarea's line breaks as CRLF.
    world.client.post(
        f"/drafts/{draft_id}/send", data={"final_text": "Hi Asha!\r\nThe mixer is ₹1500."}
    )

    assert world.draft_row(draft_id).status == "sent"
    assert world.channel.sent == [("lead-1", "Hi Asha!\nThe mixer is ₹1500.")]


def test_settings_title_is_plain(world):
    assert "<title>Settings · Wingman</title>" in world.client.get("/settings").text


def test_superseded_send_keeps_the_owners_text(world, waiting):
    lead_id, draft_id = waiting
    world.inbound("Also, is there parking?", n=2)

    response = world.client.post(
        f"/drafts/{draft_id}/send", data={"final_text": "My own careful answer"}
    )

    # The page comes back with the new message and the owner's words still in the box.
    assert response.status_code == 409
    assert world.channel.sent == []
    assert "wrote again" in response.text
    assert "Also, is there parking?" in response.text
    assert "My own careful answer</textarea>" in response.text


# ---------------------------------------------------------------- channel failures (BW-29)


def test_reply_that_whatsapp_refuses_shows_the_sentence_and_keeps_the_text(world, waiting):
    lead_id, draft_id = waiting
    world.channel.fail_with = "cannot_receive"

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "Call me at 6?"})

    assert response.status_code == 502
    assert "can&#39;t receive the message" in response.text
    assert 'role="alert"' in response.text
    assert "Call me at 6?</textarea>" in response.text
    assert world.outbound() == []
    assert world.draft_row(draft_id).status == "pending"


def test_draft_send_that_whatsapp_refuses_keeps_the_draft_pending(world, waiting):
    lead_id, draft_id = waiting
    world.channel.fail_with = "token"

    response = world.client.post(
        f"/drafts/{draft_id}/send", data={"final_text": "₹1500, see you Saturday!"}
    )

    assert response.status_code == 502
    assert "WHATSAPP_ACCESS_TOKEN" in response.text
    assert "₹1500, see you Saturday!</textarea>" in response.text
    assert world.outbound() == []
    assert world.draft_row(draft_id).status == "pending"
    # Fixed (say the token renewed), the same draft can still be sent.
    world.channel.fail_with = None
    assert world.client.post(f"/drafts/{draft_id}/send").status_code == 303
    assert world.draft_row(draft_id).status == "sent"


def test_draft_sent_as_drafted_that_fails_keeps_the_draft_in_the_box(world, waiting):
    _, draft_id = waiting
    world.channel.fail_with = "timeout"

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.status_code == 502
    assert "can&#39;t tell whether the message was sent" in response.text
    assert f"{REPLY}</textarea>" in response.text


@pytest.mark.parametrize("reason", sorted(SEND_FAILURES))
def test_every_send_failure_reads_as_a_sentence(world, waiting, reason):
    lead_id, _ = waiting
    world.channel.fail_with = reason

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "Hi"})

    assert response.status_code == 502
    assert escape(SEND_FAILURES[reason]) in response.text


def test_automatic_send_that_failed_warns_on_the_lead_page(world):
    world.channel.fail_with = "timeout"
    world.set_auto("price")
    lead_id = world.inbound()
    [draft_id] = world.draft(result())

    assert world.draft_row(draft_id).status == "pending"
    page = world.client.get(f"/leads/{lead_id}").text
    warning = page.find("Wingman tried to send this reply automatically.")
    assert "can&#39;t tell whether the message was sent" in page
    # Beside the reply box, not in the facts pane (hidden below laptop width), and only once.
    assert -1 < warning < page.index(f'action="/drafts/{draft_id}/send"')
    assert page.count("Wingman tried to send this reply automatically.") == 1
    assert '<p class="banner banner-error" role="alert">Wingman tried to send' in page
    # Sending failed; the checks didn't.
    assert "Checks failed" not in page
    assert "✓ Checks passed" in page


# ---------------------------------------------------------------- desk (BW-27)


def test_desk_lists_other_waiting_leads(world):
    asha = world.inbound(lead="lead-1", name="Asha")
    world.draft(result())
    bina = world.inbound("Do you do events in Pune?", lead="lead-2", name="Bina")
    world.draft(result())

    text = world.client.get(f"/leads/{asha}").text

    assert f'href="/leads/{bina}"' in text
    assert "Do you do events in Pune?" in text
    assert "mode-lead" in text


def test_queue_opens_the_oldest_lead(world):
    world.inbound(lead="lead-1", name="Asha")
    [asha_draft] = world.draft(result())
    world.inbound(lead="lead-2", name="Bina")
    world.draft(result())

    text = world.client.get("/").text

    assert f'action="/drafts/{asha_draft}/send"' in text
    assert "mode-list" in text


def test_empty_queue_points_to_the_simulator(world):
    text = world.client.get("/").text

    assert "No chats yet" in text
    assert 'href="/simulator"' in text


def test_desk_shows_facts_used(world, waiting):
    lead_id, _ = waiting

    text = world.client.get(f"/leads/{lead_id}").text

    assert ">This reply</h3>" in text
    assert "Saturday Mixer, Bandra" in text
    assert "Sat 19 Dec, 7 PM" in text
    assert "₹1500" in text
    assert "Checks passed" in text


def test_failed_checks_replace_checks_passed(world):
    lead_id = world.inbound()
    world.draft(result(reply="It is ₹999.", citations=["offering:ev1"]))

    text = world.client.get(f"/leads/{lead_id}").text

    assert "Checks failed" in text
    assert "Checks passed" not in text


def test_unknown_citation_still_renders(world):
    lead_id = world.inbound()
    world.draft(result(citations=["faq:nope"]))

    response = world.client.get(f"/leads/{lead_id}")

    assert response.status_code == 200
    assert "not in the knowledge files" in response.text


def test_list_preview_for_non_text(world):
    with world.factory() as session:
        world.core.receive_inbound(
            session,
            channel="simulator",
            external_lead_id="lead-9",
            external_message_id="lead-9-m1",
            kind="other",
            body="",
            display_name="Meera",
            received_at=world.clock(),
        )
        session.commit()
    world.draft()

    assert "Photo, voice note or file" in world.client.get("/").text


def test_answered_lead_page_has_no_composer(world, waiting):
    lead_id, draft_id = waiting
    world.client.post(f"/drafts/{draft_id}/send")

    text = world.client.get(f"/leads/{lead_id}").text

    assert REPLY in text
    assert "/send" not in text.split("<main", 1)[1].split("</main>", 1)[0].replace(
        "/simulator/send", ""
    )
    assert 'name="final_text"' not in text
