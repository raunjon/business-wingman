import threading
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.exc import OperationalError

from wingman_leads.assistant.drafter import FakeDrafter
from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.assistant.schema import DraftResult
from wingman_leads.channels.base import ChannelError
from wingman_leads.channels.simulator import SimulatorChannel
from wingman_leads.core import redraft, worker
from wingman_leads.core.actions import handled_outside, reply_myself
from wingman_leads.core.delivery import NOT_DELIVERED, needs_answer_again
from wingman_leads.core.messaging import MessagingCore
from wingman_leads.core.worker import CLAIM_LEASE_SECONDS, process_due
from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.db.models import CategorySetting, Draft, Lead, Message
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Knowledge

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
BASE_URL = "https://wingman.example.com"
DEBOUNCE = 20
QUESTION = "How much is the Saturday mixer? Call me on 98765 43210"


@pytest.fixture(scope="module")
def k() -> Knowledge:
    return load_knowledge(EXAMPLES / "eventco")


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'wingman.db'}"


@pytest.fixture
def factory(db_url):
    """A file database, so a second session (another worker, a restart) sees committed work."""
    engine = make_engine(db_url)
    Base.metadata.create_all(engine)
    yield make_session_factory(engine)
    engine.dispose()


@pytest.fixture
def session(factory):
    with factory() as s:
        yield s


@pytest.fixture
def channel():
    return RecordingChannel()


@pytest.fixture
def core(channel):
    return MessagingCore({"simulator": channel}, lambda: DEBOUNCE)


@pytest.fixture
def notifier():
    return RecordingNotifier()


class RecordingChannel(SimulatorChannel):
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def send_text(self, to: str, text: str) -> str:
        self.sent.append((to, text))
        return super().send_text(to, text)


class RecordingNotifier:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def notify(self, title: str, body: str, url: str) -> None:
        self.sent.append((title, body, url))


class BrokenNotifier:
    def notify(self, title: str, body: str, url: str) -> None:
        raise RuntimeError("ntfy is down")


def clean(**overrides) -> DraftResult:
    fields = dict(
        categories=["price"],
        reply="Tickets are ₹1500, one drink included.",
        citations=["offering:ev1"],
        confidence="high",
        needs_human=False,
        needs_human_reason="",
        language="en",
    )
    fields.update(overrides)
    return DraftResult(**fields)


def inbound(core, session, at, message_id="m1", body=QUESTION, kind="text", lead="lead-1"):
    result = core.receive_inbound(
        session,
        channel="simulator",
        external_lead_id=lead,
        external_message_id=message_id,
        kind=kind,
        body=body,
        received_at=at,
    )
    session.commit()
    return result


def run(session, k, drafter, core, notifier, at, clock=None):
    return process_due(
        session,
        now=at,
        knowledge=k,
        drafter=drafter,
        core=core,
        notifier=notifier,
        base_url=BASE_URL,
        clock=clock or (lambda: at),
    )


def set_auto(session, *category_ids):
    for category_id in category_ids:
        session.add(CategorySetting(category_id=category_id, mode="auto"))
    session.commit()


def drafts(session):
    return session.scalars(select(Draft).order_by(Draft.id)).all()


def outbound(session):
    return session.scalars(select(Message).where(Message.direction == "out")).all()


def due(now):
    return now + timedelta(seconds=DEBOUNCE + 1)


# ---------------------------------------------------------------- the ticket's "Done when"


def test_due_lead_gets_pending_draft_and_notification(session, k, core, notifier, channel, now):
    first = inbound(core, session, now)
    drafter = FakeDrafter([clean()])

    created = run(session, k, drafter, core, notifier, due(now))

    [draft] = drafts(session)
    assert created == [draft.id]
    assert draft.status == "pending"
    assert draft.reply == "Tickets are ₹1500, one drink included."
    assert draft.categories == ["price"]
    assert draft.covers_up_to_message_id == first.message_id
    assert channel.sent == []
    [(title, body, url)] = notifier.sent
    assert url == f"{BASE_URL}/leads/{first.lead_id}"
    assert "'price' is set to approval" in body
    for text in (title, body):
        assert "Saturday mixer" not in text and "98765" not in text
    lead = session.get(Lead, first.lead_id)
    assert lead.draft_due_at is None
    assert lead.draft_claimed_at is None


def test_draft_records_model_versions_tokens_and_time(session, k, core, notifier, now):
    inbound(core, session, now)

    run(session, k, FakeDrafter([clean()]), core, notifier, due(now))

    [draft] = drafts(session)
    assert (draft.model, draft.prompt_version) == ("fake", PROMPT_VERSION)
    assert draft.knowledge_version == k.version
    assert draft.created_at == due(now)
    assert draft.check_failures == []
    assert draft.input_tokens == 0 and draft.output_tokens == 0


def test_auto_category_sends(session, k, core, notifier, channel, now):
    first = inbound(core, session, now)
    set_auto(session, "price")

    created = run(session, k, FakeDrafter([clean()]), core, notifier, due(now))

    [draft] = drafts(session)
    assert created == [draft.id]
    assert draft.status == "auto_sent"
    assert draft.decided_at == due(now)
    [message] = outbound(session)
    assert (message.sender, message.draft_id) == ("assistant", draft.id)
    assert channel.sent == [("lead-1", draft.reply)]
    assert notifier.sent == []
    assert session.get(Lead, first.lead_id).resolved_up_to_message_id == first.message_id


def test_check_failure_blocks_auto(session, k, core, notifier, channel, now):
    inbound(core, session, now)
    set_auto(session, "price")

    run(session, k, FakeDrafter([clean(reply="Tickets are ₹1200.")]), core, notifier, due(now))

    [draft] = drafts(session)
    assert draft.status == "pending"
    assert draft.check_failures[0]["code"] == "price_mismatch"
    assert channel.sent == []
    assert "check failed: price_mismatch" in notifier.sent[0][1]


def test_drafter_error_queues_needs_human(session, k, core, notifier, channel, now):
    first = inbound(core, session, now)
    set_auto(session, "price")

    run(session, k, FakeDrafter(["api_error: APIConnectionError"]), core, notifier, due(now))

    [draft] = drafts(session)
    assert draft.status == "pending"
    assert draft.needs_human is True
    assert draft.needs_human_reason == "drafting failed"
    assert draft.error == "api_error: APIConnectionError"
    assert draft.reply == ""
    assert channel.sent == []
    assert len(notifier.sent) == 1
    assert session.get(Lead, first.lead_id).draft_due_at is None


def test_drafter_that_raises_queues_needs_human(session, k, core, notifier, now):
    class Crashing:
        def draft(self, *args, **kwargs):
            raise RuntimeError("bug")

    inbound(core, session, now)

    run(session, k, Crashing(), core, notifier, due(now))

    [draft] = drafts(session)
    assert draft.needs_human is True
    assert draft.error == "drafter_crashed: RuntimeError"


def test_running_twice_drafts_once(session, k, core, notifier, now):
    inbound(core, session, now)
    drafter = FakeDrafter([clean(), clean()])

    first = run(session, k, drafter, core, notifier, due(now))
    second = run(session, k, drafter, core, notifier, due(now) + timedelta(minutes=5))

    assert len(first) == 1
    assert second == []
    assert len(drafts(session)) == 1
    assert len(drafter.calls) == 1


def test_not_due_yet(session, k, core, notifier, now):
    inbound(core, session, now)
    drafter = FakeDrafter([clean()])

    assert run(session, k, drafter, core, notifier, now + timedelta(seconds=10)) == []
    assert drafter.calls == []
    assert drafts(session) == []


def test_notifier_failure_does_not_block_the_draft(session, k, core, now):
    first = inbound(core, session, now)

    created = run(session, k, FakeDrafter([clean()]), core, BrokenNotifier(), due(now))

    [draft] = drafts(session)
    assert created == [draft.id]
    assert draft.status == "pending"
    assert session.get(Lead, first.lead_id).draft_due_at is None


# ---------------------------------------------------------------- the rest of plan Task 8


def test_non_text_skips_drafter(session, k, core, notifier, now):
    inbound(core, session, now, kind="other", body=None)
    drafter = FakeDrafter([clean()])

    run(session, k, drafter, core, notifier, due(now))

    assert drafter.calls == []
    [draft] = drafts(session)
    assert (draft.status, draft.needs_human) == ("pending", True)
    assert draft.needs_human_reason == "non-text message"
    assert draft.reply == ""
    assert notifier.sent[0][1] == "non-text message"


def test_handled_non_text_does_not_block_later_text(session, k, core, notifier, now):
    first = inbound(core, session, now, kind="other", body=None)
    run(session, k, FakeDrafter([]), core, notifier, due(now))
    # What "Handled outside" (BW-17) will do: close the draft and move the watermark.
    [held] = drafts(session)
    held.status = "handled_outside"
    session.get(Lead, first.lead_id).resolved_up_to_message_id = first.message_id
    session.commit()

    later = now + timedelta(minutes=5)
    inbound(core, session, later, message_id="m2", body="And what time does it start?")
    drafter = FakeDrafter([clean()])
    run(session, k, drafter, core, notifier, due(later))

    assert len(drafter.calls) == 1
    assert drafts(session)[-1].needs_human_reason != "non-text message"


def test_overlapping_calls_make_one_draft(factory, session, k, core, notifier, channel, now):
    inbound(core, session, now)
    set_auto(session, "price")
    inner_results = []

    class Reentrant(FakeDrafter):
        def draft(self, *args, **kwargs):
            with factory() as other:
                inner_results.append(
                    run(other, k, FakeDrafter([clean()]), core, notifier, due(now))
                )
            return super().draft(*args, **kwargs)

    run(session, k, Reentrant([clean()]), core, notifier, due(now))

    assert inner_results == [[]]
    assert len(drafts(session)) == 1
    assert len(outbound(session)) == 1


@pytest.mark.parametrize(("age", "processed"), [(CLAIM_LEASE_SECONDS + 1, True), (299, False)])
def test_stale_claim_is_retried(session, k, core, notifier, now, age, processed):
    first = inbound(core, session, now)
    at = due(now)
    session.get(Lead, first.lead_id).draft_claimed_at = at - timedelta(seconds=age)
    session.commit()

    created = run(session, k, FakeDrafter([clean()]), core, notifier, at)

    assert bool(created) is processed


def test_inbound_during_drafting_keeps_new_due(session, k, core, notifier, channel, now):
    first = inbound(core, session, now)
    set_auto(session, "price")
    during = due(now)

    class Interrupted(FakeDrafter):
        def draft(self, *args, **kwargs):
            if not self.calls:
                inbound(core, session, during, message_id="m2", body="Also, is parking free?")
            return super().draft(*args, **kwargs)

    drafter = Interrupted([clean(), clean()])
    assert run(session, k, drafter, core, notifier, during) == []

    [stale] = drafts(session)
    assert stale.status == "superseded"
    assert channel.sent == [] and notifier.sent == []
    lead = session.get(Lead, first.lead_id)
    assert lead.draft_claimed_at is None
    assert lead.draft_due_at == during + timedelta(seconds=DEBOUNCE)

    created = run(session, k, drafter, core, notifier, lead.draft_due_at)

    assert len(created) == 1
    texts = [item.text for item in drafter.calls[1]]
    assert QUESTION in texts and "Also, is parking free?" in texts
    assert drafts(session)[-1].status == "auto_sent"


def test_owner_reply_racing_publish_discards_draft(factory, session, k, core, notifier, now):
    """The owner's Reply myself holds the lead lock (still sending) while the worker publishes:
    publishing waits for it, then sees the lead answered and discards its draft."""
    first = inbound(core, session, now)
    set_auto(session, "price")
    entered, release = threading.Event(), threading.Event()

    class SlowChannel(RecordingChannel):
        def send_text(self, to, text):
            entered.set()
            release.wait(5)
            return super().send_text(to, text)

    slow = SlowChannel()
    owner_core = MessagingCore({"simulator": slow}, lambda: DEBOUNCE)

    def owner():
        with factory() as s:
            reply_myself(s, first.lead_id, "Calling you now.", core=owner_core, now=due(now))

    owner_thread = threading.Thread(target=owner)

    class OwnerStartsReplying(FakeDrafter):
        def draft(self, *args, **kwargs):
            owner_thread.start()
            assert entered.wait(5)  # the owner now holds the lock, mid-send
            # Let the owner commit only once publishing is already waiting for the lock.
            threading.Timer(0.3, release.set).start()
            return super().draft(*args, **kwargs)

    assert run(session, k, OwnerStartsReplying([clean()]), core, notifier, due(now)) == []
    owner_thread.join(10)

    [stale] = drafts(session)
    assert stale.status == "superseded"
    assert [m.sender for m in outbound(session)] == ["owner"]
    assert core.channels["simulator"].sent == [] and notifier.sent == []


@pytest.mark.parametrize("action", ["reply_myself", "handled_outside"])
@pytest.mark.parametrize("auto", [False, True])
def test_owner_action_during_drafting_discards_draft(
    session, k, core, notifier, channel, now, auto, action
):
    first = inbound(core, session, now)
    if auto:
        set_auto(session, "price")
    owner_reply = "Calling you now."

    class OwnerAnswers(FakeDrafter):
        def draft(self, *args, **kwargs):
            if action == "reply_myself":
                reply_myself(session, first.lead_id, owner_reply, core=core, now=due(now))
            else:
                handled_outside(session, first.lead_id, now=due(now))
            return super().draft(*args, **kwargs)

    assert run(session, k, OwnerAnswers([clean()]), core, notifier, due(now)) == []

    [stale] = drafts(session)
    assert stale.status == "superseded"
    assert notifier.sent == []
    # The assistant sent nothing; the only outbound is the owner's own reply, if any.
    expected = [("lead-1", owner_reply)] if action == "reply_myself" else []
    assert channel.sent == expected
    assert all(m.sender == "owner" for m in outbound(session))
    lead = session.get(Lead, first.lead_id)
    assert lead.draft_due_at is None and lead.draft_claimed_at is None


def test_auto_send_advances_watermark(session, k, core, notifier, now):
    first = inbound(core, session, now)
    set_auto(session, "price")
    run(session, k, FakeDrafter([clean()]), core, notifier, due(now))
    assert session.get(Lead, first.lead_id).resolved_up_to_message_id == first.message_id

    later = now + timedelta(minutes=2)
    second = inbound(core, session, later, message_id="m2", body="Can I bring a friend?")
    drafter = FakeDrafter([clean()])
    run(session, k, drafter, core, notifier, due(later))

    assert len(drafter.calls) == 1
    assert drafts(session)[-1].covers_up_to_message_id == second.message_id


def test_nothing_unanswered_is_skipped(session, k, core, notifier, now):
    first = inbound(core, session, now)
    lead = session.get(Lead, first.lead_id)
    lead.resolved_up_to_message_id = first.message_id
    session.commit()
    drafter = FakeDrafter([clean()])

    assert run(session, k, drafter, core, notifier, due(now)) == []
    assert drafter.calls == []
    lead = session.get(Lead, first.lead_id)
    assert lead.draft_due_at is None and lead.draft_claimed_at is None


def test_history_passed_to_drafter(session, k, core, notifier, now):
    inbound(core, session, now, message_id="m1", body="Hi")
    inbound(core, session, now + timedelta(seconds=4), message_id="m2", body="Price?")
    drafter = FakeDrafter([clean()])

    run(session, k, drafter, core, notifier, due(now + timedelta(seconds=4)))

    assert len(drafts(session)) == 1
    [history] = drafter.calls
    assert [(i.direction, i.text) for i in history] == [("in", "Hi"), ("in", "Price?")]


def test_one_failing_lead_does_not_stop_others(session, k, core, notifier, now, monkeypatch):
    a = inbound(core, session, now, message_id="a1", lead="lead-a")
    b = inbound(core, session, now + timedelta(seconds=1), message_id="b1", lead="lead-b")
    calls = []

    def checks_failing_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("bug in a check")
        return []

    monkeypatch.setattr(worker, "run_checks", checks_failing_once)
    at = due(now + timedelta(seconds=1))

    created = run(session, k, FakeDrafter([clean(), clean()]), core, notifier, at)

    [draft] = drafts(session)
    assert created == [draft.id]
    assert draft.lead_id == b.lead_id
    # The failed lead keeps its claim, so it is retried after the lease, not on every pass.
    failed = session.get(Lead, a.lead_id)
    assert failed.draft_claimed_at == at
    assert failed.draft_due_at is not None


def test_due_lead_processed_after_restart(factory, k, core, notifier, now):
    """Review Focus 5: draft_due_at is stored, so a fresh process still drafts the lead."""
    with factory() as before_restart:
        inbound(core, before_restart, now)

    with factory() as after_restart:
        created = run(after_restart, k, FakeDrafter([clean()]), core, notifier, due(now))

    assert len(created) == 1


def test_failed_automatic_send_queues_for_owner(session, k, notifier, now):
    class DownChannel(SimulatorChannel):
        def send_text(self, to: str, text: str) -> str:
            raise ConnectionError("channel down")

    core = MessagingCore({"simulator": DownChannel()}, lambda: DEBOUNCE)
    first = inbound(core, session, now)
    set_auto(session, "price")

    created = run(session, k, FakeDrafter([clean()]), core, notifier, due(now))

    [draft] = drafts(session)
    assert created == [draft.id]
    assert draft.status == "pending"
    assert outbound(session) == []
    assert notifier.sent[0][1] == "sending failed"
    lead = session.get(Lead, first.lead_id)
    assert lead.resolved_up_to_message_id is None
    assert lead.draft_due_at is None and lead.draft_claimed_at is None


@pytest.mark.parametrize("reason", ["cannot_receive", "timeout", "unclear", "token"])
def test_automatic_send_refused_by_whatsapp_queues_for_owner(session, k, notifier, now, reason):
    class RefusingChannel(SimulatorChannel):
        def send_text(self, to: str, text: str) -> str:
            raise ChannelError(reason)

    core = MessagingCore({"simulator": RefusingChannel()}, lambda: DEBOUNCE)
    inbound(core, session, now)
    set_auto(session, "price")

    run(session, k, FakeDrafter([clean()]), core, notifier, due(now))

    [draft] = drafts(session)
    assert draft.status == "pending"
    assert outbound(session) == []
    # The owner sees why on the lead page, including whether it may have arrived anyway.
    assert draft.send_error.startswith("Wingman tried to send this reply automatically.")
    assert ChannelError(reason).args[0] in draft.send_error
    unknown = reason in ("timeout", "unclear")
    assert notifier.sent[0][1] == (
        "sending failed; it may have reached the lead" if unknown else "sending failed"
    )


def test_failed_automatic_send_for_another_reason_is_saved_on_the_draft(session, k, notifier, now):
    class BrokenChannel(SimulatorChannel):
        def send_text(self, to: str, text: str) -> str:
            raise RuntimeError("bug")

    core = MessagingCore({"simulator": BrokenChannel()}, lambda: DEBOUNCE)
    inbound(core, session, now)
    set_auto(session, "price")

    run(session, k, FakeDrafter([clean()]), core, notifier, due(now))

    [draft] = drafts(session)
    assert draft.send_error.startswith("Wingman tried to send this reply automatically.")
    assert "bug" not in draft.send_error


def test_late_older_inbound_during_drafting_is_still_answered(session, k, core, notifier, now):
    """A retried message delivered during drafting, timestamped before the last one, doesn't
    move draft_due_at; superseding the draft must not drop it."""
    first = inbound(core, session, now)
    at = due(now)

    class LateRetry(FakeDrafter):
        def draft(self, *args, **kwargs):
            if not self.calls:
                inbound(core, session, now - timedelta(minutes=1), message_id="m0", body="Hello?")
            return super().draft(*args, **kwargs)

    drafter = LateRetry([clean(), clean()])
    assert run(session, k, drafter, core, notifier, at) == []

    lead = session.get(Lead, first.lead_id)
    assert lead.draft_due_at is not None and lead.draft_due_at <= at
    assert lead.draft_claimed_at is None

    created = run(session, k, drafter, core, notifier, at)

    assert len(created) == 1
    assert "Hello?" in [item.text for item in drafter.calls[1]]


def test_claim_lease_starts_when_the_lead_is_claimed(factory, session, k, core, notifier, now):
    """A pass that started long ago stamps each claim with the current time, so a second caller
    can't take over a lead the first is still drafting."""
    first = inbound(core, session, now)
    pass_started = due(now)
    claimed = pass_started + timedelta(seconds=CLAIM_LEASE_SECONDS + 60)
    seen, inner = [], []

    class Watching(FakeDrafter):
        def draft(self, *args, **kwargs):
            with factory() as other:
                seen.append(other.get(Lead, first.lead_id).draft_claimed_at)
                later = claimed + timedelta(seconds=1)
                inner.append(run(other, k, FakeDrafter([clean()]), core, notifier, later))
            return super().draft(*args, **kwargs)

    created = run(session, k, Watching([clean()]), core, notifier, pass_started, lambda: claimed)

    assert seen == [claimed]
    assert inner == [[]]
    assert len(created) == 1
    assert drafts(session)[0].created_at == claimed
    assert len(drafts(session)) == 1


def test_draft_is_discarded_when_its_claim_was_taken_over(session, k, core, notifier, channel, now):
    first = inbound(core, session, now)
    set_auto(session, "price")
    at = due(now)
    other_claim = at + timedelta(seconds=CLAIM_LEASE_SECONDS + 1)

    class Slow(FakeDrafter):
        def draft(self, *args, **kwargs):
            # Another caller took the lead over after the lease ran out.
            session.get(Lead, first.lead_id).draft_claimed_at = other_claim
            session.commit()
            return super().draft(*args, **kwargs)

    assert run(session, k, Slow([clean()]), core, notifier, at) == []

    [stale] = drafts(session)
    assert stale.status == "superseded"
    assert channel.sent == [] and notifier.sent == []
    lead = session.get(Lead, first.lead_id)
    assert lead.draft_claimed_at == other_claim  # the other caller's claim is left alone
    assert lead.draft_due_at is not None


def test_window_is_checked_when_the_draft_is_published(session, k, core, notifier, channel, now):
    """Claimed just inside the 24-hour window, published just after it: nothing is sent."""
    first = inbound(core, session, now)
    set_auto(session, "price")
    window_end = now + timedelta(hours=24)
    times = iter([window_end - timedelta(seconds=5), window_end + timedelta(seconds=5)])

    created = run(session, k, FakeDrafter([clean()]), core, notifier, due(now), lambda: next(times))

    [draft] = drafts(session)
    assert created == [draft.id]
    assert draft.status == "pending"
    assert channel.sent == []
    assert "the 24-hour reply window is closed" in notifier.sent[0][1]
    assert session.get(Lead, first.lead_id).draft_claimed_at is None


def test_message_after_claim_postpones_the_draft(session, k, core, notifier, now, monkeypatch):
    """A message committed between the claim and the read moves draft_due_at; this pass
    releases the lead without drafting, and the new due time drafts once for both."""
    first = inbound(core, session, now)
    at = due(now)
    claim = worker._claim

    def claim_then_message(*args):
        due_at = claim(*args)
        inbound(core, session, at, message_id="m2", body="Also, parking?")
        return due_at

    monkeypatch.setattr(worker, "_claim", claim_then_message)
    drafter = FakeDrafter([clean(), clean()])

    assert run(session, k, drafter, core, notifier, at) == []
    assert drafter.calls == [] and drafts(session) == []
    lead = session.get(Lead, first.lead_id)
    assert lead.draft_due_at == at + timedelta(seconds=DEBOUNCE)
    assert lead.draft_claimed_at is None

    monkeypatch.setattr(worker, "_claim", claim)
    created = run(session, k, drafter, core, notifier, lead.draft_due_at)

    assert len(created) == 1 and len(drafts(session)) == 1
    assert len(notifier.sent) == 1


def test_publish_holds_the_write_lock_before_reading_the_lead(
    db_url, session, k, core, notifier, now, monkeypatch
):
    """SQLite ignores FOR UPDATE: publishing must take the write lock before it reads the lead,
    or another worker could take the lead over between that read and the draft being stored."""
    inbound(core, session, now)
    other = create_engine(db_url, connect_args={"timeout": 0.1})
    attempts = []
    new_draft = worker._new_draft

    def another_worker_writes_meanwhile(*args):
        try:
            with other.begin() as conn:
                conn.execute(update(Lead).values(draft_claimed_at=None))
            attempts.append("written")
        except OperationalError:
            attempts.append("locked")
        return new_draft(*args)

    monkeypatch.setattr(worker, "_new_draft", another_worker_writes_meanwhile)
    created = run(session, k, FakeDrafter([clean()]), core, notifier, due(now))
    other.dispose()

    assert attempts == ["locked"]
    assert len(created) == 1


# ---------------------------------------------------------------- a failed reply (BW-31)


def failed_reply_while_lead_writes_again(session, k, core, now):
    """The owner answered, the lead wrote again (drafting scheduled), then Meta reported the
    owner's answer as failed: a held 'not delivered' draft now waits beside the scheduled work."""
    first = inbound(core, session, now)
    message_id = core.send_text(
        session, lead_id=first.lead_id, text="₹1500.", sender="owner", now=now
    )
    session.commit()
    inbound(core, session, now + timedelta(seconds=5), message_id="m2", body="And Sunday?")
    held = needs_answer_again(
        session,
        session.get(Message, message_id),
        "This number can't receive the message.",
        now=now + timedelta(seconds=6),
        knowledge_version=k.version,
    )
    session.commit()
    return first.lead_id, held


def test_a_new_draft_replaces_a_held_failure_draft(session, k, core, notifier, now):
    lead_id, held = failed_reply_while_lead_writes_again(session, k, core, now)

    run(session, k, FakeDrafter([clean()]), core, notifier, due(now + timedelta(seconds=5)))

    session.expire_all()
    pending = [d for d in drafts(session) if d.status == "pending"]
    assert [d.id for d in pending] != [held.id] and len(pending) == 1
    assert held.status == "superseded"
    # The owner still learns the earlier answer never arrived.
    assert pending[0].send_error.startswith("Your reply didn't reach the lead.")


def test_a_redraft_keeps_a_held_failure_draft_with_nothing_to_answer(session, k, core, now):
    """A payment or outcome (BW-93) after a failed reply that answered everything: the hold
    stays, so the lead stays waiting for the owner."""
    first = inbound(core, session, now)
    message_id = core.send_text(
        session, lead_id=first.lead_id, text="₹1500.", sender="owner", now=now
    )
    lead = session.get(Lead, first.lead_id)
    # The reply answered everything, so nothing is left to draft.
    lead.resolved_up_to_message_id, lead.draft_due_at = first.message_id, None
    session.commit()
    held = needs_answer_again(
        session,
        session.get(Message, message_id),
        "This number can't receive the message.",
        now=now + timedelta(seconds=6),
        knowledge_version=k.version,
    )
    session.commit()

    redraft.waiting(session, lead, now + timedelta(seconds=7))
    session.commit()

    session.expire_all()
    assert held.status == "pending"
    assert lead.draft_due_at is None


def test_a_redraft_keeps_the_warning_of_a_draft_it_supersedes(session, k, core, notifier, now):
    lead_id, held = failed_reply_while_lead_writes_again(session, k, core, now)
    run(session, k, FakeDrafter([clean()]), core, notifier, due(now + timedelta(seconds=5)))
    session.expire_all()
    [waiting] = [d for d in drafts(session) if d.status == "pending"]
    assert waiting.send_error.startswith("Your reply didn't reach the lead.")

    later = due(now + timedelta(seconds=5)) + timedelta(seconds=1)
    redraft.waiting(session, session.get(Lead, lead_id), later)
    session.commit()

    session.expire_all()
    assert waiting.status == "superseded"
    [hold] = [d for d in drafts(session) if d.status == "pending"]
    assert (hold.needs_human_reason, hold.send_error) == (NOT_DELIVERED, waiting.send_error)

    run(session, k, FakeDrafter([clean()]), core, notifier, later)
    session.expire_all()
    [again] = [d for d in drafts(session) if d.status == "pending"]
    assert again.id != hold.id and hold.status == "superseded"
    assert again.send_error == waiting.send_error


def test_an_automatic_answer_also_closes_the_held_draft(session, k, core, notifier, now):
    set_auto(session, "price")
    lead_id, held = failed_reply_while_lead_writes_again(session, k, core, now)

    run(session, k, FakeDrafter([clean()]), core, notifier, due(now + timedelta(seconds=5)))

    session.expire_all()
    assert held.status == "superseded"
    assert [d.status for d in drafts(session) if d.id != held.id] == ["auto_sent"]
