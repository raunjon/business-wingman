"""The reply card under the lead's question, and the composer below it (BW-51)."""

import re
import shutil
from datetime import timedelta

import pytest
from world import EVENTCO, REPLY, World, result

from wingman_leads.knowledge.holder import KnowledgeHolder


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


@pytest.fixture
def waiting(world):
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    return lead_id, draft_id


def _card(page):
    start = page.index('<article class="reply-card')
    return page[start : page.index("</article>", start)]


def _marks(page):
    return re.findall(
        r'<mark class="fact-mark fact-(ok|bad)"[^>]*data-note="([^"]*)"[^>]*>([^<]*)<', page
    )


# ---------------------------------------------------------------- the card


def test_card_quotes_the_question_and_offers_dismiss_edit_send(world, waiting):
    lead_id, draft_id = waiting

    card = _card(world.client.get(f"/leads/{lead_id}").text)

    assert "Suggested by Wingman" in card
    assert "Reply to: How much is the Saturday mixer?" in card
    assert f'href="/leads/{lead_id}?draft=dismiss"' in card
    assert f'href="/leads/{lead_id}?draft=edit"' in card
    assert f'action="/drafts/{draft_id}/send"' in card
    assert "✓ Checks passed" in card


def test_card_marks_each_checked_fact_with_its_source(world, waiting):
    lead_id, _ = waiting

    marks = _marks(world.client.get(f"/leads/{lead_id}").text)

    assert ("ok", "Saturday Mixer, Bandra: price", "₹1500") in marks


def test_failed_fact_is_marked_red_and_the_card_says_what_to_do(world):
    lead_id = world.inbound("Price for 2 people?")
    world.draft(result(reply="Tickets are ₹1200 per person, ₹2400 for two."))

    page = world.client.get(f"/leads/{lead_id}").text
    card = _card(page)

    assert [m[0] for m in _marks(page)] == ["bad", "bad"]
    assert "₹1200 doesn&#39;t match the ₹1500 in Saturday Mixer, Bandra" in card
    assert "Checks failed. Two prices don&#39;t match the knowledge: edit before sending." in card
    assert "reply-card-fail" in card


def test_draft_text_is_escaped_inside_and_around_marks(world):
    lead_id = world.inbound()
    world.draft(result(reply="<b>Hi</b> it's ₹1500 & more"))

    card = _card(world.client.get(f"/leads/{lead_id}").text)

    assert "&lt;b&gt;Hi&lt;/b&gt; it&#39;s <mark" in card
    assert " &amp; more" in card


def test_needs_you_notes_sit_above_the_card(world):
    lead_id = world.inbound("Is it safe to come alone?")
    world.draft(result(categories=["safety"], reply="Many guests come alone."))

    page = world.client.get(f"/leads/{lead_id}").text

    assert -1 < page.index("Needs you:") < page.index('<article class="reply-card')


def test_handled_outside_lives_in_the_header_menu(world, waiting):
    lead_id, _ = waiting

    page = world.client.get(f"/leads/{lead_id}").text
    start = page.index('<header class="chat-head"')
    head = page[start : page.index("</header>", start)]

    assert f'action="/leads/{lead_id}/handled"' in head
    assert page.count(f'action="/leads/{lead_id}/handled"') == 1


# ---------------------------------------------------------------- send, edit, dismiss


def test_send_from_the_card_sends_the_draft_as_drafted(world, waiting):
    _, draft_id = waiting

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.status_code == 303
    assert world.draft_row(draft_id).status == "sent"
    assert [m.body for m in world.outbound()] == [REPLY]


def test_edit_puts_the_draft_in_the_composer_and_sends_the_edit(world, waiting):
    lead_id, draft_id = waiting

    page = world.client.get(f"/leads/{lead_id}?draft=edit").text

    assert '<article class="reply-card' not in page
    assert f'action="/drafts/{draft_id}/send"' in page
    assert f'name="final_text" rows="1" required>{REPLY}</textarea>' in page
    assert "Editing Wingman's draft" in page

    world.client.post(f"/drafts/{draft_id}/send", data={"final_text": REPLY + " See you!"})

    assert world.draft_row(draft_id).status == "sent_edited"
    assert [m.body for m in world.outbound()] == [REPLY + " See you!"]


def test_dismiss_hides_the_card_and_the_owner_replies_in_their_own_words(world, waiting):
    lead_id, draft_id = waiting

    page = world.client.get(f"/leads/{lead_id}?draft=dismiss").text

    assert '<article class="reply-card' not in page
    assert "Show it again" in page
    assert f'action="/leads/{lead_id}/reply"' in page
    # Dismissing only hides it: the draft still waits.
    assert world.draft_row(draft_id).status == "pending"

    world.client.post(f"/leads/{lead_id}/reply", data={"text": "Call me, I'll explain."})

    assert world.draft_row(draft_id).status == "replied_by_owner"
    assert [m.body for m in world.outbound()] == ["Call me, I'll explain."]


def test_failed_checks_stay_in_view_while_editing(world):
    lead_id = world.inbound()
    world.draft(result(reply="It is ₹999."))

    page = world.client.get(f"/leads/{lead_id}?draft=edit").text
    reply_area = page[page.index('<section class="pane-chat"') : page.index("</section>")]

    assert "Checks failed. One price doesn&#39;t match the knowledge" in reply_area


def test_an_unknown_draft_view_shows_the_card(world, waiting):
    lead_id, _ = waiting

    assert '<article class="reply-card' in world.client.get(f"/leads/{lead_id}?draft=x").text


def test_refused_edit_comes_back_in_the_composer(world, waiting):
    lead_id, draft_id = waiting
    world.channel.fail_with = "timeout"

    response = world.client.post(f"/drafts/{draft_id}/send", data={"final_text": "Edited, ₹1500"})

    assert response.status_code == 502
    # Marked as the owner's words (BW-52), so a live update doesn't replace them.
    assert (
        'name="final_text" rows="1" required data-edited>Edited, ₹1500</textarea>' in response.text
    )
    assert '<article class="reply-card' not in response.text


def test_failed_own_reply_stays_an_own_reply(world, waiting):
    lead_id, draft_id = waiting
    world.channel.fail_with = "timeout"

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "My own words"})

    # The box still sends as the owner's own reply, not as an edit of Wingman's draft.
    assert response.status_code == 502
    assert f'action="/leads/{lead_id}/reply" class="composer"' in response.text
    assert ">My own words</textarea>" in response.text
    assert f'action="/drafts/{draft_id}/send" class="composer' not in response.text


# ------------------------------------------------- failed checks at every width (BW-39)
# The chat-info pane is hidden below 1100px, so the reply area must name each failed check itself.


def _suggestion(page):
    """The reply area above the composer: the suggestion and the card, shown at every width."""
    return page[page.index('id="suggestion"') : page.index('id="reply-area"')]


def _info_alerts(page):
    start = page.index('<aside class="pane-info"')
    info = page[start : page.index("</aside>", start)]
    return re.findall(r"<li>([^<]*)</li>", info[info.index('<ul class="alert">') :])


def test_each_failed_check_is_named_in_the_reply_area_before_send(world):
    lead_id = world.inbound("Price for 2 people?")
    [draft_id] = world.draft(result(reply="Tickets are ₹1200 per person, ₹2400 for two."))

    page = world.client.get(f"/leads/{lead_id}").text
    area = _suggestion(page)
    alerts = _info_alerts(page)

    assert len(alerts) == 2
    send = area.index(f'action="/drafts/{draft_id}/send"')
    for alert in alerts:
        assert -1 < area.index(f"<li>{alert}</li>") < send
    assert "see below" not in page.lower()


def test_passed_checks_show_no_alert_in_the_reply_area(world, waiting):
    lead_id, _ = waiting

    area = _suggestion(world.client.get(f"/leads/{lead_id}").text)

    assert "✓ Checks passed" in area
    assert "card-fail" not in area
    assert 'class="alert"' not in area
    assert "Checks failed" not in area


# ---------------------------------------------------------------- knowledge changed since


@pytest.fixture
def changing(tmp_path):
    folder = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, folder)
    w = World(tmp_path, holder=KnowledgeHolder(folder))
    w.login()
    yield w, folder
    w.engine.dispose()


def _set_mixer_price(folder, price):
    offerings = folder / "offerings.yaml"
    offerings.write_text(offerings.read_text().replace("price: 1500", f"price: {price}", 1))


def test_a_price_changed_since_drafting_fails_the_card_too(changing):
    world, folder = changing
    lead_id = world.inbound()
    world.draft(result())
    _set_mixer_price(folder, 1800)
    assert world.holder.reload().ok

    card = _card(world.client.get(f"/leads/{lead_id}").text)

    # The marks and the verdict judge the draft against the same knowledge.
    assert [m[2] for m in _marks(card) if m[0] == "bad"] == ["₹1500"]
    assert "✓ Checks passed" not in card
    assert "Checks failed. One price doesn&#39;t match the knowledge" in card


def test_a_price_corrected_since_drafting_passes_the_card(changing):
    world, folder = changing
    lead_id = world.inbound()
    world.draft(result(reply="Tickets are ₹1200 per person."))
    _set_mixer_price(folder, 1200)
    assert world.holder.reload().ok

    card = _card(world.client.get(f"/leads/{lead_id}").text)

    assert [m[0] for m in _marks(card)] == ["ok"]
    assert "✓ Checks passed" in card
    assert "Checks failed" not in card


# ---------------------------------------------------------------- closed window, no draft


def test_closed_window_keeps_the_card_but_offers_no_send(world, waiting):
    lead_id, draft_id = waiting
    world.clock.at += timedelta(hours=25)

    page = world.client.get(f"/leads/{lead_id}").text

    assert "Suggested by Wingman" in page
    assert f'action="/drafts/{draft_id}/send"' not in page
    assert "?draft=edit" not in page
    assert "24-hour reply window has closed" in page


def test_without_a_reply_the_owner_is_told_why_and_writes_their_own(world):
    lead_id = world.inbound()
    world.draft("refused", "refused")

    page = world.client.get(f"/leads/{lead_id}").text

    assert "No draft from Wingman." in page
    assert "couldn&#39;t write a reply" in page
    assert '<article class="reply-card' not in page
    assert 'placeholder="Write your reply"' in page
