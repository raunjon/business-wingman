"""The approval queue and lead pages, driven through the web app like the owner's phone would.

Drafts come from the real worker with `FakeDrafter`, sent over a recording simulator channel.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.assistant.schema import DraftResult
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.core.worker import process_due
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import Draft, Message
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.notify.base import NullNotifier
from wingman_leads.settings import Settings
from wingman_leads.web.app import AppDeps, create_app

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"
PASSWORD = "correct horse"
DEBOUNCE = 20
START = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
REPLY = "The Saturday Mixer is ₹1500, one drink included."


class RecordingChannel(SimulatorChannel):
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_text(self, to: str, text: str) -> str:
        self.sent.append((to, text))
        return super().send_text(to, text)


class Clock:
    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def result(**overrides) -> DraftResult:
    fields = dict(
        categories=["price"],
        reply=REPLY,
        citations=["offering:ev1"],
        confidence="high",
        needs_human=False,
        needs_human_reason="",
        language="en",
    )
    fields.update(overrides)
    return DraftResult(**fields)


class World:
    """The app plus handles on its database, channel and clock, for arranging and asserting."""

    def __init__(self, tmp_path: Path):
        engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
        Base.metadata.create_all(engine)
        self.engine = engine
        self.factory = make_session_factory(engine)
        self.channel = RecordingChannel()
        self.core = MessagingCore({"simulator": self.channel}, lambda: DEBOUNCE)
        self.holder = KnowledgeHolder(EVENTCO)
        self.clock = Clock(START)
        settings = Settings(dashboard_password=PASSWORD, session_secret="test", _env_file=None)
        deps = AppDeps(
            settings=settings,
            holder=self.holder,
            core=self.core,
            session_factory=self.factory,
            clock=self.clock,
        )
        self.client = TestClient(create_app(deps, start_worker=False), follow_redirects=False)

    def login(self):
        assert self.client.post("/login", data={"password": PASSWORD}).status_code == 303

    def inbound(self, body="How much is the Saturday mixer?", lead="lead-1", name="Asha", n=1):
        with self.factory() as session:
            r = self.core.receive_inbound(
                session,
                channel="simulator",
                external_lead_id=lead,
                external_message_id=f"{lead}-m{n}",
                kind="text",
                body=body,
                received_at=self.clock(),
                display_name=name,
            )
            session.commit()
            return r.lead_id

    def draft(self, *results) -> list[int]:
        """Run the worker past the debounce with the given drafter results."""
        self.clock.at += timedelta(seconds=DEBOUNCE + 1)
        with self.factory() as session:
            return process_due(
                session,
                now=self.clock(),
                knowledge=self.holder.current,
                drafter=FakeDrafter(list(results)),
                core=self.core,
                notifier=NullNotifier(),
                base_url="https://wingman.example.com",
                clock=self.clock,
            )

    def draft_row(self, draft_id: int) -> Draft:
        with self.factory() as session:
            return session.get(Draft, draft_id)

    def outbound(self) -> list[Message]:
        with self.factory() as session:
            return list(session.scalars(select(Message).where(Message.direction == "out")))


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.login()
    yield w
    w.engine.dispose()


@pytest.fixture
def waiting(world):
    """Asha asked about the price; a draft waits for the owner."""
    lead_id = world.inbound()
    [draft_id] = world.draft(result())
    return lead_id, draft_id


# ---------------------------------------------------------------- login


def test_requires_login(tmp_path):
    w = World(tmp_path)
    for path in ("/", "/leads/1"):
        response = w.client.get(path)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
    for path in ("/drafts/1/send", "/leads/1/reply", "/leads/1/handled"):
        assert w.client.post(path, data={"text": "x"}).status_code == 303
    assert w.channel.sent == []
    w.engine.dispose()


# ---------------------------------------------------------------- queue


def test_empty_queue(world):
    response = world.client.get("/")
    assert response.status_code == 200
    assert "Nothing waiting" in response.text


def test_queue_shows_pending_draft(world, waiting):
    lead_id, _ = waiting
    world.clock.at += timedelta(minutes=5)

    response = world.client.get("/")

    assert response.status_code == 200
    assert "Asha" in response.text
    assert "price" in response.text
    assert REPLY in response.text
    assert f'href="/leads/{lead_id}"' in response.text
    assert "5 min" in response.text


def test_queue_shows_why_it_needs_the_owner(world):
    world.inbound("Is it safe to come alone?")
    world.draft(
        result(
            categories=["safety"],
            reply="Many guests come alone.",
            citations=["faq:coming-alone"],
            needs_human=True,
            needs_human_reason="Asks about personal safety",
        )
    )

    text = world.client.get("/").text

    assert "Asks about personal safety" in text
    assert "&#39;safety&#39; is sensitive" in text or "'safety' is sensitive" in text


def test_queue_is_oldest_first(world):
    world.inbound(lead="lead-1", name="Asha")
    world.draft(result())
    world.inbound(lead="lead-2", name="Bina")
    world.draft(result())

    text = world.client.get("/").text

    assert text.index("Asha") < text.index("Bina")


def test_queue_shows_a_drafter_error(world):
    world.inbound()
    world.draft("refused", "refused")

    text = world.client.get("/").text

    assert "Asha" in text
    assert "refused" in text


# ---------------------------------------------------------------- lead page


def test_lead_page_shows_conversation_draft_and_actions(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.get(f"/leads/{lead_id}")

    assert response.status_code == 200
    text = response.text
    assert "How much is the Saturday mixer?" in text
    assert REPLY in text
    # The cited entry by its name, not only its id.
    assert "Saturday Mixer, Bandra" in text
    assert f'action="/drafts/{draft_id}/send"' in text
    assert 'name="final_text"' in text
    assert f'action="/leads/{lead_id}/reply"' in text
    assert f'action="/leads/{lead_id}/handled"' in text
    for label in ("Send", "Edit", "Reply myself", "Handled outside"):
        assert label in text


def test_lead_page_shows_failed_checks_in_plain_words(world):
    lead_id = world.inbound()
    world.draft(result(reply="It is ₹999.", citations=["offering:ev1"]))

    text = world.client.get(f"/leads/{lead_id}").text

    assert "₹999" in text
    assert "Checks failed" in text


def test_lead_page_unknown_lead_is_404(world):
    assert world.client.get("/leads/999").status_code == 404


def test_lead_page_window_closed_hides_send(world, waiting):
    lead_id, draft_id = waiting
    world.clock.at += timedelta(hours=25)

    text = world.client.get(f"/leads/{lead_id}").text

    assert "24-hour" in text
    assert f'action="/drafts/{draft_id}/send"' not in text
    assert f'action="/leads/{lead_id}/reply"' not in text
    # The owner can still clear it from the queue.
    assert f'action="/leads/{lead_id}/handled"' in text


# ---------------------------------------------------------------- actions


def test_send_from_dashboard(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert world.draft_row(draft_id).status == "sent"
    assert [m.body for m in world.outbound()] == [REPLY]
    assert world.channel.sent == [("lead-1", REPLY)]
    assert "Asha" not in world.client.get("/").text


def test_edit_from_dashboard(world, waiting):
    _, draft_id = waiting

    response = world.client.post(
        f"/drafts/{draft_id}/send", data={"final_text": "₹1500, see you Saturday!"}
    )

    assert response.status_code == 303
    draft = world.draft_row(draft_id)
    assert draft.status == "sent_edited"
    assert draft.final_text == "₹1500, see you Saturday!"
    assert world.channel.sent == [("lead-1", "₹1500, see you Saturday!")]


def test_reply_myself_from_dashboard(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "Call me?"})

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert world.draft_row(draft_id).status == "replied_by_owner"
    assert world.channel.sent == [("lead-1", "Call me?")]


def test_reply_myself_empty_is_refused(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "  "})

    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}?error=empty"
    assert world.draft_row(draft_id).status == "pending"
    assert world.channel.sent == []


def test_handled_from_dashboard(world, waiting):
    lead_id, draft_id = waiting

    response = world.client.post(f"/leads/{lead_id}/handled")

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert world.draft_row(draft_id).status == "handled_outside"
    assert world.channel.sent == []
    assert "Nothing waiting" in world.client.get("/").text


def test_send_superseded_shows_error(world, waiting):
    lead_id, draft_id = waiting
    # The lead writes again before the owner taps Send on the old draft.
    world.inbound("Also, is there parking?", n=2)

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.status_code == 303
    assert response.headers["location"] == f"/leads/{lead_id}?error=superseded"
    assert world.channel.sent == []
    page = world.client.get(response.headers["location"])
    assert "wrote again" in page.text
    assert 'role="alert"' in page.text


def test_send_after_window_closed_shows_error(world, waiting):
    lead_id, draft_id = waiting
    world.clock.at += timedelta(hours=25)

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.headers["location"] == f"/leads/{lead_id}?error=window_closed"
    assert world.draft_row(draft_id).status == "expired"
    assert world.channel.sent == []
    assert "24-hour" in world.client.get(response.headers["location"]).text


def test_reply_after_window_closed_shows_error(world, waiting):
    lead_id, _ = waiting
    world.clock.at += timedelta(hours=25)

    response = world.client.post(f"/leads/{lead_id}/reply", data={"text": "Hi"})

    assert response.headers["location"] == f"/leads/{lead_id}?error=window_closed"
    assert world.channel.sent == []


def test_send_twice_shows_already_sent(world, waiting):
    lead_id, draft_id = waiting
    world.client.post(f"/drafts/{draft_id}/send")

    response = world.client.post(f"/drafts/{draft_id}/send")

    assert response.headers["location"] == f"/leads/{lead_id}?error=already_decided"
    assert len(world.channel.sent) == 1
    assert "already" in world.client.get(response.headers["location"]).text


def test_unknown_draft_or_lead_is_404(world):
    assert world.client.post("/drafts/999/send").status_code == 404
    assert world.client.post("/leads/999/reply", data={"text": "hi"}).status_code == 404
    assert world.client.post("/leads/999/handled").status_code == 404


def test_unknown_error_code_is_ignored(world, waiting):
    lead_id, _ = waiting
    response = world.client.get(f"/leads/{lead_id}?error=<script>")
    assert response.status_code == 200
    assert "<script>" not in response.text
