"""A draft's fact marks and a fact check of an edited reply, through the API (BW-132): what
the Desk's reply card shows, for a business's own system to show in its own chat."""

import shutil
from dataclasses import asdict

import pytest
from sqlalchemy import func, select
from world import EVENTCO, World, result

from wingman_leads.checks.run import check_reply, mark_facts
from wingman_leads.db.base import Base
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.web.api import MAX_TEXT

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
WRONG = "The Mixer is ₹1800, pay at https://elsewhere.example.com/pay."


@pytest.fixture
def folder(tmp_path):
    copy = tmp_path / "eventco"
    shutil.copytree(EVENTCO, copy)
    return copy


@pytest.fixture
def world(tmp_path, folder):
    w = World(tmp_path, api_key=KEY, holder=KnowledgeHolder(folder))
    yield w
    w.engine.dispose()


def waiting(world: World, **overrides) -> int:
    world.inbound()
    [draft_id] = world.draft(result(**overrides))
    return draft_id


def detail(world: World, draft_id: int) -> dict:
    response = world.client.get(f"/api/drafts/{draft_id}", headers=AUTH)
    assert response.status_code == 200
    return response.json()


def check(world: World, draft_id: int, body, headers=AUTH):
    return world.client.post(f"/api/drafts/{draft_id}/check", json=body, headers=headers)


def row_counts(world: World) -> dict[str, int]:
    """Rows in every table but `api_calls`, where every API request is counted for usage."""
    with world.factory() as session:
        return {
            t.name: session.scalar(select(func.count()).select_from(t))
            for t in Base.metadata.sorted_tables
            if t.name != "api_calls"
        }


def test_detail_marks_the_facts_as_the_desk_does(world):
    draft_id = waiting(world, reply=WRONG)
    draft = world.draft_row(draft_id)

    body = detail(world, draft_id)

    expected = mark_facts(WRONG, draft.citations, world.holder.current, draft.created_at)
    assert body["fact_marks"] == [asdict(m) for m in expected]
    kinds = [(WRONG[m["start"] : m["end"]], m["kind"], m["ok"]) for m in body["fact_marks"]]
    assert ("₹1800", "price", False) in kinds
    assert ("https://elsewhere.example.com/pay", "link", False) in kinds
    assert {f["code"] for f in body["checks_now"]} == {"price_mismatch", "unknown_url"}
    assert body["checks_now"] == [
        f.to_dict()
        for f in check_reply(
            WRONG, draft.citations, draft.categories, world.holder.current, draft.created_at
        )
    ]


def test_a_clean_draft_has_good_marks_and_no_failures(world):
    body = detail(world, waiting(world))

    assert {m["kind"] for m in body["fact_marks"]} >= {"price"}
    assert all(m["ok"] for m in body["fact_marks"])
    assert body["checks_now"] == []


def test_checks_now_follows_the_knowledge_while_check_failures_stay(world, folder):
    draft_id = waiting(world)
    assert detail(world, draft_id)["checks_now"] == []

    offerings = folder / "offerings.yaml"
    offerings.write_text(offerings.read_text().replace("price: 1500", "price: 2000", 1))
    world.holder.reload()

    body = detail(world, draft_id)
    assert [f["code"] for f in body["checks_now"]] == ["price_mismatch"]
    assert body["check_failures"] == []
    [price] = [m for m in body["fact_marks"] if m["kind"] == "price"]
    assert price["ok"] is False


def test_check_marks_an_edited_reply(world):
    draft_id = waiting(world)

    response = check(world, draft_id, {"text": WRONG})

    assert response.status_code == 200
    body = response.json()
    draft = world.draft_row(draft_id)
    expected = mark_facts(WRONG, draft.citations, world.holder.current, draft.created_at)
    assert body["fact_marks"] == [asdict(m) for m in expected]
    assert {f["code"] for f in body["check_failures"]} == {"price_mismatch", "unknown_url"}


def test_check_of_a_clean_edit_is_clean(world):
    draft_id = waiting(world, reply=WRONG)

    body = check(world, draft_id, {"text": "Yes, the Mixer is ₹1500."}).json()

    assert [m["ok"] for m in body["fact_marks"]] == [True]
    assert body["check_failures"] == []


def test_check_works_on_a_draft_already_decided(world):
    draft_id = waiting(world)
    sent = world.client.post(
        f"/api/drafts/{draft_id}/send", json={"decided_by": "Priya"}, headers=AUTH
    )
    assert sent.status_code == 200

    assert check(world, draft_id, {"text": WRONG}).status_code == 200


@pytest.mark.parametrize(
    "body",
    [{"text": ""}, {"text": "   "}, {"text": "x" * (MAX_TEXT + 1)}, {}, {"text": "a", "more": 1}],
)
def test_check_refuses_a_bad_body(world, body):
    response = check(world, waiting(world), body)

    assert response.status_code == 422


def test_check_of_an_unknown_draft_is_404(world):
    response = check(world, 999, {"text": "Hi"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_draft"


def test_check_needs_the_key(world):
    response = check(world, waiting(world), {"text": "Hi"}, headers={})

    assert response.status_code == 401


def test_check_writes_nothing_and_drafts_nothing(world):
    draft_id = waiting(world)
    before = row_counts(world)
    queued = list(world.drafter._queue)

    assert check(world, draft_id, {"text": WRONG}).status_code == 200

    assert row_counts(world) == before
    assert list(world.drafter._queue) == queued
    assert world.draft_row(draft_id).check_failures == []


def test_offsets_count_code_points(world):
    """An emoji outside the BMP is one code point (two UTF-16 units in JavaScript)."""
    text = "🎉 The Mixer is ₹1500."
    body = check(world, waiting(world), {"text": text}).json()

    [mark] = body["fact_marks"]
    assert mark["start"] == text.index("₹1500") == 15
    assert text[mark["start"] : mark["end"]] == "₹1500"


def test_openapi_documents_the_check(world):
    document = world.client.get("/api/openapi.json", headers=AUTH).json()
    operation = document["paths"]["/api/drafts/{draft_id}/check"]["post"]
    assert "example" in operation["requestBody"]["content"]["application/json"]
    assert "example" in operation["responses"]["200"]["content"]["application/json"]
    marks = document["components"]["schemas"]["DraftDetail"]["properties"]["fact_marks"]
    assert marks["type"] == "array"
