"""Which offering each lead is about (BW-74): the owner's choice, else the click-to-WhatsApp ad
the lead came from, else the model's suggestion, else the current offering."""

import copy
from html import unescape

import pytest
from test_webhook import deliver, payload
from world import World, result

from wingman_leads.core import lead_offerings
from wingman_leads.db.models import Lead, LeadOffering

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
AD = "120210000000001"  # mapped to ev1 in EventCo's path.yaml


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, whatsapp=True, api_key=KEY)
    w.login()
    yield w
    w.engine.dispose()


def from_ad(ad_id: str, n: int = 1) -> dict:
    data = copy.deepcopy(payload("text"))
    message = data["entry"][0]["changes"][0]["value"]["messages"][0]
    message["id"] = f"wamid.ad-{n}"
    message["referral"] = {
        "source_url": "https://fb.me/abc",
        "source_id": ad_id,
        "source_type": "ad",
        "headline": "Saturday Mixer",
        "body": "Meet new people this Saturday",
        "media_type": "image",
    }
    return data


def link(w: World, lead_id: int | None = None):
    with w.factory() as session:
        if lead_id is None:
            lead_id = session.query(Lead.id).scalar()
        return lead_offerings.current(session, lead_id, w.holder.current)


def history(w: World) -> list[tuple[str, str]]:
    with w.factory() as session:
        rows = session.query(LeadOffering).order_by(LeadOffering.id).all()
        return [(r.offering_id, r.how) for r in rows]


def page(w: World, url: str) -> str:
    r = w.client.get(url)
    assert r.status_code == 200, r.text
    return unescape(r.text)


def test_a_lead_from_a_mapped_ad_is_about_its_offering(world):
    assert deliver(world, from_ad(AD)).status_code == 200

    found = link(world)
    assert (found.offering_id, found.how, found.suggested) == ("ev1", "ad", False)
    assert history(world) == [("ev1", "ad")]


def test_an_unknown_ad_falls_back_to_the_current_offering(world):
    deliver(world, from_ad("999"))

    found = link(world)
    assert (found.offering_id, found.how) == ("ev1", "current")
    assert history(world) == []


def test_a_relay_lead_with_an_ad_id_is_linked(world):
    body = {
        "external_lead_id": "919812345678",
        "external_message_id": "wamid.in-1",
        "body": "Hi, is this on Saturday?",
        "ad_id": AD,
    }
    r = world.client.post("/api/messages/inbound", json=body, headers=AUTH)

    assert r.status_code == 200, r.text
    found = link(world, r.json()["lead_id"])
    assert (found.offering_id, found.how) == ("ev1", "ad")


def test_the_models_guess_is_a_suggestion_until_the_owner_confirms_it(world):
    lead_id = world.inbound("Is the November one on again?")
    world.draft(result(offering="ev0"))

    found = link(world, lead_id)
    assert (found.offering_id, found.how, found.suggested) == ("ev0", "model", True)
    assert "Suggested" in page(world, f"/leads/{lead_id}")

    r = world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev0"})

    assert r.status_code == 303
    found = link(world, lead_id)
    assert (found.offering_id, found.how, found.suggested) == ("ev0", "owner", False)


def test_an_unknown_offering_from_the_model_is_ignored(world):
    lead_id = world.inbound()
    world.draft(result(offering="ev9"))

    assert link(world, lead_id).how == "current"
    assert history(world) == []


def test_the_model_doesnt_override_an_ad(world):
    deliver(world, from_ad(AD))
    world.draft(result(offering="ev0"))

    assert link(world).offering_id == "ev1"
    assert history(world) == [("ev1", "ad")]


def test_the_owners_choice_wins_and_history_is_kept(world):
    deliver(world, from_ad(AD))
    lead_id = link(world).lead_id

    r = world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev0"})
    assert r.status_code == 303
    deliver(world, from_ad(AD, n=2))
    world.draft(result(offering="ev1"))

    found = link(world, lead_id)
    assert (found.offering_id, found.how) == ("ev0", "owner")
    assert history(world) == [("ev1", "ad"), ("ev0", "owner")]
    html = page(world, f"/leads/{lead_id}")
    assert "Friday Mixer, Lower Parel" in html
    assert "Chosen by you" in html


def test_choosing_an_offering_that_doesnt_exist_is_refused(world):
    lead_id = world.inbound()

    r = world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev9"})

    assert r.status_code == 422
    assert history(world) == []


def test_the_drafter_is_told_the_leads_offering(world):
    deliver(world, from_ad(AD))
    world.draft(result())

    assert world.drafter.offerings == ["ev1"]


def test_the_offering_shows_on_the_desk_and_the_leads_page(world):
    deliver(world, from_ad(AD))
    lead_id = link(world).lead_id

    desk = page(world, f"/leads/{lead_id}")
    assert "Saturday Mixer, Bandra" in desk and "From an ad" in desk
    assert "Saturday Mixer, Bandra" in page(world, "/leads")


def test_with_no_current_offering_a_lead_has_none(tmp_path):
    from pathlib import Path

    from world import EVENTCO

    from wingman_leads.knowledge.holder import KnowledgeHolder

    folder = tmp_path / "k"
    folder.mkdir()
    for f in Path(EVENTCO).iterdir():
        if f.is_file():
            (folder / f.name).write_bytes(f.read_bytes())
    text = (folder / "offerings.yaml").read_text().replace("status: current", "status: past")
    (folder / "offerings.yaml").write_text(text)
    w = World(tmp_path, holder=KnowledgeHolder(folder))
    lead_id = w.inbound()

    assert link(w, lead_id) is None


def test_the_models_guess_may_name_the_offering_as_cited(world):
    lead_id = world.inbound()
    world.draft(result(offering="offering:ev0"))

    assert (link(world, lead_id).offering_id, link(world, lead_id).how) == ("ev0", "model")


def test_a_later_guess_replaces_an_earlier_one(world):
    lead_id = world.inbound()
    world.draft(result(offering="ev0"))
    world.inbound("And the Saturday one?", n=2)
    world.draft(result(offering="ev1"), result(offering="ev1"))

    assert link(world, lead_id).offering_id == "ev1"
    assert history(world) == [("ev0", "model"), ("ev1", "model")]


def test_a_link_to_a_removed_offering_no_longer_blocks_new_ones(world):
    from wingman_leads.db.models import LeadOffering

    lead_id = world.inbound()
    with world.factory() as session:
        session.add(LeadOffering(lead_id=lead_id, offering_id="gone", how="owner"))
        session.add(LeadOffering(lead_id=lead_id, offering_id="gone", how="ad", ad_id="1"))
        session.commit()
    world.draft(result(offering="ev0"))

    assert (link(world, lead_id).offering_id, link(world, lead_id).how) == ("ev0", "model")


def test_moving_a_lead_supersedes_its_waiting_draft_and_drafts_again(world):
    from wingman_leads.db.models import Draft

    lead_id = world.inbound()
    [first] = world.draft(result())
    assert world.draft_row(first).status == "pending"

    world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev0"})

    assert world.draft_row(first).status == "superseded"
    world.queue_drafts(result())
    [second] = world.worker_pass()
    assert world.drafter.offerings[-1] == "ev0"
    with world.factory() as session:
        assert session.get(Draft, second).status == "pending"


def test_a_draft_written_before_a_move_is_never_sent(world):
    lead_id = world.inbound()
    world.set_auto("price")
    real = world.drafter.draft

    def move_meanwhile(k, history, now, offering_id=None, missing=None, status=None):
        with world.factory() as session:
            lead_offerings.choose(session, lead_id, "ev0", k, now)
            session.commit()
        return real(k, history, now, offering_id, missing, status=status)

    world.drafter.draft = move_meanwhile
    world.draft(result())
    world.drafter.draft = real

    assert world.outbound() == []
    world.queue_drafts(result())
    world.worker_pass()
    assert world.drafter.offerings[-1] == "ev0"


def test_choosing_the_offering_the_lead_already_has_keeps_the_draft(world):
    lead_id = world.inbound()
    [first] = world.draft(result())

    world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev1"})

    assert world.draft_row(first).status == "pending"


def test_an_open_desk_shows_an_offering_change_made_elsewhere(world):
    from test_live_updates import _poll, _poller

    lead_id = world.inbound()
    world.draft(result(offering="ev0"))
    page = world.client.get(f"/leads/{lead_id}").text
    assert "Confirm" in page

    # Confirmed in another tab: the offering stays ev0, so no draft is touched.
    world.client.post(f"/leads/{lead_id}/offering", data={"offering_id": "ev0"})
    update = _poll(world, _poller(page))

    assert update.status_code == 200
    section = update.text[update.text.index('id="lead-offering"') :]
    section = section[: section.index("</section>")]
    assert "Chosen by you" in section and "Confirm" not in section
