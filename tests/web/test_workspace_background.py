"""Background work for every workspace (BW-124): the worker's pass, events, refresh and sync, setup
runs and the live cursor, each on a workspace's own knowledge, channels and settings, with no
workspace holding up another. Two workspaces, acme and bolt, made over the admin API."""

import base64
import logging
import threading
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from setup_world import PROPOSAL, StubClient, response, tool_use
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from test_workspace_channels import (
    ADMIN_KEY,
    HOST_TOPIC,
    Net,
    admin,
    deliver,
    delivery,
    deps,
    make,
    rows,
    sender,
    types_to,
    wait_until,
    write_in,
)
from test_workspace_knowledge import write_folder
from world import World, result

from wingman_leads.assistant.drafter import ClaudeDrafter
from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.assistant.schema import DraftOutcome
from wingman_leads.core import live, worker
from wingman_leads.core.event_sender import waiting_workspaces
from wingman_leads.core.worker import WorkerThread
from wingman_leads.db.models import (
    CategorySetting,
    ClaudeCall,
    Draft,
    Event,
    Lead,
    Message,
    SetupProposal,
    StageSetting,
    TemplateSend,
    Workspace,
)
from wingman_leads.knowledge import workspaces as holders_module
from wingman_leads.knowledge.workspaces import EachWorkspace, KnowledgeNotReady
from wingman_leads.web import app as app_module


class Echo:
    """Drafts by citing the current offering of the knowledge it is given, and says whose."""

    def __init__(self):
        self.drafted: list[str] = []
        # Called as each draft is being written.
        self.during = lambda offering_id: None

    def draft(self, k, history, now, offering_id=None, missing=None, status=None):
        cited = next(o.id for o in k.offerings if o.status == "current")
        self.drafted.append(cited)
        self.during(cited)
        return DraftOutcome(
            result=result(reply=f"See you at {cited}.", citations=[f"offering:{cited}"]),
            error=None,
            model="claude-haiku-5-5",
            prompt_version=PROMPT_VERSION,
            input_tokens=1,
            output_tokens=1,
        )


@pytest.fixture
def net(monkeypatch) -> Net:
    net = Net()
    monkeypatch.setattr(app_module, "httpx", SimpleNamespace(Client=net.client))
    return net


@pytest.fixture
def world(tmp_path, net):
    w = World(
        tmp_path,
        events=True,
        settings={
            "wingman_admin_key": ADMIN_KEY,
            "wingman_secrets_key": base64.b64encode(b"k" * 32).decode(),
            "ntfy_url": "https://ntfy.example.com",
            "ntfy_topic": HOST_TOPIC,
            "public_base_url": "https://wingman.example.com",
            "knowledge_root": tmp_path / "workspaces",
            "offerings_saved_copy": tmp_path / "data" / "offerings.json",
        },
    )
    with w.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        session.commit()
    w.root = tmp_path / "workspaces"
    w.echo = deps(w).drafter = Echo()
    yield w
    deps(w).holders.stop()
    w.engine.dispose()


@pytest.fixture
def two(world):
    """Both with knowledge of their own: acme's offering is acme1, bolt's is bolt1."""
    for slug in ("acme", "bolt"):
        write_folder(world.root / slug, slug)
    return make(world, "acme"), make(world, "bolt")


def auto(world, *spaces):
    """Replies about a price go out without a person."""
    with sessionmaker(world.engine)() as session:
        for space in spaces:
            session.add(CategorySetting(workspace_id=space.id, category_id="price", mode="auto"))
        session.commit()


def run_pass(world, thread=None) -> list[int]:
    """The worker's pass, past the debounce."""
    world.clock.at += timedelta(seconds=60)
    return (thread or WorkerThread(deps(world), interval=1)).run_once(now=world.clock())


def due(world) -> set[tuple[int, str]]:
    return {
        (lead.workspace_id, lead.external_id)
        for lead in rows(world, Lead, Lead.draft_due_at.is_not(None))
    }


# ---------------------------------------------------------------- the worker


def test_one_pass_drafts_for_each_from_its_own_knowledge_through_its_own_channel(world, net, two):
    acme, bolt = two
    auto(world, *two)
    for space in two:
        write_in(world, space)
    world.inbound()

    created = run_pass(world)

    drafts = {d.workspace_id: d for d in rows(world, Draft)}
    assert sorted(created) == sorted(d.id for d in drafts.values())
    assert {id: (d.citations, d.status) for id, d in drafts.items()} == {
        1: (["offering:ev1"], "pending"),
        acme.id: (["offering:acme1"], "auto_sent"),
        bolt.id: (["offering:bolt1"], "auto_sent"),
    }
    holders = deps(world).holders
    assert {id: d.knowledge_version for id, d in drafts.items()} == {
        id: holders.get(id).current.version for id in (1, acme.id, bolt.id)
    }
    for space in two:
        [request] = net.to(f"{space.slug}.example/send")
        assert f"See you at {space.slug}1." in request.content.decode()
    assert due(world) == set()


def test_one_without_knowledge_is_skipped_and_reported_and_the_others_go_on(world, two, caplog):
    acme, _ = two
    bare = make(world, "bare")
    write_in(world, acme)
    write_in(world, bare)
    thread = WorkerThread(deps(world), interval=1)

    with caplog.at_level(logging.WARNING, logger="wingman_leads.core.worker"):
        run_pass(world, thread)
        run_pass(world, thread)

    assert [d.workspace_id for d in rows(world, Draft)] == [acme.id]
    assert due(world) == {(bare.id, "lead-1")}
    # Said once, not at every pass.
    [said] = [r.getMessage() for r in caplog.records if r.name == "wingman_leads.core.worker"]
    assert said.startswith(f"workspace {bare.id}: its leads are skipped") and "missing" in said

    write_folder(world.root / "bare", "bare")
    reloaded = world.client.post("/api/knowledge/reload", headers=bare.key)
    assert reloaded.status_code == 200, reloaded.text
    run_pass(world, thread)
    assert [d.citations for d in rows(world, Draft, Draft.workspace_id == bare.id)] == [
        ["offering:bare1"]
    ]


def test_knowledge_slow_to_load_holds_up_nobody(world, two, monkeypatch):
    acme, bolt = two
    monkeypatch.setattr(holders_module, "SOON_WAIT_SECONDS", 0.05)
    let_go, holders = threading.Event(), deps(world).holders
    build = holders._build

    def slow(workspace_id, *args, **kwargs):
        if workspace_id == acme.id:
            assert let_go.wait(20)
        return build(workspace_id, *args, **kwargs)

    for space in two:
        write_in(world, space)
    holders.drop(acme.id)
    monkeypatch.setattr(holders, "_build", slow)
    try:
        run_pass(world)
        assert [d.workspace_id for d in rows(world, Draft)] == [bolt.id]
        with pytest.raises(KnowledgeNotReady):
            holders.soon(acme.id)
    finally:
        let_go.set()
    assert holders.get(acme.id)
    run_pass(world)
    assert {d.workspace_id for d in rows(world, Draft)} == {acme.id, bolt.id}


def test_suspended_after_the_pick_its_leads_are_not_drafted_or_sent(world, net, two):
    """Two threads: the pass is writing acme's first draft when the host suspends acme."""
    acme, bolt = two
    auto(world, *two)
    for lead in ("lead-1", "lead-2"):
        write_in(world, acme, lead)
    write_in(world, bolt)
    writing, go_on = threading.Event(), threading.Event()

    def during(cited):
        if cited == "acme1":
            writing.set()
            assert go_on.wait(20)

    world.echo.during = during
    passing = threading.Thread(target=run_pass, args=(world,))
    passing.start()
    try:
        assert writing.wait(20)
        assert admin(world, "post", "/acme/suspend").status_code == 200
    finally:
        go_on.set()
    passing.join(20)
    assert not passing.is_alive()

    # The second lead was picked, never claimed; the first one's draft went nowhere.
    assert sorted(world.echo.drafted) == ["acme1", "bolt1"]
    status = {d.workspace_id: d.status for d in rows(world, Draft)}
    assert status == {acme.id: "superseded", bolt.id: "auto_sent"}
    assert net.to("acme.example/send") == [] and len(net.to("bolt.example/send")) == 1
    assert due(world) == {(acme.id, "lead-1"), (acme.id, "lead-2")}
    assert run_pass(world) == []

    world.echo.during = lambda cited: None
    assert admin(world, "post", "/acme/resume").status_code == 200
    assert len(run_pass(world)) == 2
    assert len(net.to("acme.example/send")) == 2 and due(world) == set()


def test_many_due_leads_in_one_leave_room_for_the_others(world, two):
    acme, bolt = two
    for n in range(5):
        write_in(world, acme, f"lead-{n}")
    world.clock.at += timedelta(seconds=1)  # bolt's is the newest
    write_in(world, bolt)

    run_pass(world)

    # Turns of one lead each: bolt's only one didn't wait for acme's five.
    assert world.echo.drafted == ["acme1", "bolt1"] + ["acme1"] * 4


def test_a_long_pass_ends_after_each_had_a_lead_and_the_next_takes_the_rest(
    world, two, monkeypatch
):
    acme, bolt = two
    monkeypatch.setattr(worker, "PASS_SECONDS", 0)
    for n in range(3):
        write_in(world, acme, f"lead-{n}")
    write_in(world, bolt)

    run_pass(world)
    assert world.echo.drafted == ["acme1", "bolt1"]
    run_pass(world)
    run_pass(world)
    assert world.echo.drafted == ["acme1", "bolt1", "acme1", "acme1"] and due(world) == set()

    # Alone, a workspace has nobody to make way for.
    for space in two:
        assert admin(world, "post", f"/{space.slug}/suspend").status_code == 200
    for n in range(3):
        world.inbound(lead=f"lead-{n}")
    assert len(run_pass(world)) == 3


def test_automatic_templates_are_sent_for_each_and_not_once_suspended(world, net, two, monkeypatch):
    acme, bolt = two
    stage = next(
        s
        for s in deps(world).holders.get(acme.id).current.path.stages
        if s.template == "event_welcome"
    )
    with sessionmaker(world.engine)() as session:
        for space in two:
            session.add(StageSetting(workspace_id=space.id, stage_id=stage.id, mode="auto"))
        session.commit()
    for space in two:
        deliver(world, space.hook, delivery(space.number), space.app_secret)
    # Suspended when its leads have moved and its templates are about to go.
    advance = worker._advance_stages

    def then_suspend(session, now, k, workspace_id):
        advance(session, now, k, workspace_id)
        if workspace_id == acme.id:
            assert admin(world, "post", "/acme/suspend").status_code == 200

    monkeypatch.setattr(worker, "_advance_stages", then_suspend)

    run_pass(world)

    sends = {s.workspace_id: s.status for s in rows(world, TemplateSend)}
    assert sends[bolt.id] == "auto_sent" and sends[acme.id] == "pending"
    [request] = net.to("/messages")
    assert f"/{bolt.number}/messages" in str(request.url)


def test_each_is_drafted_for_with_its_own_model(world, two):
    acme, bolt = two
    d = deps(world)
    assert d.drafter_for(acme.id) is world.echo  # no Claude client: nothing else to use
    d.claude = StubClient()
    changed = admin(
        world,
        "put",
        "/acme/settings",
        json={"settings": {"wingman_model": "claude-opus-5-5", "wingman_effort": "low"}},
    )
    assert changed.status_code == 200, changed.text

    acmes, bolts = d.drafter_for(acme.id), d.drafter_for(bolt.id)

    assert isinstance(acmes, ClaudeDrafter) and isinstance(bolts, ClaudeDrafter)
    chosen = acmes._choose()
    assert (chosen.model, chosen.effort) == ("claude-opus-5-5", "low")
    assert bolts._choose().model != "claude-opus-5-5"
    assert d.drafter_for(1) is world.echo


# ---------------------------------------------------------------- events


def test_a_suspended_workspaces_events_wait_until_it_is_resumed(world, net, two):
    acme, bolt = two
    for space in two:
        write_in(world, space)
    assert admin(world, "post", "/acme/suspend").status_code == 200

    with world.factory() as session:
        assert set(waiting_workspaces(session, world.clock())) == {bolt.id}
    one = sender(world, net)
    assert one.deliver_due(world.factory, now=world.clock(), workspace_id=acme.id) == 0
    assert types_to(net, "acme") == []
    waiting = rows(world, Event, Event.workspace_id == acme.id)
    assert {(e.status, e.attempts) for e in waiting} == {("pending", 0)}

    assert admin(world, "post", "/acme/resume").status_code == 200
    one.deliver_due(world.factory, now=world.clock(), workspace_id=acme.id)
    assert types_to(net, "acme")[:2] == ["lead.created", "message.received"]


def test_suspended_while_its_events_go_out_the_rest_wait(world, net, two):
    acme, _ = two
    write_in(world, acme)

    def suspend(request):
        assert admin(world, "post", "/acme/suspend").status_code == 200
        return httpx.Response(200)

    net.does["acme.example"] = suspend
    sender(world, net).deliver_due(world.factory, now=world.clock(), workspace_id=acme.id)

    assert types_to(net, "acme") == ["lead.created"]


# ---------------------------------------------------------------- refresh and sync


def test_each_active_workspace_gets_a_thread_and_a_slow_one_is_left_alone(world, two):
    acme, bolt = two
    let_go, ran = threading.Event(), []

    def job(workspace_id):
        ran.append(workspace_id)
        if workspace_id == acme.id:
            assert let_go.wait(20)
        raise RuntimeError("does not end the thread")

    thread = EachWorkspace("test-each", 0.01, deps(world).others, job)
    thread.start()
    try:
        assert wait_until(lambda: ran.count(bolt.id) >= 3)
        assert ran.count(acme.id) == 1 and 1 not in ran
        assert admin(world, "post", "/bolt/suspend").status_code == 200
        let_go.set()
        assert wait_until(lambda: ran.count(acme.id) >= 2)
        # A pass that listed bolt before may still be starting it: then no more.
        seen = ran.count(bolt.id)
        now = ran.count(acme.id)
        assert wait_until(lambda: ran.count(acme.id) >= now + 5)
        assert ran.count(bolt.id) <= seen + 1
    finally:
        let_go.set()
        thread.stop()
    assert not thread.is_alive()


# ---------------------------------------------------------------- the setup agent


class Blocking(StubClient):
    """Claude, answering the first call only when let go."""

    def __init__(self, *replies):
        super().__init__(*replies)
        self.asked, self.let_go = threading.Event(), threading.Event()

    def _create(self, **kwargs):
        first = not self.calls
        reply = super()._create(**kwargs)
        if first:
            self.asked.set()
            assert self.let_go.wait(20)
        return reply


def test_a_setup_run_in_one_blocks_only_its_own_workspaces(world, two):
    acme, bolt = two
    answers = [response(tool_use("record_proposal", PROPOSAL, f"t{n}")) for n in range(8)]
    claude = deps(world).claude = Blocking(*answers)
    runners = world.client.app.state.setup_runners

    def start(space):
        return world.client.post("/api/setup/runs", headers=space.key)

    def get(space, run):
        return world.client.get(f"/api/setup/runs/{run['id']}", headers=space.key)

    first = start(acme)
    try:
        assert first.status_code == 202, first.text
        assert claude.asked.wait(20)
        again, other = start(acme), start(bolt)
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "already_running"
        assert other.status_code == 202, other.text
        runners.of(bolt.id).join(timeout=20)
        done = get(bolt, other.json()).json()
        assert done["state"] == "done", done
        assert get(acme, first.json()).json()["state"] == "running"
    finally:
        claude.let_go.set()
        runners.of(acme.id).join(timeout=20)

    assert get(acme, first.json()).json()["state"] == "done"
    # Another's run is nobody's.
    assert get(acme, other.json()).status_code == 404
    proposals = rows(world, SetupProposal)
    assert [p.workspace_id for p in proposals] == [bolt.id, acme.id]
    assert {c.workspace_id for c in rows(world, ClaudeCall)} == {acme.id, bolt.id}
    ready = rows(world, Event, Event.type == "setup.proposal_ready")
    assert [e.workspace_id for e in ready] == [bolt.id, acme.id]
    mine = f"/api/setup/proposals/{proposals[0].id}"
    assert world.client.get(mine, headers=acme.key).status_code == 404
    # Its own newest, though acme's is newer.
    assert world.client.get(mine, headers=bolt.key).json()["latest"] is True


# ---------------------------------------------------------------- live updates


def test_a_change_in_one_workspace_moves_only_its_own_cursor(world, two):
    acme, bolt = two

    def cursors():
        with world.factory() as session:
            return {id: live.cursor(session, id) for id in (1, acme.id, bolt.id)}

    before = cursors()
    assert len(set(before.values())) == 3

    lead_id = write_in(world, acme)

    after = cursors()
    assert after[acme.id] != before[acme.id]
    assert (after[1], after[bolt.id]) == (before[1], before[bolt.id])
    assert live.Cursor.decode(after[acme.id].encode()) == after[acme.id]
    with world.factory() as session:
        assert live.messages_after(session, lead_id, 0) == []
        [message] = live.messages_after(session, lead_id, 0, acme.id)
        live.mark_seen(session, lead_id)
        assert session.scalars(select(Lead)).one().owner_seen_up_to_message_id is None
        live.mark_seen(session, lead_id, acme.id)
        session.commit()
        assert message.id == session.scalars(select(Message.id)).one()
    assert cursors()[bolt.id] == before[bolt.id]
