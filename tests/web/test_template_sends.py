"""Sending templates to leads on Wingman's own number (BW-81): proposed by the stage a lead
reaches, sent by hand from the Desk or through the API; never to a relay lead.

EventCo's path: Welcome (event_welcome: name, offering, date) on the first message; Call on
ready_to_book; Payment link (event_payment_link: name, offering, payment link, price; needs the
date, price and payment link seen) on outcome_positive.
"""

from datetime import timedelta
from html import unescape

import pytest
from sqlalchemy import select
from world import EVENTCO, World, result

from wingman_leads.assistant.schema import Signal
from wingman_leads.core import template_sends
from wingman_leads.core.messaging import WindowClosed
from wingman_leads.db.models import Lead, Message, StageSetting, TemplateSend
from wingman_leads.knowledge.holder import KnowledgeHolder

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
WELCOME = {"body 1": "Asha", "body 2": "Saturday Mixer, Bandra", "body 3": "Sat 19 Dec"}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


def rows(world) -> list[TemplateSend]:
    with world.factory() as session:
        return list(session.scalars(select(TemplateSend).order_by(TemplateSend.id)))


def lead_row(world, lead_id) -> Lead:
    with world.factory() as session:
        return session.get(Lead, lead_id)


def welcomed(world, name="Asha"):
    """A lead who just wrote: at Welcome, its template proposed."""
    lead_id = world.inbound("Hi! Is the Saturday one still on?", name=name)
    world.worker_pass()
    assert lead_row(world, lead_id).stage == "welcome"
    return lead_id


def desk(world, lead_id) -> str:
    return unescape(world.client.get(f"/leads/{lead_id}").text)


def decide(world, lead_id, send_id, action="send", **values):
    data = {"action": action, **{f"v:{k}": v for k, v in values.items()}}
    return world.client.post(f"/leads/{lead_id}/templates/{send_id}", data=data)


def auto(world, *stage_ids):
    with world.factory() as session:
        for stage_id in stage_ids:
            session.add(StageSetting(stage_id=stage_id, mode="auto", changed_at=world.clock()))
        session.commit()


# ---------------------------------------------------------------- what is sent


def test_the_stage_proposes_its_template_with_values_from_the_offering(world):
    lead_id = welcomed(world)

    [row] = rows(world)
    assert (row.status, row.source, row.stage, row.template) == (
        "pending",
        "stage",
        "welcome",
        "event_welcome",
    )
    assert row.values == row.proposed == WELCOME
    assert world.channel.templates == []  # it waits for the owner
    page = desk(world, lead_id)
    assert "Welcome</strong> proposes sending <code>event_welcome</code>" in page
    assert "Hi Asha! Thanks for asking about our evenings. Our next one is Saturday Mixer, " in page


def test_a_template_is_sent_with_its_components_and_values(world):
    lead_id = welcomed(world)
    [row] = rows(world)

    r = decide(world, lead_id, row.id, **WELCOME)

    assert r.status_code == 303
    [(to, name, language, components)] = world.channel.templates
    assert (to, name, language) == ("lead-1", "event_welcome", "en")
    assert components == [
        {
            "type": "body",
            "parameters": [
                {"type": "text", "text": "Asha"},
                {"type": "text", "text": "Saturday Mixer, Bandra"},
                {"type": "text", "text": "Sat 19 Dec"},
            ],
        }
    ]
    [row] = rows(world)
    assert (row.status, row.decided_by) == ("sent", "desk")
    with world.factory() as session:
        message = session.get(Message, row.message_id)
        assert (message.template, message.sender, message.direction) == (
            "event_welcome",
            "owner",
            "out",
        )
        assert message.body.startswith("Hi Asha! Thanks for asking about our evenings.")
    assert "proposes sending" not in desk(world, lead_id)


def test_header_and_button_values_are_sent_too():
    template = next(
        t for t in KnowledgeHolder(EVENTCO).current.templates if t.name == "ticket_confirmation"
    )
    values = {
        "header 1": "Saturday Mixer",
        "body 1": "Asha",
        "body 2": "Sat 19 Dec",
        "body 3": "7:00 PM",
        "body 4": "The Lantern Room",
        "button 1 1": "T-42",
    }
    assert template_sends.components(template, values) == [
        {"type": "header", "parameters": [{"type": "text", "text": "Saturday Mixer"}]},
        {
            "type": "body",
            "parameters": [
                {"type": "text", "text": v}
                for v in ("Asha", "Sat 19 Dec", "7:00 PM", "The Lantern Room")
            ],
        },
        {
            "type": "button",
            "sub_type": "url",
            "index": "0",
            "parameters": [{"type": "text", "text": "T-42"}],
        },
    ]
    assert (
        template_sends.render(template, values).splitlines()[0] == "Your ticket for Saturday Mixer"
    )


def test_a_changed_value_is_sent_as_changed(world):
    lead_id = welcomed(world)
    [row] = rows(world)

    decide(world, lead_id, row.id, **{**WELCOME, "body 1": "Asha R"})

    [(_, _, _, components)] = world.channel.templates
    assert components[0]["parameters"][0]["text"] == "Asha R"
    [row] = rows(world)
    assert row.status == "sent_edited"
    assert row.proposed["body 1"] == "Asha"


def test_a_proposal_can_be_dismissed(world):
    lead_id = welcomed(world)
    [row] = rows(world)

    decide(world, lead_id, row.id, action="dismiss")

    assert world.channel.templates == []
    assert rows(world)[0].status == "dismissed"


def test_a_missing_value_blocks_sending_with_a_reason(world):
    lead_id = welcomed(world, name=None)
    [row] = rows(world)
    assert row.values["body 1"] == ""
    assert "(1 missing)" in desk(world, lead_id)

    decide(world, lead_id, row.id, **{**WELCOME, "body 1": ""})

    assert world.channel.templates == []
    [row] = rows(world)
    assert row.status == "pending"
    assert row.send_error == (
        "Not sent: no value for the lead's name ({{1}} in the body). Fill it in and send again."
    )
    assert row.send_error in desk(world, lead_id)

    decide(world, lead_id, row.id, **{**WELCOME, "body 1": "Asha"})
    assert len(world.channel.templates) == 1
    assert rows(world)[0].status == "sent_edited"


def test_a_channel_failure_keeps_the_proposal_with_the_reason(world):
    lead_id = welcomed(world)
    [row] = rows(world)
    world.channel.fail_with = "not_allowed"

    decide(world, lead_id, row.id, **WELCOME)

    [row] = rows(world)
    assert row.status == "pending"
    assert row.send_error.startswith("Not sent: a WhatsApp test number can only message")


# ---------------------------------------------------------------- the 24-hour window


def test_a_template_goes_out_after_the_window_free_text_does_not(world):
    lead_id = welcomed(world)
    world.clock.at += timedelta(days=3)

    with world.factory() as session, pytest.raises(WindowClosed):
        world.core.send_text(session, lead_id=lead_id, text="Hi", sender="owner", now=world.clock())

    [row] = rows(world)
    decide(world, lead_id, row.id, **WELCOME)
    assert len(world.channel.templates) == 1


# ---------------------------------------------------------------- by hand


def test_any_approved_template_can_be_sent_by_hand(world):
    lead_id = welcomed(world)
    page = unescape(
        world.client.get(f"/leads/{lead_id}/templates?template=ticket_confirmation").text
    )
    assert 'value="Asha"' in page and 'value="Saturday Mixer, Bandra"' in page
    assert 'name="v:button 1 1" value=""' in page  # the ticket number is given by hand

    r = world.client.post(
        f"/leads/{lead_id}/templates",
        data={
            "template": "ticket_confirmation",
            **{f"v:{k}": v for k, v in _ticket_values().items()},
            "v:button 1 1": "",
        },
    )
    assert r.status_code == 400
    assert "Not sent: no value for a value you give ({{1}} in the button 1)." in unescape(r.text)
    assert world.channel.templates == []

    world.client.post(
        f"/leads/{lead_id}/templates",
        data={
            "template": "ticket_confirmation",
            **{f"v:{k}": v for k, v in _ticket_values().items()},
        },
    )
    [(_, name, _, _)] = world.channel.templates
    assert name == "ticket_confirmation"
    assert [r.source for r in rows(world)] == ["stage", "desk"]


def _ticket_values():
    return {
        "header 1": "Saturday Mixer, Bandra",
        "body 1": "Asha",
        "body 2": "Sat 19 Dec",
        "body 3": "7:00 PM",
        "body 4": "The Lantern Room",
        "button 1 1": "T-42",
    }


# ---------------------------------------------------------------- automatic


def test_an_automatic_stage_sends_its_template(world):
    auto(world, "welcome")
    lead_id = welcomed(world)
    world.worker_pass()

    [(to, name, _, _)] = world.channel.templates
    assert (to, name) == ("lead-1", "event_welcome")
    [row] = rows(world)
    assert (row.status, row.decided_by) == ("auto_sent", "auto")
    assert "proposes sending" not in desk(world, lead_id)


def test_an_automatic_stage_leaves_a_proposal_with_a_missing_value(world):
    auto(world, "welcome")
    welcomed(world, name=None)
    world.worker_pass()

    assert world.channel.templates == []
    assert rows(world)[0].status == "pending"


def at_payment(world):
    """A lead whose call went well: at Payment link, having been told nothing yet."""
    lead_id = welcomed(world)
    world.client.post(f"/leads/{lead_id}/templates/{rows(world)[0].id}", data={"action": "dismiss"})
    world.inbound("Ok how do I pay?", name="Asha", n=2)
    world.draft(
        result(
            signals=[
                Signal(type="ready_to_book", strength="clear", kind=None, quote="how do I pay")
            ]
        )
    )
    world.worker_pass()
    assert lead_row(world, lead_id).stage == "call"
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "converted"})
    assert lead_row(world, lead_id).stage == "payment"
    return lead_id


def test_a_payment_link_waits_until_the_lead_has_seen_the_date(world):
    auto(world, "payment")
    lead_id = at_payment(world)
    world.worker_pass()

    assert world.channel.templates == []
    payment = rows(world)[-1]
    assert (payment.stage, payment.status) == ("payment", "pending")
    page = desk(world, lead_id)
    assert "This asks for money before the lead has seen the date." in page

    # The owner can still send it, knowingly.
    values = dict(payment.values)
    decide(world, lead_id, payment.id, **values)
    [(_, name, _, components)] = world.channel.templates
    assert name == "event_payment_link"
    assert [p["text"] for p in components[0]["parameters"]] == [
        "Asha",
        "Saturday Mixer, Bandra",
        "https://pay.example.com/ev1",
        "1500",
    ]


def test_a_payment_link_goes_out_by_itself_once_the_date_was_seen(world):
    auto(world, "payment")
    lead_id = at_payment(world)
    with world.factory() as session:
        world.core.send_text(
            session,
            lead_id=lead_id,
            text="It's on Sat 19 Dec at The Lantern Room.",
            sender="owner",
            now=world.clock(),
        )
        session.commit()

    world.worker_pass()

    [(_, name, _, _)] = world.channel.templates
    assert name == "event_payment_link"
    assert rows(world)[-1].status == "auto_sent"


def test_a_newer_stage_supersedes_a_waiting_proposal(world):
    lead_id = welcomed(world)
    world.inbound("Ok how do I pay?", name="Asha", n=2)
    world.draft(
        result(
            signals=[
                Signal(type="ready_to_book", strength="clear", kind=None, quote="how do I pay")
            ]
        )
    )
    world.worker_pass()
    world.client.post(f"/leads/{lead_id}/outcome", data={"outcome": "converted"})

    assert [(r.stage, r.status) for r in rows(world)] == [
        ("welcome", "superseded"),
        ("payment", "pending"),
    ]


# ---------------------------------------------------------------- settings


def test_settings_switch_a_stage_to_automatic(world):
    page = unescape(world.client.get("/settings").text)
    assert 'id="stage-welcome"' in page and 'id="stage-payment"' in page
    assert "asks for money" in page
    assert 'id="stage-call"' not in page  # a person does it

    r = world.client.post("/settings/stages/welcome/mode", data={"mode": "auto"})
    assert r.status_code == 303
    with world.factory() as session:
        assert session.get(StageSetting, (1, "welcome")).mode == "auto"
    assert world.client.post("/settings/stages/call/mode", data={"mode": "auto"}).status_code == 400


def test_stage_stats_count_the_owners_decisions(world):
    for n, action in enumerate(["send", "send", "dismiss"], start=1):
        lead_id = world.inbound("Hi", lead=f"lead-{n}", name="Asha")
        world.worker_pass()
        decide(world, lead_id, rows(world)[-1].id, action, **WELCOME)
    with world.factory() as session:
        [welcome, *_] = template_sends.stage_stats(session, world.holder.current)
    assert (welcome.stage_id, welcome.decided, welcome.sent_unedited, welcome.dismissed) == (
        "welcome",
        3,
        2,
        1,
    )
    assert welcome.ready_for_auto is False


# ---------------------------------------------------------------- relay leads and the API


def relay_lead(world):
    r = world.client.post(
        "/api/messages/inbound",
        json={"external_lead_id": "919812345678", "external_message_id": "w1", "body": "Hi"},
        headers=AUTH,
    )
    return r.json()["lead_id"]


def test_a_relay_lead_gets_no_template(world):
    auto(world, "welcome")
    lead_id = relay_lead(world)
    world.worker_pass()

    assert lead_row(world, lead_id).stage == "welcome"
    assert rows(world) == []
    assert world.channel.templates == []
    assert "Send a template" not in desk(world, lead_id)
    assert world.client.get(f"/leads/{lead_id}/templates").status_code == 409
    r = world.client.post(
        "/api/leads/templates",
        json={"lead_id": lead_id, "external_send_id": "s1", "template": "event_welcome"},
        headers=AUTH,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "relay_lead"


def api_send(world, **body):
    return world.client.post("/api/leads/templates", json=body, headers=AUTH)


def test_a_template_through_the_api(world):
    lead_id = welcomed(world)
    r = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")

    assert r.status_code == 200, r.text
    assert r.json()["duplicate"] is False
    [(_, name, _, components)] = world.channel.templates
    assert name == "event_welcome"
    assert [p["text"] for p in components[0]["parameters"]] == list(WELCOME.values())

    again = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")
    assert again.json()["duplicate"] is True
    assert len(world.channel.templates) == 1
    conflict = api_send(
        world, lead_id=lead_id, external_send_id="s1", template="ticket_confirmation"
    )
    assert conflict.status_code == 409


def test_api_values_and_errors(world):
    lead_id = welcomed(world)
    r = api_send(world, lead_id=lead_id, external_send_id="s1", template="ticket_confirmation")
    assert r.status_code == 422 and r.json()["error"]["code"] == "missing_value"
    assert "a value you give ({{1}} in the button 1)" in r.json()["error"]["message"]

    r = api_send(
        world,
        lead_id=lead_id,
        external_send_id="s2",
        template="ticket_confirmation",
        values={"button 1 1": "T-42"},
    )
    assert r.status_code == 200, r.text
    [(_, _, _, components)] = world.channel.templates
    assert components[-1]["parameters"] == [{"type": "text", "text": "T-42"}]

    assert (
        api_send(world, lead_id=lead_id, external_send_id="s3", template="nope").status_code == 422
    )
    assert (
        api_send(world, lead_id=999, external_send_id="s4", template="event_welcome").status_code
        == 404
    )


# ---------------------------------------------------------------- review fixes


def test_moving_on_drops_a_proposal_even_to_a_stage_without_one(world):
    lead_id = welcomed(world)
    world.inbound("Ok how do I pay?", name="Asha", n=2)
    world.draft(
        result(
            signals=[
                Signal(type="ready_to_book", strength="clear", kind=None, quote="how do I pay")
            ]
        )
    )
    world.worker_pass()
    assert lead_row(world, lead_id).stage == "call"

    assert [r.status for r in rows(world)] == ["superseded"]
    assert "proposes sending" not in desk(world, lead_id)


def test_a_send_that_failed_in_another_pass_is_not_sent_again(world, monkeypatch):
    """Two passes pick the same proposal; the first fails (maybe after reaching the lead)
    before the second takes the lead's lock: the second sends nothing."""
    welcomed(world)
    auto(world, "welcome")
    locked = template_sends._locked_lead_for

    def failed_meanwhile(session, row_id):
        with world.factory() as other:
            other.get(TemplateSend, row_id).send_error = "Not sent: timed out."
            other.commit()
        return locked(session, row_id)

    monkeypatch.setattr(template_sends, "_locked_lead_for", failed_meanwhile)
    world.worker_pass()

    assert world.channel.templates == []
    assert rows(world)[0].status == "pending"


def test_a_link_button_is_kept_in_the_stored_text():
    template = next(
        t for t in KnowledgeHolder(EVENTCO).current.templates if t.name == "ticket_confirmation"
    )
    text = template_sends.render(template, _ticket_values())
    assert "T-42" in text.splitlines()[-1]


def test_a_proposal_follows_the_lead_to_another_offering(world):
    lead_id = welcomed(world)
    world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev0"})
    assert "Our next one is Friday Mixer, Lower Parel" in desk(world, lead_id)

    auto(world, "welcome")
    world.worker_pass()

    [(_, _, _, components)] = world.channel.templates
    assert components[0]["parameters"][1]["text"] == "Friday Mixer, Lower Parel"


def test_numbered_parameters_go_in_placeholder_order():
    """templates.yaml may list body 2 before body 1: WhatsApp fills numbered parameters by
    position, so they go out sorted by number."""
    from wingman_leads.knowledge.models import Template, TemplateVariable

    template = Template(
        name="t",
        language="en",
        status="approved",
        category="marketing",
        body="Hi {{1}}, see you at {{2}}",
        variables=[
            TemplateVariable(part="body", key="2"),
            TemplateVariable(part="body", key="1"),
        ],
    )
    [body] = template_sends.components(template, {"body 1": "Asha", "body 2": "Bandra"})
    assert [p["text"] for p in body["parameters"]] == ["Asha", "Bandra"]
    assert template_sends.render(template, {"body 1": "Asha", "body 2": "Bandra"}) == (
        "Hi Asha, see you at Bandra"
    )


@pytest.mark.parametrize("reason", ["timeout", "unclear"])
def test_an_api_send_with_an_unclear_outcome_is_not_sent_again(world, reason):
    """WhatsApp may have taken it: the id is kept, so sending it again sends nothing."""
    lead_id = welcomed(world)
    world.channel.fail_with = reason
    first = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")
    assert first.status_code == 502 and first.json()["error"]["code"] == "send_failed"

    world.channel.fail_with = None
    again = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")
    assert again.status_code == 200, again.text
    assert again.json()["duplicate"] is True and again.json()["message_id"] is None
    assert world.channel.templates == []
    [api_row] = [r for r in rows(world) if r.source == "api"]
    assert api_row.status == "unclear" and api_row.message_id is None


def test_an_api_send_that_surely_failed_can_be_tried_again(world):
    lead_id = welcomed(world)
    world.channel.fail_with = "unreachable"
    assert (
        api_send(
            world, lead_id=lead_id, external_send_id="s1", template="event_welcome"
        ).status_code
        == 502
    )
    world.channel.fail_with = None
    again = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")
    assert again.json()["duplicate"] is False
    assert len(world.channel.templates) == 1


def test_a_send_id_taken_meanwhile_sends_nothing(world, monkeypatch):
    """Two requests with one id for two leads: the second to reserve it sends nothing."""
    from wingman_leads.web import api

    asha = welcomed(world)
    ravi = welcomed(world, name="Ravi")
    with world.factory() as session:
        session.add(
            TemplateSend(
                lead_id=asha,
                template="event_welcome",
                language="en",
                source="api",
                status="unclear",
                external_id="s1",
                created_at=world.clock(),
            )
        )
        session.commit()
    # The other request hadn't committed when this one looked.
    monkeypatch.setattr(api, "_stored_send", lambda session, workspace_id, external_id: None)

    r = api_send(world, lead_id=ravi, external_send_id="s1", template="event_welcome")
    assert r.status_code == 409 and r.json()["error"]["code"] == "send_id_conflict"
    assert world.channel.templates == []


def test_carried_facts_come_from_the_language_sent():
    """An approved English payment template without the date, and a pending French one with
    it: the date isn't carried, so the payment request still waits for it."""
    from types import SimpleNamespace

    from wingman_leads.core import lead_facts
    from wingman_leads.knowledge.models import Template, TemplateVariable

    def template(language, status, sources):
        return Template(
            name="pay",
            language=language,
            status=status,
            category="utility",
            body=" ".join(f"{{{{{i}}}}}" for i in range(1, len(sources) + 1)),
            variables=[
                TemplateVariable(part="body", key=str(i), source=s)
                for i, s in enumerate(sources, start=1)
            ],
        )

    k = SimpleNamespace(
        templates=[
            template("fr", "pending", ["offering.payment_link", "offering.date"]),
            template("en", "approved", ["offering.payment_link"]),
        ]
    )
    assert lead_facts.sent_facts(k, "pay") == {"offering.payment_link"}
    assert lead_facts.sent_facts(SimpleNamespace(templates=k.templates[:1]), "pay") == set()


def test_the_desk_offers_a_template_without_a_path(tmp_path):
    import shutil

    from world import EVENTCO as FOLDER

    copy = tmp_path / "eventco"
    shutil.copytree(FOLDER, copy)
    (copy / "path.yaml").unlink()
    w = World(tmp_path, holder=KnowledgeHolder(copy))
    w.login()
    try:
        lead_id = w.inbound("Hi! Is the Saturday one still on?", name="Asha")
        assert f'href="/leads/{lead_id}/templates"' in desk(w, lead_id)
    finally:
        w.engine.dispose()


def test_the_lead_lock_holds_on_sqlite(world):
    """`lock_lead` (used by Send, the API and automatic sends) makes a second one wait until
    the first commits, on SQLite too, where FOR UPDATE alone locks nothing."""
    import threading
    import time

    lead_id = welcomed(world)
    first = world.factory()
    template_sends.lock_lead(first, lead_id)
    locked = []

    def second():
        with world.factory() as session:
            template_sends.lock_lead(session, lead_id)
            locked.append(time.monotonic())
            session.rollback()

    thread = threading.Thread(target=second)
    thread.start()
    time.sleep(0.5)
    assert locked == []  # waiting for the first
    released = time.monotonic()
    first.commit()
    first.close()
    thread.join(10)
    assert locked and locked[0] >= released


def test_an_unclear_send_never_lets_go_of_its_id(world, monkeypatch):
    """No rollback between the failed send and storing it: a request waiting with the same id
    would otherwise get in and send again."""
    from sqlalchemy.orm import Session

    lead_id = welcomed(world)
    world.channel.fail_with = "timeout"
    rollbacks = []
    original = Session.rollback

    def spy(self):
        rollbacks.append(1)
        return original(self)

    monkeypatch.setattr(Session, "rollback", spy)
    r = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")
    monkeypatch.setattr(Session, "rollback", original)

    assert r.status_code == 502
    assert rollbacks == []
    [api_row] = [r for r in rows(world) if r.source == "api"]
    assert api_row.status == "unclear" and "can't tell" in api_row.send_error


def test_desk_sends_run_off_the_event_loop(world):
    """A send waits on WhatsApp (up to its timeout): it must not hold up other requests."""
    import asyncio

    lead_id = welcomed(world)
    loops = []
    original = world.channel.send_template

    def recording(*args):
        try:
            asyncio.get_running_loop()
            loops.append("event loop")
        except RuntimeError:
            loops.append("thread")
        return original(*args)

    world.channel.send_template = recording
    [row] = rows(world)
    assert decide(world, lead_id, row.id, **WELCOME).status_code == 303
    assert len(world.channel.templates) == 1
    r = world.client.post(
        f"/leads/{lead_id}/templates",
        data={"template": "event_welcome", **{f"v:{k}": v for k, v in WELCOME.items()}},
    )
    assert r.status_code == 303, r.text
    assert loops == ["thread", "thread"]


def test_a_proposal_for_a_template_the_stage_no_longer_has_is_not_sent(world):
    """path.yaml gave the stage another template while the proposal waited: the old one is
    dropped, not sent (its prerequisites were checked against the new one)."""
    welcomed(world)
    auto(world, "welcome")
    k = world.holder.current
    path = k.path.model_copy(
        update={
            "stages": [
                s.model_copy(update={"template": "ticket_confirmation"}) if s.id == "welcome" else s
                for s in k.path.stages
            ]
        }
    )
    changed = k.model_copy(update={"path": path})
    with world.factory() as session:
        assert template_sends.send_due(session, world.core, changed, world.clock()) == 0
    assert world.channel.templates == []
    assert [r.status for r in rows(world)] == ["superseded"]
    assert template_sends.stale(rows(world)[0], changed)
    assert not template_sends.stale(rows(world)[0], k)


@pytest.mark.parametrize("how", ["api", "desk"])
def test_sending_a_stage_template_by_hand_retires_its_proposal(world, how):
    """Sent through the API or by hand: the stage's waiting proposal for the same template is
    done with, so the automatic pass can't send it again."""
    lead_id = welcomed(world)
    auto(world, "welcome")
    if how == "api":
        r = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")
    else:
        r = world.client.post(
            f"/leads/{lead_id}/templates",
            data={"template": "event_welcome", **{f"v:{k}": v for k, v in WELCOME.items()}},
        )
    assert r.status_code in (200, 303), r.text
    assert [r.status for r in rows(world) if r.source == "stage"] == ["superseded"]
    world.worker_pass()
    assert len(world.channel.templates) == 1


def test_a_live_update_keeps_the_owner_s_edited_proposal_values(world):
    """The stage section is redrawn by live updates; the page script puts the owner's edited
    values into the new form when it is the same proposal (checked in a browser too)."""
    import re

    script = world.client.get("/static/desk.js").text
    body = re.search(r"function keepEditedProposal\(detail\) \{(.*?)\n  \}\n", script, re.S)
    assert body, "keepEditedProposal is missing"
    code = body.group(1)
    assert 'getElementById("stage-proposal")' in code
    assert "input.value !== input.defaultValue" in code
    assert 'incoming.getAttribute("action") !== mine.getAttribute("action")' in code
    assert "keepEditedProposal(event.detail);" in script


# ---------------------------------------------------------------- live updates


def _poller(page: str) -> dict[str, str]:
    import re
    from urllib.parse import parse_qs, urlparse

    url = re.search(r'<div id="live"[^>]*hx-get="([^"]+)"', page).group(1)
    return {k: v[0] for k, v in parse_qs(urlparse(url.replace("&amp;", "&")).query).items()}


def test_a_failed_automatic_send_shows_on_an_open_desk(world):
    """The owner has the lead open; an automatic send fails (no message, no stage move): the
    next live update redraws the proposal with the reason, without a reload."""
    lead_id = welcomed(world)
    page = world.client.get(f"/leads/{lead_id}").text
    auto(world, "welcome")
    world.channel.fail_with = "unreachable"
    world.worker_pass()
    assert [r.send_error for r in rows(world)][0]

    live = world.client.get("/live", params=_poller(page))
    assert live.status_code == 200
    assert "WhatsApp couldn't be reached" in unescape(live.text)
    assert 'id="lead-path"' in live.text


def test_a_proposal_dealt_with_in_another_tab_leaves_an_open_desk(world):
    lead_id = welcomed(world)
    page = world.client.get(f"/leads/{lead_id}").text
    [row] = rows(world)
    assert decide(world, lead_id, row.id, action="dismiss").status_code == 303

    live = world.client.get("/live", params=_poller(page))
    assert live.status_code == 200
    assert 'id="lead-path"' in live.text and "proposes sending" not in live.text


# ---------------------------------------------------------------- header media (BW-109)

IMAGE = "https://example.com/mixer.jpg"


def welcome_with(fmt: str, link: str | None):
    template = next(
        t for t in KnowledgeHolder(EVENTCO).current.templates if t.name == "event_welcome"
    )
    return template.model_copy(update={"header_format": fmt, "header_media": link})


@pytest.mark.parametrize("fmt", ["image", "video", "document"])
def test_a_media_header_is_sent_with_its_link(fmt):
    template = welcome_with(fmt, IMAGE)

    found = template_sends.components(template, WELCOME)

    assert found[0] == {"type": "header", "parameters": [{"type": fmt, fmt: {"link": IMAGE}}]}
    assert found[1]["type"] == "body"


def test_a_media_header_with_no_link_cant_be_sent():
    template = welcome_with("image", None)

    with pytest.raises(template_sends.CantSend, match="image"):
        template_sends.send(None, None, None, template, WELCOME, sender="desk", now=None)


def test_the_media_header_is_shown_with_the_template():
    assert template_sends.header_note(welcome_with("image", IMAGE)) == f"With the image: {IMAGE}"
    assert template_sends.header_note(welcome_with("image", None)) == (
        "Its image header has no link: add header_media to it in templates.yaml"
    )
    assert template_sends.header_note(welcome_with(None, None)) is None


@pytest.fixture
def image_world(tmp_path):
    """EventCo with event_welcome given an image header and no link yet."""
    import shutil

    folder = tmp_path / "eventco"
    shutil.copytree(EVENTCO, folder)
    path = folder / "templates.yaml"
    text = path.read_text()
    path.write_text(
        text.replace("  purpose: welcome\n", "  purpose: welcome\n  header_format: image\n", 1)
    )
    w = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder))
    w.login()
    w.folder = folder
    yield w
    w.engine.dispose()


def test_the_desk_and_api_show_and_refuse_an_image_template_with_no_link(image_world):
    world = image_world
    lead_id = welcomed(world)
    assert "Its image header has no link" in desk(world, lead_id)
    page = unescape(world.client.get(f"/leads/{lead_id}/templates?template=event_welcome").text)
    assert "Its image header has no link" in page

    r = api_send(world, lead_id=lead_id, external_send_id="s1", template="event_welcome")
    assert r.status_code == 422 and r.json()["error"]["code"] == "missing_header_media"
    [send] = rows(world)
    decide(world, lead_id, send.id)
    assert world.channel.templates == []
    assert "header_media" in desk(world, lead_id)
