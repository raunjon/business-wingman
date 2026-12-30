"""A whole app on a file database, with handles on its channel, clock and drafter.

Shared by the web tests: drafts come from the real worker with `FakeDrafter`, messages go out
over a recording simulator channel, and time only moves when a test moves it.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.assistant.schema import DraftResult
from wingman_leads.channels.base import ChannelError
from wingman_leads.channels.relay import RelayChannel
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.channels.whatsapp_cloud import CheckError, NumberCheck
from wingman_leads.core.integration import Integration
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.core.worker import process_due
from wingman_leads.core.workspace_settings import WorkspaceSettings
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import CategorySetting, Draft, Message
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.settings import Settings
from wingman_leads.web.app import AppDeps, create_app

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"
PASSWORD = "correct horse"
DEBOUNCE = 20
START = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
REPLY = "The Saturday Mixer is ₹1500, one drink included."


# A WhatsApp configuration for webhook tests; the payloads in `payloads/` use this phone number.
WHATSAPP_PHONE_NUMBER_ID = "106540352242922"
WHATSAPP_APP_SECRET = "test-app-secret"
WHATSAPP_VERIFY_TOKEN = "test-verify-token"
WHATSAPP_SETTINGS = {
    "whatsapp_access_token": "EAAG-test-token",
    "whatsapp_phone_number_id": WHATSAPP_PHONE_NUMBER_ID,
    "whatsapp_app_secret": WHATSAPP_APP_SECRET,
    "whatsapp_verify_token": WHATSAPP_VERIFY_TOKEN,
}


EVENTS_URL = "https://operator.example.com/wingman/events"
EVENTS_SECRET = "events-secret-0123456789abcdef01234567"
EVENTS_SETTINGS = {"events_url": EVENTS_URL, "events_secret": EVENTS_SECRET}


class RecordingChannel(SimulatorChannel):
    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        # The buttons each text send was given (BW-94), None when left out; one per `sent`.
        self.buttons: list[list[str] | None] = []
        # Templates sent (BW-81): (to, name, language, components).
        self.templates: list[tuple[str, str, str, list[dict]]] = []
        # Set to a `ChannelError` reason to make every send fail with it.
        self.fail_with: str | None = None

    def send_text(self, to: str, text: str, **kwargs) -> str:
        if self.fail_with is not None:
            raise ChannelError(self.fail_with)
        self.sent.append((to, text))
        self.buttons.append(list(kwargs["buttons"]) if "buttons" in kwargs else None)
        return super().send_text(to, text)

    def send_template(self, to: str, name: str, language: str, components: list[dict]) -> str:
        if self.fail_with is not None:
            raise ChannelError(self.fail_with)
        self.templates.append((to, name, language, components))
        return super().send_template(to, name, language, components)


class WhatsAppRecordingChannel(RecordingChannel):
    """Like the Cloud API: returns `wamid`s and reports delivery later through the webhook."""

    reports_delivery = True

    def __init__(self):
        super().__init__()
        # What the settings page's "Check connection" gets: set to a `CheckError` reason to fail.
        self.number = NumberCheck(
            display_phone_number="+91 98100 00000", verified_name="EventCo", quality_rating="GREEN"
        )
        self.check_fails_with: str | None = None
        self.checks = 0

    def send_text(self, to: str, text: str, **kwargs) -> str:
        super().send_text(to, text, **kwargs)
        return f"wamid.out-{len(self.sent)}"

    def send_template(self, to: str, name: str, language: str, components: list[dict]) -> str:
        super().send_template(to, name, language, components)
        return f"wamid.tpl-{len(self.templates)}"

    def check_number(self) -> NumberCheck:
        self.checks += 1
        if self.check_fails_with is not None:
            raise CheckError(self.check_fails_with)
        return self.number


class RecordingNotifier:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def notify(self, title: str, body: str, url: str) -> None:
        self.sent.append((title, body, url))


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

    def __init__(
        self,
        tmp_path: Path,
        *,
        simulator_enabled: bool = True,
        holder: KnowledgeHolder | None = None,
        whatsapp: bool = False,
        api_key: str | None = None,
        relay: RelayChannel | None = None,
        relay_client=None,
        events: bool = False,
        templates_source=None,
        claude=None,
        settings: dict | None = None,
    ):
        settings = Settings(
            dashboard_password=PASSWORD,
            session_secret="test",
            simulator_enabled=simulator_enabled,
            _env_file=None,
            wingman_api_key=api_key,
            **(EVENTS_SETTINGS if events else {}),
            **(WHATSAPP_SETTINGS if whatsapp else {}),
            **(settings or {}),
        )
        engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
        Base.metadata.create_all(engine)
        self.engine = engine
        # Where relay replies and events go (BW-129): `.env`'s values (with `events`, EVENTS_URL
        # is set), or what a test sets over the API. Every change writes its events while there
        # is an events URL.
        self.settings = WorkspaceSettings(settings)
        self.integration = Integration(self.settings)
        self.factory = make_session_factory(engine, events=self.integration.events_enabled)
        self.integration.load(self.factory)
        self.channel = WhatsAppRecordingChannel() if whatsapp else RecordingChannel()
        # What the app (not the worker) tells the owner, e.g. a reply that wasn't delivered.
        self.notifier = RecordingNotifier()
        channels = {"simulator": self.channel}
        if whatsapp:
            # Replies to WhatsApp leads are recorded on the same channel.
            channels["whatsapp_cloud"] = self.channel
        # Leads a business's own system passes in through the API. With `relay_client`, replies
        # go where the integration says now; unconfigured by default, they are refused.
        if relay is None:
            relay = RelayChannel(client=relay_client, target=self.integration.relay)
        channels["relay"] = relay
        self.core = MessagingCore(channels, lambda: DEBOUNCE)
        self.holder = holder if holder is not None else KnowledgeHolder(EVENTCO)
        self.clock = Clock(START)
        # The app's drafter: tests queue results on it with `queue_drafts`.
        self.drafter = FakeDrafter([])
        deps = AppDeps(
            settings=settings,
            holder=self.holder,
            core=self.core,
            session_factory=self.factory,
            drafter=self.drafter,
            notifier=self.notifier,
            clock=self.clock,
            templates_source=templates_source,
            claude=claude,
            integration=self.integration,
            workspace_settings=self.settings,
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

    def set_auto(self, *category_ids: str) -> None:
        """Let the worker send drafts in these categories without the owner."""
        with self.factory() as session:
            for category_id in category_ids:
                session.add(CategorySetting(category_id=category_id, mode="auto"))
            session.commit()

    def queue_drafts(self, *results) -> None:
        """What the app's drafter returns next, in order."""
        self.drafter._queue.extend(results)

    def draft(self, *results) -> list[int]:
        """Run the worker past the debounce with the given drafter results."""
        self.queue_drafts(*results)
        self.clock.at += timedelta(seconds=DEBOUNCE + 1)
        return self.worker_pass()

    def worker_pass(self) -> list[int]:
        """One worker pass at the current time; its alerts go to `self.notifier`."""
        with self.factory() as session:
            return process_due(
                session,
                now=self.clock(),
                knowledge=self.holder.current,
                drafter=self.drafter,
                core=self.core,
                notifier=self.notifier,
                base_url="https://wingman.example.com",
                clock=self.clock,
            )

    def draft_row(self, draft_id: int) -> Draft:
        with self.factory() as session:
            return session.get(Draft, draft_id)

    def outbound(self) -> list[Message]:
        with self.factory() as session:
            return list(session.scalars(select(Message).where(Message.direction == "out")))
