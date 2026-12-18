"""A running Wingman with offerings served from a stubbed JSON endpoint (BW-26)."""

import json
import shutil
from pathlib import Path

import httpx
import pytest
from world import EVENTCO, World, result

from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.offerings_api import OfferingsApi

SAMPLE = (EVENTCO.parent / "api" / "eventco-offerings.json").read_bytes()
URL = "https://shop.example.com/api/offerings"


class Endpoint:
    def __init__(self):
        self.status = 200
        self.body = SAMPLE

    def handler(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(self.status, content=self.body)

    def set_price(self, price: int) -> None:
        offerings = json.loads(SAMPLE)
        offerings[0]["price"] = price
        self.body = json.dumps(offerings).encode()


@pytest.fixture
def endpoint() -> Endpoint:
    return Endpoint()


@pytest.fixture
def world(tmp_path: Path, endpoint: Endpoint) -> World:
    folder = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, folder)
    (folder / "offerings.yaml").unlink()
    with (folder / "settings.yaml").open("a") as f:
        f.write(f"offerings_url: {URL}\n")
    client = httpx.Client(transport=httpx.MockTransport(endpoint.handler))
    api = OfferingsApi(client=client, saved_copy=tmp_path / "data" / "offerings.json")
    w = World(tmp_path, holder=KnowledgeHolder(folder, api))
    w.login()
    return w


def test_drafts_cite_api_offerings_and_record_their_version(world):
    world.inbound()
    (draft_id,) = world.draft(result())

    draft = world.draft_row(draft_id)
    assert draft.citations == ["offering:ev1"]
    assert draft.check_failures == []
    assert draft.knowledge_version == world.holder.current.version


def test_price_change_reaches_the_next_draft_without_reload(world, endpoint):
    new_reply = "The Saturday Mixer is ₹1800, one drink included."
    world.inbound()
    (stale,) = world.draft(result(reply=new_reply))
    assert world.draft_row(stale).check_failures  # ₹1800 isn't the price yet
    old_version = world.holder.current.version

    endpoint.set_price(1800)
    world.holder.refresh()  # what the background refresh does every OFFERINGS_REFRESH_SECONDS
    world.inbound(body="And the price again?", n=2)
    (fresh,) = world.draft(result(reply=new_reply))

    draft = world.draft_row(fresh)
    assert draft.check_failures == []
    assert draft.knowledge_version == world.holder.current.version != old_version


def test_api_offerings_show_on_the_knowledge_page(world, endpoint):
    endpoint.set_price(1800)
    world.holder.refresh()

    page = world.client.get("/knowledge").text

    assert "offering:ev1" in page and "1800" in page


def test_settings_page_says_where_offerings_come_from(world):
    page = world.client.get("/settings").text

    assert 'id="offerings-source"' in page
    assert "offerings_url" in page
    assert 'id="offerings-error"' not in page


def test_failed_refresh_shows_the_error_and_keeps_the_version(world, endpoint):
    live = world.holder.current.version
    endpoint.status = 503

    world.holder.refresh()
    page = world.client.get("/settings").text

    assert 'id="offerings-error"' in page
    assert "answered HTTP 503" in page
    assert f"Version {live} is still live" in page
    assert world.client.get("/healthz").json()["knowledge_version"] == live


def test_reload_with_the_api_down_shows_the_error(world, endpoint):
    live = world.holder.current.version
    endpoint.body = b"not json"

    response = world.client.post("/settings/reload")

    assert response.status_code == 422
    assert "Reload failed" in response.text and "not valid JSON" in response.text
    assert world.holder.current.version == live


def test_settings_page_without_api_says_nothing_about_it(tmp_path):
    w = World(tmp_path)
    w.login()

    assert "offerings-source" not in w.client.get("/settings").text
