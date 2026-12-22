"""Required facts (BW-79): which facts about its offering a lead has actually received, told
to the drafter and shown on the Desk. A fact counts once a message carrying it was delivered.

EventCo's ev1: Saturday Mixer, Bandra; Sat 19 Dec 2026, 7 PM; The Lantern Room…; ₹1500;
https://pay.example.com/ev1. The path needs name and date before Welcome, then date, time,
location and price before Answer questions, and date, price and the payment link before the
payment link goes out (its template carries the name, link and price, but not the date)."""

from html import unescape

import pytest
from sqlalchemy import select, update
from world import START, World, result

from wingman_leads.core import lead_facts, lead_offerings
from wingman_leads.db.models import Lead, Message

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
PHONE = "919812345678"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


def facts(world, lead_id):
    k = world.holder.current
    with world.factory() as session:
        lead = session.get(Lead, lead_id)
        link = lead_offerings.current(session, lead_id, k)
        return lead_facts.for_lead(session, lead, link.offering, k)


def set_status(world, status, message_id=None):
    with world.factory() as session:
        query = update(Message).where(Message.direction == "out")
        if message_id is not None:
            query = query.where(Message.id == message_id)
        session.execute(query.values(delivery_status=status))
        session.commit()


def sent_reply(world, reply):
    """A simulator lead the owner answered from the Desk. The simulator delivers at once, so
    the reply is set back to `sent`: each test says how far it got."""
    lead_id = world.inbound()
    assert world.client.post(f"/leads/{lead_id}/reply", data={"text": reply}).status_code == 303
    assert len(world.outbound()) == 1
    set_status(world, "sent")
    return lead_id


def relay_lead(world):
    r = world.client.post(
        "/api/messages/inbound",
        json={"external_lead_id": PHONE, "external_message_id": "wamid.in-1", "body": "Hi"},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()["lead_id"]


def relay_sent(world, n, text, template=None):
    body = {
        "external_lead_id": PHONE,
        "external_message_id": f"wamid.out-{n}",
        "text": text,
    }
    if template:
        body["template"] = template
    r = world.client.post("/api/messages/outbound", json=body, headers=AUTH)
    assert r.status_code == 200, r.text


def relay_status(world, n, status):
    r = world.client.post(
        f"/api/messages/wamid.out-{n}/status",
        json={"status": status},
        params={"by": "external_id"},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- what counts as seen


def test_a_delivered_reply_with_the_price_marks_the_price_seen(world):
    lead_id = sent_reply(world, "It's ₹1,500 per person, at The Lantern Room in Bandra.")
    assert facts(world, lead_id).seen == {}  # sent, not yet delivered

    set_status(world, "delivered")

    seen = facts(world, lead_id).seen
    assert list(seen) == ["offering.price"]
    assert seen["offering.price"] == START  # when the reply went out


@pytest.mark.parametrize("status", ["sent", "failed", None])
def test_an_undelivered_or_failed_reply_marks_nothing(world, status):
    lead_id = sent_reply(world, "It's ₹1500 per person.")
    set_status(world, status)

    assert facts(world, lead_id).seen == {}


def test_read_counts_and_each_fact_is_read_from_the_text(world):
    lead_id = sent_reply(
        world,
        "The Saturday Mixer, Bandra is on Sat 19 Dec at 7 PM, at The Lantern Room, Hill Road, "
        "Bandra West, Mumbai. Tickets ₹1500: https://pay.example.com/ev1",
    )
    set_status(world, "read")

    assert list(facts(world, lead_id).seen) == [
        "offering.name",
        "offering.date",
        "offering.time",
        "offering.location",
        "offering.price",
        "offering.payment_link",
    ]


def test_another_price_or_link_is_not_the_offerings(world):
    lead_id = sent_reply(world, "It's ₹1200, pay at https://pay.example.com/ev0")
    set_status(world, "delivered")

    assert facts(world, lead_id).seen == {}


def test_details_count_when_the_reply_cited_the_offering(world):
    world.set_auto("price")
    lead_id = world.inbound()
    world.draft(result(reply="One drink and snacks are included.", citations=["offering:ev1"]))
    set_status(world, "delivered")

    assert list(facts(world, lead_id).seen) == ["offering.details"]


def test_a_template_carrying_the_date_counts(world):
    lead_id = relay_lead(world)
    # The welcome template as sent, its variables filled with the offering's name and date.
    relay_sent(
        world,
        1,
        "Hi Asha! Thanks for your interest in Saturday Mixer, Bandra on 19 Dec.",
        template="event_welcome",
    )
    assert facts(world, lead_id).seen == {}

    relay_status(world, 1, "delivered")

    assert list(facts(world, lead_id).seen) == ["offering.name", "offering.date"]


def test_a_template_counts_only_for_the_values_it_carried(world):
    lead_id = relay_lead(world)
    # Sent for the November event: its variables were filled with ev0's name and date.
    relay_sent(
        world,
        1,
        "Hi Asha! Thanks for your interest in Friday Mixer, Lower Parel on 20 Nov.",
        template="event_welcome",
    )
    relay_status(world, 1, "delivered")

    assert facts(world, lead_id).seen == {}


def test_relay_delivery_statuses_count(world):
    lead_id = relay_lead(world)
    relay_sent(world, 1, "It's ₹1500.")
    relay_sent(world, 2, "At 7 PM.")
    relay_status(world, 1, "read")
    relay_status(world, 2, "failed")

    assert list(facts(world, lead_id).seen) == ["offering.price"]


# ---------------------------------------------------------------- the next stage


def test_the_drafter_is_told_the_facts_the_next_stage_needs(world):
    world.set_auto("price")
    world.inbound()
    world.draft(result())
    # Before Welcome, the lead needs the name and the date.
    assert world.drafter.missing[-1] == ["name", "date"]
    assert world.drafter.offerings[-1] == "ev1"

    # Now at Welcome; the reply, sent on its own, told the price and was delivered.
    assert len(world.outbound()) == 1
    set_status(world, "delivered")
    world.inbound("Where is it?", n=2)
    world.draft(result())

    # "Saturday" in the reply was the date too.
    assert world.drafter.missing[-1] == ["time", "location"]


def test_nothing_is_told_when_nothing_is_missing(world):
    lead_id = sent_reply(world, "The Saturday Mixer, Bandra is on Sat 19 Dec.")
    set_status(world, "delivered")
    with world.factory() as session:
        session.execute(update(Lead).where(Lead.id == lead_id).values(stage="ticket"))
        session.commit()
    world.inbound("Thanks!", n=2)
    world.draft(result())

    assert facts(world, lead_id).next_stage is None
    assert world.drafter.missing[-1] is None


def test_a_payment_stage_waits_for_its_facts(world):
    lead_id = sent_reply(world, "It's ₹1500.")
    set_status(world, "delivered")
    with world.factory() as session:
        session.execute(update(Lead).where(Lead.id == lead_id).values(stage="call"))
        session.commit()

    f = facts(world, lead_id)
    assert f.next_stage.id == "payment"
    assert f.missing == ["offering.date", "offering.payment_link"]
    # The payment link goes out with the stage's own template, the date doesn't.
    assert f.blocked_on == ["offering.date"]

    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    section = page[page.index('id="lead-stage"') :]
    section = section[: section.index("</section>")]
    assert "Has seen:</span> price" in section
    assert "Still to tell before Payment link:</span> date, payment link" in section
    assert "Payment link asks for money: it waits until the lead has seen the date." in section


def test_a_stage_without_money_is_never_blocked(world):
    lead_id = sent_reply(world, "Hi!")
    set_status(world, "delivered")
    world.worker_pass()  # onto the path: Welcome

    f = facts(world, lead_id)
    assert f.next_stage.id == "engaged"
    assert f.blocked_on == []
    page = unescape(world.client.get(f"/leads/{lead_id}").text)
    assert "Has seen:</span> nothing yet" in page
    assert "asks for money" not in page


def test_an_open_desk_redraws_the_facts_when_a_reply_is_delivered(world):
    from test_live_updates import _poll, _poller

    lead_id = sent_reply(world, "It's ₹1500.")
    page = world.client.get(f"/leads/{lead_id}").text
    assert "Has seen:</span> nothing yet" in unescape(page)

    set_status(world, "delivered")
    with world.factory() as session:
        # Delivery ticks move the live cursor through their status rank.
        [message] = session.scalars(select(Message).where(Message.direction == "out"))
        assert message.delivery_status == "delivered"
    update_ = _poll(world, _poller(page))

    assert update_.status_code == 200
    part = unescape(update_.text[update_.text.index('id="lead-path"') :])
    assert "Has seen:</span> price" in part


def test_a_changed_price_is_no_longer_seen(world):
    lead_id = sent_reply(world, "It's ₹1500.")
    set_status(world, "delivered")
    assert "offering.price" in facts(world, lead_id).seen

    k = world.holder.current
    cheaper = k.model_copy(
        update={
            "offerings": [
                o.model_copy(update={"price": 1300}) if o.id == "ev1" else o for o in k.offerings
            ]
        }
    )
    with world.factory() as session:
        lead = session.get(Lead, lead_id)
        offering = next(o for o in cheaper.offerings if o.id == "ev1")
        assert "offering.price" not in lead_facts.seen_facts(session, lead.id, offering, cheaper)


def test_a_date_without_a_year_is_the_one_it_meant_when_sent(world):
    lead_id = sent_reply(world, "It's on 19 Dec.")  # sent in December 2026: 19 Dec 2026
    set_status(world, "delivered")
    assert "offering.date" in facts(world, lead_id).seen

    # Moved to the same day a year later: the lead hasn't been told that date.
    k = world.holder.current
    [ev1] = [o for o in k.offerings if o.id == "ev1"]
    later = ev1.model_copy(update={"starts_at": ev1.starts_at.replace(year=2027)})
    with world.factory() as session:
        assert "offering.date" not in lead_facts.seen_facts(session, lead_id, later, k)
