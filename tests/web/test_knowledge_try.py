"""Try the knowledge draft (BW-114): the reply from the draft knowledge beside the live one, for
a lead or a typed message; nothing is sent or saved except the Claude spend."""

import dataclasses
import shutil

import httpx
import pytest
from github_fake import REPO, TOKEN, GitHub
from sqlalchemy import func, select
from world import EVENTCO, World

from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.assistant.schema import DraftOutcome, DraftResult
from wingman_leads.db.models import (
    ApiKey,
    ClaudeCall,
    Draft,
    Event,
    KnowledgeDraft,
    LeadOffering,
    LeadSignal,
    Message,
    TemplateSend,
)
from wingman_leads.knowledge.github import GitHubClient
from wingman_leads.knowledge.holder import KnowledgeHolder, KnowledgeRepo
from wingman_leads.knowledge.loader import FILES

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
PAID = "Paid parking at the venue"


class KnowledgeEcho:
    """A drafter whose reply is the parking answer of the knowledge it was given, and which
    reports tokens like a real call, so the spend is recorded."""

    def __init__(self):
        self.versions: list[str] = []

    def draft(self, k, history, now, offering_id=None, missing=None, status=None):
        self.versions.append(k.version)
        result = DraftResult(
            categories=[k.categories[0].id],
            reply=k.entry("faq:parking").answer,
            citations=["faq:parking"],
            confidence="high",
            needs_human=False,
            needs_human_reason="",
            language="en",
            offering="ev1",
            signals=[],
        )
        return DraftOutcome(
            result=result,
            error=None,
            model="claude-haiku-5-5",
            prompt_version=PROMPT_VERSION,
            input_tokens=100,
            output_tokens=10,
        )


def example_files() -> dict[str, bytes]:
    return {n: (EVENTCO / n).read_bytes() for n in FILES if (EVENTCO / n).exists()}


@pytest.fixture
def github():
    return GitHub(example_files())


@pytest.fixture
def world(tmp_path, github):
    folder = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, folder)
    client = GitHubClient(REPO, TOKEN, client=httpx.Client(transport=httpx.MockTransport(github)))
    w = World(tmp_path, holder=KnowledgeHolder(folder, repo=KnowledgeRepo(client)), api_key=KEY)
    w.echo = KnowledgeEcho()
    state = w.client.app.state
    state.deps = dataclasses.replace(state.deps, drafter=w.echo)
    w.login()
    yield w
    w.engine.dispose()


def save_parking_edit(world) -> None:
    faqs = (EVENTCO / "faqs.yaml").read_text()
    assert "limited street parking" in faqs
    revision = world.client.get("/api/knowledge/files/faqs.yaml", headers=AUTH).json()["revision"]
    r = world.client.put(
        "/api/knowledge/files/faqs.yaml",
        headers=AUTH,
        json={"text": faqs.replace("limited street parking", PAID, 1), "revision": revision},
    )
    assert r.status_code == 200, r.text


def counts(world) -> dict[str, int]:
    tables = (Draft, Event, LeadOffering, LeadSignal, Message, TemplateSend, KnowledgeDraft)
    with world.factory() as s:
        return {t.__name__: s.scalar(select(func.count()).select_from(t)) for t in tables}


def test_each_side_is_drafted_from_its_own_knowledge(world):
    save_parking_edit(world)
    lead = world.inbound("Is there parking?")
    before = counts(world)

    page = world.client.post("/knowledge/draft/try", data={"lead_id": str(lead)})

    assert page.status_code == 200, page.text
    live, draft = page.text.split('id="draft-heading"')
    assert PAID not in live and "limited street parking" in live
    assert PAID in draft
    assert world.echo.versions == [world.holder.current.version, _draft_version(world)]
    # Nothing written but the spend: no draft, offering link, signal, message or event.
    assert counts(world) == before


def test_a_typed_message_and_the_api(world):
    save_parking_edit(world)
    before = counts(world)

    r = world.client.post(
        "/api/knowledge/draft/try", headers=AUTH, json={"message": "Where do I park?"}
    )

    assert r.status_code == 200, r.text
    body = r.json()
    assert PAID in body["draft"]["reply"] and PAID not in body["live"]["reply"]
    assert body["draft"]["citations"] == ["faq:parking"]
    assert body["draft"]["version"] == _draft_version(world)
    assert body["live"]["version"] == world.holder.current.version
    assert body["draft"]["needs_person"] is False, body["draft"]["reasons"]
    assert counts(world) == before


def test_spend_is_counted_against_the_calling_key_or_wingman_itself(world):
    save_parking_edit(world)
    world.client.post("/api/knowledge/draft/try", headers=AUTH, json={"message": "Parking?"})
    world.client.post("/knowledge/draft/try", data={"message": "Parking?"})

    with world.factory() as s:
        key = s.scalars(select(ApiKey)).first()
        calls = [(c.kind, c.api_key_id) for c in s.scalars(select(ClaudeCall))]
    assert calls == [("draft_try", key.id)] * 2 + [("draft_try", None)] * 2


def test_refused_with_no_draft_a_failing_one_or_no_input(world, github):
    r = world.client.post("/api/knowledge/draft/try", headers=AUTH, json={"message": "Hi"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "no_draft"
    assert world.client.get("/knowledge/draft/try").status_code == 303

    save_parking_edit(world)
    # A draft that no longer passes (as after a base it can't be rebased onto cleanly).
    with world.factory() as s:
        row = s.scalars(select(KnowledgeDraft)).first()
        row.files = {**row.files, "faqs.yaml": "faqs: [not, valid"}
        s.commit()
    r = world.client.post("/api/knowledge/draft/try", headers=AUTH, json={"message": "Hi"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "draft_failing"
    assert r.json()["error"]["problems"]
    page = world.client.post("/knowledge/draft/try", data={"message": "Hi"})
    assert page.status_code == 409 and 'id="try-refused"' in page.text
    assert world.echo.versions == []


def test_no_input_and_an_unknown_lead(world):
    save_parking_edit(world)
    r = world.client.post("/api/knowledge/draft/try", headers=AUTH, json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "no_input"
    r = world.client.post("/api/knowledge/draft/try", headers=AUTH, json={"lead_id": 999})
    assert r.status_code == 404 and r.json()["error"]["code"] == "unknown_lead"


def test_without_a_repo_there_is_nothing_to_try(tmp_path):
    w = World(tmp_path, api_key=KEY)
    w.login()
    try:
        r = w.client.post("/api/knowledge/draft/try", headers=AUTH, json={"message": "Hi"})
        assert r.status_code == 404 and r.json()["error"]["code"] == "not_from_repo"
        assert w.client.post("/knowledge/draft/try", data={"message": "Hi"}).status_code == 404
    finally:
        w.engine.dispose()


def test_the_draft_panel_links_to_the_try_page(world):
    save_parking_edit(world)
    assert 'href="/knowledge/draft/try"' in world.client.get("/knowledge").text
    page = world.client.get("/knowledge/draft/try").text
    assert "two Claude calls" in page or "costs nothing" in page


def _draft_version(world) -> str:
    with world.factory() as s:
        return s.scalars(select(KnowledgeDraft)).first().version
