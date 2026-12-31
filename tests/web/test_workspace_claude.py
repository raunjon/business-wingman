"""Claude per workspace (BW-125): whose key each call uses and who paid for it, the monthly cap on
the host's key, and an own key Anthropic refuses. Two workspaces, acme and bolt, made over the
admin API; Claude is stubbed per key, so a test sees which key was called."""

import base64
import json
import logging
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from cryptography.fernet import Fernet
from setup_world import PROPOSAL, response, tool_use
from sqlalchemy import text
from test_workspace_background import run_pass
from test_workspace_channels import ADMIN_KEY, HOST_TOPIC, Net, admin, deps, make, rows, write_in
from test_workspace_knowledge import write_folder
from world import EVENTCO, World, result

from wingman_leads.assistant.claude import BUDGET_REASON, BudgetReached
from wingman_leads.core import live
from wingman_leads.core.claude_accounts import month_of, next_month
from wingman_leads.core.settings_changes import Who
from wingman_leads.db.models import (
    ClaudeAccount,
    ClaudeCall,
    Draft,
    Event,
    SetupProposal,
    Workspace,
)
from wingman_leads.web import app as app_module

HOST, ACME_KEY, NEW_KEY = "sk-ant-host-0001", "sk-ant-acme-0002", "sk-ant-acme-0003"
TITLE = "Wingman: Claude"
# A draft's tokens: at the default model's list price, $0.10 each.
TOKENS = 1_000_000
EACH = 0.1


class Claude:
    """`anthropic.Anthropic` on one key: answers whatever it is asked, and counts the asking."""

    def __init__(self, key: str):
        self.key = key
        self.calls = 0
        self.refuses = False
        # Called while an answer is being written.
        self.during = lambda: None
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.calls += 1
        self.during()
        if self.refuses:
            url = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.AuthenticationError(
                f"invalid x-api-key: {self.key}", response=httpx.Response(401, request=url), body={}
            )
        if "tools" in request:
            return response(tool_use("record_proposal", PROPOSAL, f"t{self.calls}"))
        answer = response(
            SimpleNamespace(type="text", text=result(citations=[]).model_dump_json()),
            stop_reason="end_turn",
        )
        answer.usage.input_tokens, answer.usage.output_tokens = TOKENS, 0
        return answer


class Claudes(dict):
    """One client per key, as the app makes them."""

    def __missing__(self, key: str) -> Claude:
        self[key] = Claude(key)
        return self[key]

    def make(self, key):
        return self[key.get_secret_value()]

    def called(self) -> dict[str, int]:
        return {key: claude.calls for key, claude in self.items() if claude.calls}


@pytest.fixture
def net(monkeypatch) -> Net:
    net = Net()
    monkeypatch.setattr(app_module, "httpx", SimpleNamespace(Client=net.client))
    return net


@pytest.fixture
def claudes(monkeypatch) -> Claudes:
    claudes = Claudes()
    monkeypatch.setattr(app_module, "make_claude", claudes.make)
    return claudes


@pytest.fixture
def world(tmp_path, net, claudes):
    w = World(
        tmp_path,
        events=True,
        settings={
            "anthropic_api_key": HOST,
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
    for slug in ("acme", "bolt"):
        write_folder(tmp_path / "workspaces" / slug, slug)
    w.client.base_url = "https://testserver"  # the login cookie is for https only
    # As `build_deps` wires them.
    d = deps(w)
    d.host_claude = claudes[HOST]
    app_module._use_claude(d)
    app_module._follow_settings(d)
    yield w
    d.holders.stop()
    w.engine.dispose()


def put(world, slug, **settings):
    changed = admin(world, "put", f"/{slug}/settings", json=dict(settings=settings))
    assert changed.status_code == 200, changed.text


def draft(world, space, lead: str) -> Draft:
    """One lead writes, and the worker's next pass drafts for them."""
    write_in(world, space, lead)
    run_pass(world)
    return rows(world, Draft, Draft.workspace_id == space.id)[-1]


def alerts(net) -> list[str]:
    """The alerts about Claude accounts, not those about a draft that waits."""
    return [r.content.decode() for r in net.to("ntfy") if r.headers["Title"].endswith(TITLE)]


def reached(world) -> list[Event]:
    return rows(world, Event, Event.type == "workspace.budget_reached")


def paid(world) -> list[tuple[int, str]]:
    return [(c.workspace_id, c.paid_by) for c in rows(world, ClaudeCall)]


def get(world, space, path) -> dict:
    answer = world.client.get(f"/api{path}", headers=space.key)
    assert answer.status_code == 200, answer.text
    return answer.json()


def post(world, space, path, **body) -> httpx.Response:
    return world.client.post(f"/api{path}", headers=space.key, json=body)


def refused_for_budget(answer) -> bool:
    return answer.status_code == 409 and answer.json()["error"]["code"] == "budget_reached"


# ---------------------------------------------------------------- whose key


def test_an_own_key_is_used_and_recorded_and_without_one_the_hosts(world, claudes):
    acme, bolt = make(world, "acme", anthropic_api_key=ACME_KEY), make(world, "bolt")
    write_in(world, acme)
    write_in(world, bolt)
    world.inbound()

    run_pass(world)

    assert claudes.called() == {ACME_KEY: 1, HOST: 2}
    assert sorted(paid(world)) == [(1, "host"), (acme.id, "own"), (bolt.id, "host")]
    assert get(world, acme, "/settings")["claude"]["key"] == "own"
    assert get(world, bolt, "/settings")["claude"]["key"] == "host"


def test_setup_runs_and_opening_lines_use_the_workspaces_key(world, claudes):
    acme = make(world, "acme", anthropic_api_key=ACME_KEY)
    lead = write_in(world, acme)

    assert post(world, acme, "/setup/runs").status_code == 202
    world.client.app.state.setup_runners.of(acme.id).join(timeout=20)
    assert post(world, acme, f"/leads/{lead}/brief/opening").status_code == 200

    assert set(claudes.called()) == {ACME_KEY}
    calls = rows(world, ClaudeCall)
    assert {c.kind for c in calls} == {"setup", "opening"}
    assert {(c.workspace_id, c.paid_by) for c in calls} == {(acme.id, "own")}


def test_each_workspace_drafts_with_its_own_model_effort_and_drafter(world, claudes):
    acme = make(world, "acme", wingman_model="claude-sonnet-5-5", wingman_effort="low")
    bolt = make(world, "bolt", drafter="fake")
    d = deps(world)

    choice = d._choice(acme.id)()
    assert (choice.model, choice.effort) == ("claude-sonnet-5-5", "low")
    draft(world, bolt, "lead-1")

    assert claudes.called() == {} and d.claude_for(bolt.id) is None
    answer = post(world, bolt, "/setup/runs")
    assert (answer.status_code, answer.json()["error"]["code"]) == (409, "no_claude")


def test_a_key_set_or_cleared_applies_to_the_next_call(world, claudes):
    acme = make(world, "acme")
    draft(world, acme, "lead-1")
    put(world, "acme", anthropic_api_key=ACME_KEY)
    draft(world, acme, "lead-2")
    put(world, "acme", anthropic_api_key=NEW_KEY)
    draft(world, acme, "lead-3")
    put(world, "acme", anthropic_api_key=None)
    draft(world, acme, "lead-4")

    assert claudes.called() == {HOST: 2, ACME_KEY: 1, NEW_KEY: 1}
    assert [by for _, by in paid(world)] == ["host", "own", "own", "host"]


def test_a_key_set_while_claude_answers_doesnt_change_who_paid(world, claudes):
    acme = make(world, "acme")
    claudes[HOST].during = lambda: put(world, "acme", anthropic_api_key=ACME_KEY)

    draft(world, acme, "lead-1")

    assert paid(world) == [(acme.id, "host")]


def test_a_key_set_during_a_pass_is_used_for_its_next_lead(world, claudes):
    acme = make(world, "acme")
    for lead in ("lead-1", "lead-2"):
        write_in(world, acme, lead)
    claudes[HOST].during = lambda: put(world, "acme", anthropic_api_key=ACME_KEY)

    run_pass(world)

    assert claudes.called() == {HOST: 1, ACME_KEY: 1}


def test_a_key_stored_for_the_default_workspace_is_its_own_and_nobody_elses(world, claudes):
    bolt = make(world, "bolt")
    put(world, "default", anthropic_api_key=ACME_KEY)
    write_in(world, bolt)
    world.inbound()

    run_pass(world)

    assert claudes.called() == {ACME_KEY: 1, HOST: 1}
    assert sorted(paid(world)) == [(1, "own"), (bolt.id, "host")]


def test_the_default_workspace_with_no_key_stored_and_no_cap_is_as_before(world, claudes, net):
    world.inbound()
    run_pass(world)

    [made] = rows(world, Draft)
    assert made.reply and made.error is None
    assert claudes.called() == {HOST: 1} and paid(world) == [(1, "host")]
    assert reached(world) == [] and alerts(net) == []
    assert rows(world, ClaudeAccount) == []


# ---------------------------------------------------------------- spend


def test_spend_is_each_workspaces_own_and_the_host_sees_every_ones(world):
    acme = make(world, "acme")
    bolt = make(world, "bolt", host_key_monthly_cap_usd=5)
    draft(world, acme, "lead-1")
    put(world, "acme", anthropic_api_key=ACME_KEY)
    draft(world, acme, "lead-2")
    draft(world, acme, "lead-3")
    draft(world, bolt, "lead-1")

    def split(own, host):
        return {
            by: dict(claude_calls=n, cost_usd=pytest.approx(n * EACH), unpriced_claude_calls=0)
            for by, n in (("own", own), ("host", host))
        }

    for space, own, host in ((acme, 2, 1), (bolt, 0, 1)):
        usage = get(world, space, "/usage")
        assert usage["claude_calls"] == own + host
        assert usage["paid_by"] == split(own, host)
        assert sum(r["paid_by"]["own"]["claude_calls"] for r in usage["usage"]) == own

    headers = {"Authorization": f"Bearer {ADMIN_KEY}"}
    month = world.clock().strftime("%Y-%m")
    for query in ("", f"?month={month}"):
        answer = world.client.get(f"/api/admin/usage{query}", headers=headers).json()
        assert answer["month"] == month
        found = {w.pop("slug"): w for w in answer["workspaces"]}
        assert list(found) == ["default", "acme", "bolt"]
        assert {k: found["acme"][k] for k in ("own", "host")} == split(2, 1)
        assert {k: found["bolt"][k] for k in ("own", "host")} == split(0, 1)
        assert {k: found["default"][k] for k in ("own", "host")} == split(0, 0)
        assert (found["acme"]["monthly_cap_usd"], found["bolt"]["monthly_cap_usd"]) == (None, 5)
    before = world.client.get("/api/admin/usage?month=2025-01", headers=headers).json()
    assert {w["host"]["claude_calls"] for w in before["workspaces"]} == {0}


def test_the_admin_usage_is_the_hosts_only_and_checks_the_month(world):
    acme = make(world, "acme")
    assert world.client.get("/api/admin/usage", headers=acme.key).status_code == 401
    headers = {"Authorization": f"Bearer {ADMIN_KEY}"}
    for month in ("2026-13", "2026", "december"):
        answer = world.client.get(f"/api/admin/usage?month={month}", headers=headers)
        assert answer.status_code == 422


def test_months_begin_on_the_first_and_go_past_a_year():
    december = month_of(datetime(2026, 12, 31, 23, 59, tzinfo=UTC))
    assert (december.year, december.month, december.day) == (2026, 12, 1)
    assert next_month(december).isoformat() == "2027-01-01"
    assert next_month(next_month(december)).isoformat() == "2027-02-01"


# ---------------------------------------------------------------- the cap


def test_at_the_cap_drafts_go_to_a_person_until_next_month(world, claudes, net):
    acme = make(world, "acme", host_key_monthly_cap_usd=2 * EACH)
    bolt = make(world, "bolt")
    assert draft(world, acme, "lead-1").error is None
    assert draft(world, acme, "lead-2").error is None  # still under the cap when it was asked for
    assert reached(world) == [] and alerts(net) == []

    third, fourth = draft(world, acme, "lead-3"), draft(world, acme, "lead-4")

    for stopped in (third, fourth):
        assert stopped.needs_human and stopped.status == "pending"
        assert stopped.needs_human_reason == BUDGET_REASON == "Claude budget for this month reached"
        assert stopped.error == "budget_reached"
    assert claudes.called() == {HOST: 2} and len(paid(world)) == 2
    [event] = reached(world)
    month = world.clock().strftime("%Y-%m")
    assert (event.workspace_id, event.lead_id) == (acme.id, None)
    assert event.payload["data"] == dict(month=month, cap_usd=0.2, spent_usd=0.2)
    assert len(alerts(net)) == 1 and BUDGET_REASON in alerts(net)[0]
    shown = get(world, acme, "/settings")["claude"]
    assert shown["budget_reached"] and shown["monthly_cap_usd"] == shown["month_spend_usd"] == 0.2
    # Another workspace goes on.
    assert draft(world, bolt, "lead-1").error is None

    world.clock.at = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    assert draft(world, acme, "lead-5").error is None
    assert not get(world, acme, "/settings")["claude"]["budget_reached"]
    draft(world, acme, "lead-6")
    draft(world, acme, "lead-7")
    assert [e.payload["data"]["month"] for e in reached(world)] == [month, "2027-01"]
    assert len(alerts(net)) == 2


def test_at_the_cap_everything_asked_for_answers_409(world, claudes, net):
    acme = make(world, "acme", host_key_monthly_cap_usd=0)
    lead = write_in(world, acme)

    for answer in (
        post(world, acme, "/setup/runs"),
        post(world, acme, "/setup/template-drafts", purpose="thank_you"),
        post(world, acme, f"/leads/{lead}/brief/opening"),
    ):
        assert refused_for_budget(answer), answer.text
        assert BUDGET_REASON in answer.json()["error"]["message"]

    assert claudes.called() == {} and rows(world, SetupProposal) == []
    assert len(reached(world)) == len(alerts(net)) == 1


def test_the_dashboard_says_the_budget_is_reached(world, claudes):
    world.login()
    put(world, "default", host_key_monthly_cap_usd=0)
    lead = world.inbound()

    run = world.client.post("/setup/run")
    template = world.client.post("/setup/drafts", data={"purpose": "thank_you"})
    assert run.status_code == template.status_code == 409
    assert BUDGET_REASON in run.text
    assert world.client.post(f"/leads/{lead}/brief/opening").status_code < 500
    assert BUDGET_REASON in world.client.get("/settings").text
    assert claudes.called() == {}


def test_a_higher_cap_or_an_own_key_applies_to_the_next_call(world, claudes):
    acme = make(world, "acme", host_key_monthly_cap_usd=0)
    assert draft(world, acme, "lead-1").error == "budget_reached"
    put(world, "acme", host_key_monthly_cap_usd=EACH)
    assert draft(world, acme, "lead-2").error is None
    assert draft(world, acme, "lead-3").error == "budget_reached"
    put(world, "acme", anthropic_api_key=ACME_KEY)
    assert draft(world, acme, "lead-4").error is None
    assert claudes.called() == {HOST: 1, ACME_KEY: 1}
    assert len(reached(world)) == 1


def test_an_own_key_is_never_capped(world, claudes, net):
    acme = make(world, "acme", anthropic_api_key=ACME_KEY, host_key_monthly_cap_usd=0)

    for n in range(3):
        assert draft(world, acme, f"lead-{n}").error is None

    assert claudes.called() == {ACME_KEY: 3}
    assert reached(world) == [] and alerts(net) == []
    assert not get(world, acme, "/settings")["claude"]["budget_reached"]


def test_two_calls_that_reach_the_cap_at_once_tell_once(world, net):
    acme = make(world, "acme", host_key_monthly_cap_usd=0)
    client = deps(world).claude_for(acme.id)
    together = threading.Barrier(4)
    outcomes = []

    def check():
        together.wait()
        try:
            client.check()
        except Exception as error:
            outcomes.append(type(error))

    threads = [threading.Thread(target=check) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert outcomes == [BudgetReached] * 4
    assert len(reached(world)) == len(alerts(net)) == len(rows(world, ClaudeAccount)) == 1


def test_an_event_that_cant_be_written_leaves_no_mark(world, net, monkeypatch):
    """The mark and the event are one commit: a check that fails tells it all again."""
    acme = make(world, "acme", host_key_monthly_cap_usd=0)
    client = deps(world).claude_for(acme.id)

    def fails(*args, **kwargs):
        raise RuntimeError("no room")

    with monkeypatch.context() as patched:
        patched.setattr("wingman_leads.core.claude_accounts.emit_global", fails)
        with pytest.raises(RuntimeError):
            client.check()
    assert reached(world) == [] and alerts(net) == []

    with pytest.raises(BudgetReached):
        client.check()
    assert len(reached(world)) == len(alerts(net)) == 1


# ---------------------------------------------------------------- a refused key


def test_a_refused_own_key_sends_drafts_to_a_person_and_never_uses_the_hosts(world, claudes, net):
    acme = make(world, "acme", anthropic_api_key=ACME_KEY)
    claudes[ACME_KEY].refuses = True

    first, second = draft(world, acme, "lead-1"), draft(world, acme, "lead-2")

    for stopped in (first, second):
        assert stopped.needs_human and stopped.reply in (None, "")
        assert "AuthenticationError" in stopped.error
    assert set(claudes.called()) == {ACME_KEY} and paid(world) == []
    assert len(alerts(net)) == 1 and "refused" in alerts(net)[0]
    assert get(world, acme, "/settings")["claude"]["key_refused_at"] is not None

    # Another key is another matter.
    put(world, "acme", anthropic_api_key=NEW_KEY)
    assert get(world, acme, "/settings")["claude"]["key_refused_at"] is None
    assert draft(world, acme, "lead-3").error is None
    # And so is the first, once Anthropic takes it again.
    put(world, "acme", anthropic_api_key=ACME_KEY)
    assert get(world, acme, "/settings")["claude"]["key_refused_at"] is not None
    claudes[ACME_KEY].refuses = False
    assert draft(world, acme, "lead-4").error is None
    assert get(world, acme, "/settings")["claude"]["key_refused_at"] is None
    assert HOST not in claudes.called()


def test_a_refused_host_key_is_not_reported_as_a_workspaces(world, claudes, net):
    acme = make(world, "acme")
    claudes[HOST].refuses = True

    assert "AuthenticationError" in draft(world, acme, "lead-1").error

    assert alerts(net) == [] and rows(world, ClaudeAccount) == []


def test_a_key_replaced_while_it_was_being_refused_is_not_reported(world, claudes, net):
    acme = make(world, "acme", anthropic_api_key=ACME_KEY)
    claudes[ACME_KEY].refuses = True
    claudes[ACME_KEY].during = lambda: put(world, "acme", anthropic_api_key=NEW_KEY)

    draft(world, acme, "lead-1")

    assert alerts(net) == []
    assert get(world, acme, "/settings")["claude"]["key_refused_at"] is None


# ---------------------------------------------------------------- what is shown


def test_open_pages_are_redrawn_when_the_account_changes(world, claudes):
    acme = make(world, "acme", anthropic_api_key=ACME_KEY)

    def cursor(workspace_id):
        with world.factory() as session:
            return live.cursor(session, workspace_id).claude_account

    seen = [cursor(acme.id)]
    for refuses in (True, False):
        claudes[ACME_KEY].refuses = refuses
        draft(world, acme, f"lead-{refuses}")
        seen.append(cursor(acme.id))
    assert seen == sorted(set(seen)) and cursor(1) == 0


def test_no_key_is_in_logs_events_pages_answers_or_rows(world, claudes, net, caplog):
    caplog.set_level(logging.DEBUG)
    acme = make(world, "acme", anthropic_api_key=ACME_KEY)
    claudes[ACME_KEY].refuses = True
    draft(world, acme, "lead-1")
    claudes[ACME_KEY].refuses = False
    draft(world, acme, "lead-2")
    put(world, "default", anthropic_api_key=NEW_KEY, host_key_monthly_cap_usd=0)
    world.login()

    headers = {"Authorization": f"Bearer {ADMIN_KEY}"}
    seen = [caplog.text]
    seen += [r.content.decode() + str(r.headers) for r in net.requests]
    seen += [json.dumps(get(world, acme, p)) for p in ("/settings", "/settings/history", "/usage")]
    seen += [admin(world, "get", "/acme").text, admin(world, "get", "").text]
    seen += [world.client.get("/api/admin/usage", headers=headers).text]
    seen += [world.client.get(page).text for page in ("/settings", "/setup")]
    with world.engine.connect() as connection:
        for table in ("claude_accounts", "claude_calls", "events", "drafts", "settings_changes"):
            seen += [str(row) for row in connection.execute(text(f"SELECT * FROM {table}"))]
    assert "refused its own key" in caplog.text
    for key in (HOST, ACME_KEY, NEW_KEY):
        assert not any(key in part for part in seen)
    for client in (deps(world).claude, deps(world).claude_for(acme.id)):
        assert "sk-ant" not in repr(client) + repr(client._account)


def test_the_app_is_built_on_the_hosts_key_and_a_stored_one(tmp_path, claudes):
    """`build_deps`: `.env`'s key for everyone, and one stored for the default workspace its own."""
    settings = World(
        tmp_path,
        settings={
            "anthropic_api_key": HOST,
            "wingman_secrets_key": Fernet.generate_key().decode(),
            "knowledge_dir": EVENTCO,
            "database_url": f"sqlite:///{tmp_path / 'wingman.db'}",
        },
    )
    built = app_module.build_deps(deps(settings).settings)
    assert built.claude.inner is claudes[HOST] and built.claude.paid_by == "host"
    with built.session_factory() as session:
        built.workspace_settings.save(
            session, 1, {"anthropic_api_key": ACME_KEY}, who=Who("host"), now=settings.clock()
        )
    assert built.claude.inner is claudes[ACME_KEY] and built.claude.paid_by == "own"
    # Another start finds it stored, once `create_app` reads the database.
    again = app_module.build_deps(deps(settings).settings)
    again.workspace_settings.load(again.session_factory)
    assert again.claude.paid_by == "own" and again.claude_for(2).inner is claudes[HOST]
    for engine in (
        settings.engine,
        built.session_factory.kw["bind"],
        again.session_factory.kw["bind"],
    ):
        engine.dispose()


@pytest.mark.parametrize("stored", [{"anthropic_api_key": ACME_KEY}, {"drafter": "fake"}])
def test_a_start_that_doesnt_need_the_hosts_client_doesnt_make_it(tmp_path, claudes, stored):
    """The host has no working credentials: only a workspace that needs them finds out."""

    def make(key):
        if key is None:
            raise RuntimeError("no credentials")
        return claudes.make(key)

    w = World(
        tmp_path,
        settings={
            "wingman_secrets_key": Fernet.generate_key().decode(),
            "knowledge_dir": EVENTCO,
            "database_url": f"sqlite:///{tmp_path / 'wingman.db'}",
        },
    )
    with w.factory() as session:
        w.settings.save(session, 1, stored, who=Who("host"), now=w.clock())
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(app_module, "make_claude", make)
        # As `wingman serve` starts: with the stored settings already read.
        built = app_module.build_deps(deps(w).settings, workspace_settings=w.settings)
        if "drafter" in stored:
            assert built.claude is None and built.claude_for(1) is None
        else:
            assert built.claude.inner is claudes[ACME_KEY] and built.claude.paid_by == "own"
        with pytest.raises(RuntimeError):
            built.claude_for(2)
        # Nothing broken is kept: it works once the host's credentials do.
        patched.setattr(app_module, "make_claude", lambda key: claudes[HOST])
        assert built.claude_for(2).inner is claudes[HOST]
    built.session_factory.kw["bind"].dispose()
    w.engine.dispose()
