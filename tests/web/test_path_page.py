"""The conversion path on the Knowledge page (BW-66): the steps of path.yaml in plain words, and
path.yaml edited, checked and versioned like the other files."""

import re
import shutil
from html import unescape
from pathlib import Path

import pytest
from world import EVENTCO, World

from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import file_version


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


def world_for(tmp_path: Path, folder: Path) -> World:
    w = World(tmp_path, holder=KnowledgeHolder(folder))
    w.login()
    return w


def path_section(world: World) -> str:
    response = world.client.get("/knowledge")
    assert response.status_code == 200
    match = re.search(
        r'<section[^>]*aria-labelledby="path-heading".*?</section>', response.text, re.S
    )
    assert match, "no conversion path section"
    return unescape(re.sub(r"\s+", " ", match.group(0)))


def test_the_steps_are_shown_in_order_with_their_kind_and_template(tmp_path, folder):
    section = path_section(world_for(tmp_path, folder))

    steps = re.findall(r'<li class="path-step"[^>]*>(.*?)</li>', section)
    assert len(steps) == 5
    names = ["Welcome", "Answer questions", "Call", "Payment link", "Ticket"]
    kinds = ["Wingman", "Wingman", "You", "Wingman", "Wingman"]
    templates = ["event_welcome", None, None, "event_payment_link", "ticket_confirmation"]
    for step, name, kind, template in zip(steps, names, kinds, templates, strict=True):
        assert name in step
        assert kind in step
        if template:
            assert template in step
        else:
            assert "Template" not in step
    assert "the lead's first message" in steps[0]
    assert "asked price, asked venue, asked who comes" in steps[1]
    assert "Call went well" in steps[3]
    assert "date, price, payment link" in steps[3]
    assert "payment received" in steps[4]


def test_the_path_settings_are_shown(tmp_path, folder):
    section = path_section(world_for(tmp_path, folder))

    assert "Wingman closes" in section
    assert "ticket_confirmation" in section
    assert "120210000000001" in section and "Saturday Mixer, Bandra" in section


def test_a_template_that_cant_be_sent_yet_is_flagged(tmp_path, folder):
    text = (folder / "templates.yaml").read_text()
    (folder / "templates.yaml").write_text(text.replace("status: approved", "status: paused", 1))

    section = path_section(world_for(tmp_path, folder))

    assert "isn't approved on WhatsApp (it is paused)" in section


def test_without_a_path_it_says_how_to_add_one(tmp_path, folder):
    (folder / "path.yaml").unlink()

    section = path_section(world_for(tmp_path, folder))

    assert "No conversion path yet" in section
    assert "/knowledge/edit?file=path.yaml" in section


def test_a_broken_path_is_not_saved_from_the_editor(tmp_path, folder):
    world = world_for(tmp_path, folder)
    before = (folder / "path.yaml").read_bytes()
    broken = before.decode().replace("template: event_payment_link", "template: pay_now")

    response = world.client.post(
        "/knowledge/edit?file=path.yaml",
        data={"file": "path.yaml", "content": broken, "opened": file_version(before)},
    )

    assert response.status_code == 422
    assert "stage 'payment' sends template 'pay_now', which isn't in templates.yaml" in unescape(
        response.text
    )
    assert (folder / "path.yaml").read_bytes() == before


def test_a_good_path_edit_goes_live_as_a_version(tmp_path, folder):
    world = world_for(tmp_path, folder)
    before = (folder / "path.yaml").read_bytes()
    edited = before.decode().replace("name: Call", "name: Phone call")

    response = world.client.post(
        "/knowledge/edit?file=path.yaml",
        data={"file": "path.yaml", "content": edited, "opened": file_version(before)},
    )

    # Saved: back to the editor with "Saved", as for every file.
    assert response.status_code == 303
    assert "Phone call" in path_section(world)
    assert world.holder.current.path.stages[2].name == "Phone call"
