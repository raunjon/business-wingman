"""The drafting model chosen on Settings: used for the next draft, kept across restarts.

The app is built the way `wingman serve` builds it (`build_deps`), with only the Claude client
swapped for a stub that records each request.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from world import DEBOUNCE, EVENTCO, PASSWORD, START, Clock, result

from wingman_leads.core.worker import process_due
from wingman_leads.db.base import Base, make_engine
from wingman_leads.db.models import Draft
from wingman_leads.settings import Settings
from wingman_leads.web.app import build_deps, create_app


class StubClaude:
    """Answers every request with a valid draft, as the model the request asked for."""

    def __init__(self):
        self.calls: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.calls.append(request)
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text=result().model_dump_json())],
            model=request["model"],
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=5,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            ),
        )


class Wingman:
    """One running Wingman on a database file; a second one on the same file is a restart."""

    def __init__(self, db_url: str, clock: Clock, **env):
        settings = Settings(
            dashboard_password=PASSWORD,
            session_secret="test",
            database_url=db_url,
            knowledge_dir=EVENTCO,
            anthropic_api_key="sk-test",
            _env_file=None,
            **env,
        )
        self.deps = build_deps(settings)
        object.__setattr__(self.deps, "clock", clock)
        self.claude = StubClaude()
        self.deps.drafter._client = self.claude
        self.clock = clock
        self.client = TestClient(create_app(self.deps, start_worker=False), follow_redirects=False)
        assert self.client.post("/login", data={"password": PASSWORD}).status_code == 303

    def choose(self, model: str, effort: str = "medium"):
        return self.client.post("/settings/drafting", data={"model": model, "effort": effort})

    def draft_for(self, lead: str) -> Draft:
        """A lead writes in and the worker drafts the reply after the debounce."""
        with self.deps.session_factory() as session:
            self.deps.core.receive_inbound(
                session,
                channel="simulator",
                external_lead_id=lead,
                external_message_id=f"{lead}-m1",
                kind="text",
                body="How much is the Saturday mixer?",
                received_at=self.clock(),
                display_name=lead,
            )
            session.commit()
        self.clock.at += timedelta(seconds=DEBOUNCE + 1)
        with self.deps.session_factory() as session:
            [draft_id] = process_due(
                session,
                now=self.clock(),
                knowledge=self.deps.holder.current,
                drafter=self.deps.drafter,
                core=self.deps.core,
                notifier=self.deps.notifier,
                base_url="https://wingman.example.com",
                clock=self.clock,
            )
            return session.scalars(select(Draft).where(Draft.id == draft_id)).one()


@pytest.fixture
def db_url(tmp_path):
    url = f"sqlite:///{tmp_path / 'wingman.db'}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    engine.dispose()
    return url


@pytest.fixture
def clock():
    return Clock(START)


def selected(page: str, value: str) -> bool:
    return f'<option value="{value}" selected>' in page


def test_with_no_choice_and_no_env_model_drafts_use_the_cheapest(db_url, clock):
    wingman = Wingman(db_url, clock)

    draft = wingman.draft_for("asha")

    assert wingman.claude.calls[-1]["model"] == "claude-haiku-5-5"
    assert draft.model == "claude-haiku-5-5"
    assert selected(wingman.client.get("/settings").text, "claude-haiku-5-5")


def test_env_model_is_the_starting_choice(db_url, clock):
    wingman = Wingman(db_url, clock, wingman_model="claude-opus-5-5")

    assert wingman.draft_for("asha").model == "claude-opus-5-5"
    assert selected(wingman.client.get("/settings").text, "claude-opus-5-5")


def test_chosen_model_is_used_for_the_next_draft_and_survives_a_restart(db_url, clock):
    wingman = Wingman(db_url, clock, wingman_model="claude-opus-5-5")
    assert wingman.draft_for("asha").model == "claude-opus-5-5"

    response = wingman.choose("claude-sonnet-5-5", "high")
    assert response.status_code == 303

    draft = wingman.draft_for("ravi")
    assert draft.model == "claude-sonnet-5-5"
    assert wingman.claude.calls[-1]["output_config"]["effort"] == "high"

    restarted = Wingman(db_url, clock, wingman_model="claude-opus-5-5")
    page = restarted.client.get("/settings").text
    assert selected(page, "claude-sonnet-5-5") and selected(page, "high")
    assert restarted.draft_for("meera").model == "claude-sonnet-5-5"


def test_switching_models_changes_the_model_shown_on_the_next_draft(db_url, clock):
    wingman = Wingman(db_url, clock)

    wingman.choose("claude-opus-5-5")
    opus = wingman.draft_for("asha")
    wingman.choose("claude-haiku-5-5")
    haiku = wingman.draft_for("ravi")

    assert "Written by Claude Opus 5.5" in wingman.client.get(f"/leads/{opus.lead_id}").text
    assert "Written by Claude Haiku 5.5" in wingman.client.get(f"/leads/{haiku.lead_id}").text


@pytest.mark.parametrize("model", ["gpt-5", "claude-fable-5-2", ""])
def test_only_supported_models_can_be_saved(db_url, clock, model):
    wingman = Wingman(db_url, clock, wingman_model="claude-opus-5-5")

    response = wingman.choose(model)

    assert response.status_code == 400
    assert "not a model Wingman supports" in response.text
    assert wingman.draft_for("asha").model == "claude-opus-5-5"


def test_unknown_effort_is_refused(db_url, clock):
    wingman = Wingman(db_url, clock)

    assert wingman.choose("claude-opus-5-5", "max").status_code == 400
    assert wingman.draft_for("asha").model == "claude-haiku-5-5"


def test_drafting_choice_needs_login(db_url, clock):
    wingman = Wingman(db_url, clock)
    wingman.client.post("/logout")

    response = wingman.choose("claude-opus-5-5")

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    wingman.client.post("/login", data={"password": PASSWORD})
    assert selected(wingman.client.get("/settings").text, "claude-haiku-5-5")
