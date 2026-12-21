"""The built-in simulator: play a lead in the browser, through the same messaging core."""

import re
from datetime import timedelta

import pytest
from sqlalchemy import select
from world import REPLY, World, result

from wingman_leads.core.automation import set_mode
from wingman_leads.db.models import Draft, Lead, Message
from wingman_leads.web.simulator import slug

QUESTION = "When is the next event?"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


def send(world, text=QUESTION, name="Asha Rao", kind="text"):
    return world.client.post(
        "/simulator/send", data={"lead_name": name, "text": text, "kind": kind}
    )


def lead(world, external_id="asha-rao") -> Lead:
    with world.factory() as session:
        return session.scalars(
            select(Lead).where(Lead.channel == "simulator", Lead.external_id == external_id)
        ).one()


def messages(world) -> list[Message]:
    with world.factory() as session:
        return list(session.scalars(select(Message).order_by(Message.id)))


def drafts(world) -> list[Draft]:
    with world.factory() as session:
        return list(session.scalars(select(Draft).order_by(Draft.id)))


def run_due(world):
    response = world.client.post("/simulator/run-due", headers={"HX-Request": "true"})
    assert response.status_code == 204
    return response


# ---------------------------------------------------------------- switched off / login


def test_simulator_hidden_when_disabled(tmp_path):
    w = World(tmp_path, simulator_enabled=False)
    w.login()

    assert w.client.get("/simulator").status_code == 404
    assert send(w).status_code == 404
    assert w.client.post("/simulator/run-due").status_code == 404
    assert w.client.get("/simulator/asha-rao/messages").status_code == 404
    assert messages(w) == []
    w.engine.dispose()


def test_simulator_requires_login(tmp_path):
    w = World(tmp_path)

    response = w.client.get("/simulator")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert send(w).status_code == 303
    assert messages(w) == []
    w.engine.dispose()


# ---------------------------------------------------------------- sending as the lead


def test_page_has_the_lead_controls(world):
    response = world.client.get("/simulator")

    assert response.status_code == 200
    for field in ('name="lead_name"', 'name="text"', 'action="/simulator/send"'):
        assert field in response.text
    assert "Send a photo" in response.text
    assert "Run due now" in response.text


def test_message_creates_simulator_lead_and_message(world):
    response = send(world)

    assert response.status_code == 303
    assert response.headers["location"] == "/simulator?lead=asha-rao"
    sim_lead = lead(world)
    assert sim_lead.display_name == "Asha Rao"
    assert sim_lead.source == "simulator"
    [message] = messages(world)
    assert message.direction == "in"
    assert message.body == QUESTION
    assert message.source == "simulator"
    assert message.external_id.startswith("simin-")
    # Through the core: the debounce is scheduled like any real message.
    assert sim_lead.draft_due_at == world.clock() + timedelta(seconds=20)


def test_htmx_send_returns_the_conversation_fragment(world):
    response = world.client.post(
        "/simulator/send",
        data={"lead_name": "Asha Rao", "text": QUESTION},
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 200
    assert QUESTION in response.text
    assert "<html" not in response.text


def test_second_message_reuses_the_lead(world):
    send(world)
    send(world, "Also, where is it?")

    with world.factory() as session:
        assert len(session.scalars(select(Lead)).all()) == 1
    assert [m.body for m in messages(world)] == [QUESTION, "Also, where is it?"]


def test_lead_page_shows_the_chat_as_the_lead_sees_it(world):
    send(world)

    page = world.client.get("/simulator?lead=asha-rao")

    assert page.status_code == 200
    assert QUESTION in page.text
    assert 'hx-get="/simulator/asha-rao/messages"' in page.text
    # Existing simulator leads can be picked again.
    assert 'href="/simulator?lead=asha-rao"' in page.text


def test_empty_name_or_text_is_refused(world):
    assert send(world, name="  ").status_code == 400
    assert send(world, name="!!!").status_code == 400
    assert send(world, text=" ").status_code == 400
    assert messages(world) == []


def test_messages_fragment_for_unknown_lead_is_404(world):
    assert world.client.get("/simulator/nobody/messages").status_code == 404


# ---------------------------------------------------------------- end to end


def test_run_due_produces_a_draft_without_waiting(world):
    send(world)
    world.queue_drafts(result())

    run_due(world)

    [draft] = drafts(world)
    assert draft.status == "pending"
    assert draft.lead_id == lead(world).id
    assert lead(world).draft_due_at is None


def test_end_to_end_approval(world):
    send(world)
    world.queue_drafts(result())
    run_due(world)

    queue = world.client.get("/")
    assert "Asha Rao" in queue.text
    [draft] = drafts(world)

    assert world.client.post(f"/drafts/{draft.id}/send").status_code == 303

    fragment = world.client.get("/simulator/asha-rao/messages")
    assert fragment.status_code == 200
    assert QUESTION in fragment.text
    assert REPLY in fragment.text
    assert world.channel.sent == [("asha-rao", REPLY)]


def test_end_to_end_auto(world):
    with world.factory() as session:
        set_mode(session, "price", "auto", k=world.holder.current, now=world.clock())
    send(world, "How much is the Saturday mixer?")
    world.queue_drafts(result())

    run_due(world)

    assert drafts(world)[0].status == "auto_sent"
    assert REPLY in world.client.get("/simulator/asha-rao/messages").text
    assert "Nothing waiting" in world.client.get("/").text


def test_photo_goes_to_human(world):
    response = send(world, text="", kind="other")
    assert response.status_code == 303
    [message] = messages(world)
    assert message.kind == "other"
    assert message.body is None

    run_due(world)

    [draft] = drafts(world)
    assert draft.status == "pending"
    assert draft.needs_human
    assert world.drafter.calls == []


def test_run_due_skips_lead_claimed_by_worker(world):
    send(world)
    with world.factory() as session:
        claimed = session.scalars(select(Lead)).one()
        due = claimed.draft_due_at
        claimed.draft_claimed_at = world.clock()
        session.commit()
    world.queue_drafts(result())

    run_due(world)

    assert drafts(world) == []
    assert world.drafter.calls == []
    # Its due time is left alone for the worker that holds it.
    assert lead(world).draft_due_at == due


def test_run_due_leaves_live_leads_to_their_debounce(world):
    # A message from a real channel, still inside its debounce.
    world.inbound(lead="919800000001", name="Live lead")
    world.queue_drafts(result())

    run_due(world)

    assert drafts(world) == []
    with world.factory() as session:
        assert session.scalars(select(Lead)).one().draft_due_at is not None


def test_run_due_without_htmx_redirects_back(world):
    response = world.client.post("/simulator/run-due", data={"lead": "asha-rao"})

    assert response.status_code == 303
    assert response.headers["location"] == "/simulator?lead=asha-rao"


def test_slug_never_ends_in_a_hyphen_and_is_stable():
    # 63 letters, a space, one more letter: cutting at 64 would leave a trailing hyphen.
    name = "a" * 63 + " b"

    once = slug(name)

    assert len(once) <= 64
    assert not once.endswith("-")
    assert slug(once) == once


def test_run_due_without_htmx_returns_to_a_long_named_lead(world):
    name = "a" * 63 + " b"
    send(world, name=name)
    external_id = slug(name)

    response = world.client.post("/simulator/run-due", data={"lead": external_id})

    assert response.headers["location"] == f"/simulator?lead={external_id}"
    assert world.client.get(response.headers["location"]).status_code == 200


def test_existing_lead_form_keeps_one_conversation(world):
    # A leading space and the 64-character cut once gave the name and the id different slugs.
    name = " " + "a" * 64
    send(world, name=name)
    external_id = lead(world, "a" * 64).external_id

    # The page's form for a picked lead sends its id, not its name.
    world.client.post("/simulator/send", data={"lead": external_id, "text": "Second message"})
    # Typing the same name again also reaches the same lead.
    send(world, name=name, text="Third message")

    with world.factory() as session:
        assert len(session.scalars(select(Lead)).all()) == 1
    assert [m.body for m in messages(world)] == [QUESTION, "Second message", "Third message"]
    assert lead(world, "a" * 64).display_name == "a" * 64


def test_page_form_for_a_picked_lead_sends_its_id(world):
    send(world)

    page = world.client.get("/simulator?lead=asha-rao").text

    assert 'name="lead" value="asha-rao"' in page
    assert 'name="lead_name"' not in page


def test_send_to_unknown_lead_id_is_404(world):
    response = world.client.post("/simulator/send", data={"lead": "nobody", "text": "hi"})

    assert response.status_code == 404
    assert messages(world) == []


# ---------------------------------------------------------------- the chat look (BW-54)


def _thread(page):
    start = page.index('class="thread')
    return page[start : page.index("</ol>", start)]


def _bubbles(html):
    return re.findall(r'<li class="(msg [^"]*)"', html)


def test_the_conversation_is_the_desk_thread_mirrored(world):
    with world.factory() as session:
        set_mode(session, "price", "auto", k=world.holder.current, now=world.clock())
    send(world, "Hi")
    send(world, "How much is the Saturday mixer?")
    world.queue_drafts(result())
    run_due(world)

    fragment = world.client.get("/simulator/asha-rao/messages").text

    # The lead's own messages on the right, the business's on the left.
    assert _bubbles(fragment) == ["msg msg-out", "msg msg-out tail", "msg msg-in tail"]
    assert '<li class="day" role="separator">Today</li>' in fragment
    assert '<span class="visually-hidden">You, 15:30: </span>Hi' in fragment
    assert f"EventCo, 15:30: </span>{REPLY}" in fragment
    # The lead doesn't see the owner's side: who sent it, or the reply window.
    assert "Sent by Wingman" not in fragment
    assert "Reply window" not in fragment


def test_the_page_polls_the_thread_every_two_seconds(world):
    send(world)

    page = world.client.get("/simulator?lead=asha-rao").text

    thread = _thread(page)
    assert 'hx-get="/simulator/asha-rao/messages"' in thread
    assert 'hx-trigger="every 2s"' in thread
    assert QUESTION in thread


def test_leads_are_picked_from_a_chat_list(world):
    send(world, name="Asha Rao")
    send(world, "Is there parking?", name="Bina Shah")
    world.inbound(lead="919800000001", name="Live lead")

    page = world.client.get("/simulator?lead=asha-rao").text

    assert 'class="tag' not in page
    rows = re.findall(r'href="(/simulator\?lead=[^"]+)" class="chat-row"', page)
    assert rows == ["/simulator?lead=bina-shah", "/simulator?lead=asha-rao"]
    assert 'href="/simulator?lead=asha-rao" class="chat-row" aria-current="true"' in page
    assert "You: Is there parking?" in page
    assert ">BS</span>" in page
    # Only simulator leads: real chats never show up here.
    assert "Live lead" not in page
    assert 'href="/simulator?new=1"' in page


def test_new_lead_asks_for_a_name(world):
    send(world)

    page = world.client.get("/simulator?new=1").text

    assert "desk sim mode-lead" in page
    assert 'name="lead_name"' in page
    assert 'name="lead"' not in page
    assert 'class="composer' in page


def test_the_list_shows_first_on_a_phone_once_there_are_leads(world):
    assert "desk sim mode-lead" in world.client.get("/simulator").text
    send(world)

    assert "desk sim mode-list" in world.client.get("/simulator").text
    assert "desk sim mode-lead" in world.client.get("/simulator?lead=asha-rao").text


def test_photo_is_an_attachment_button_beside_the_composer(world):
    send(world)

    page = world.client.get("/simulator?lead=asha-rao").text

    composer = page[page.index('<form method="post" action="/simulator/send" class="composer') :]
    composer = composer[: composer.index("</form>")]
    assert 'class="composer-attach" name="kind" value="other"' in composer
    assert 'aria-label="Send a photo"' in composer
    assert 'class="composer-send"' in composer


@pytest.mark.parametrize("url", ["/simulator", "/simulator?lead=asha-rao"])
def test_enter_sends_text_not_a_photo(world, url):
    # Enter in the lead-name input submits with the form's first submit button: that must be
    # Send (text), never the photo button, which skips validation and drops the typed text.
    send(world)

    page = world.client.get(url).text

    composer = page[page.index('<form method="post" action="/simulator/send" class="composer') :]
    composer = composer[: composer.index("</form>")]
    first_submit = composer[composer.index('<button type="submit"') :]
    send_button = '<button type="submit" class="composer-send" name="kind" value="text"'
    assert first_submit.startswith(send_button)


def test_a_photo_shows_as_a_photo_bubble(world):
    send(world, text="", kind="other")

    fragment = world.client.get("/simulator/asha-rao/messages").text

    assert "📷 Photo" in fragment
    assert "Open WhatsApp" not in fragment


def test_desk_side_by_side_link(world):
    send(world)
    lead_id = lead(world).id

    page = world.client.get("/simulator?lead=asha-rao").text

    assert f'href="/leads/{lead_id}" target="wingman-desk"' in page
    assert "Open the Desk side by side" in page
