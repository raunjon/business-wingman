"""Claude spend per API key (BW-85): every Claude call priced and recorded against the key that
caused it, or against Wingman itself, and summed on the usage view."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from world import START, World, result

from wingman_leads.assistant.prompt import PROMPT_VERSION
from wingman_leads.assistant.schema import DraftOutcome
from wingman_leads.core import api_keys, opening, spend
from wingman_leads.core.opening import ClaudeOpener, Written
from wingman_leads.db.models import ClaudeCall, Draft, Message
from wingman_leads.setup_agent import draft_store
from wingman_leads.setup_agent.agent import SetupRun
from wingman_leads.setup_agent.drafter import DraftRun
from wingman_leads.setup_agent.store import save_run

HAIKU = "claude-haiku-5-5"
# 1000 in at $0.10/M and 200 out at $0.50/M.
HAIKU_COST = (1000 * 0.10 + 200 * 0.50) / 1_000_000


def outcome(model: str = HAIKU, **overrides) -> DraftOutcome:
    fields = dict(
        result=result(),
        error=None,
        model=model,
        prompt_version=PROMPT_VERSION,
        input_tokens=1000,
        output_tokens=200,
    )
    fields.update(overrides)
    return DraftOutcome(**fields)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, whatsapp=True)
    w.login()
    yield w
    w.engine.dispose()


def make_key(world: World, name: str) -> tuple[int, str]:
    with world.factory() as session:
        key, secret = api_keys.create(session, name, world.clock())
        return key.id, secret


def spent(world: World) -> list[ClaudeCall]:
    with world.factory() as session:
        return list(session.scalars(select(ClaudeCall).order_by(ClaudeCall.id)))


def pass_in(world: World, secret: str, n: int = 1, lead: str = "919812345678"):
    response = world.client.post(
        "/api/messages/inbound",
        json={
            "external_lead_id": lead,
            "external_message_id": f"wamid.{lead}-{n}",
            "kind": "text",
            "body": "How much is the Saturday mixer?",
        },
        headers={"Authorization": f"Bearer {secret}"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def receive(world: World, channel: str, lead: str = "lead-1") -> int:
    with world.factory() as session:
        r = world.core.receive_inbound(
            session,
            channel=channel,
            external_lead_id=lead,
            external_message_id=f"{channel}-{lead}-1",
            kind="text",
            body="How much is the Saturday mixer?",
            received_at=world.clock(),
            display_name="Asha",
        )
        session.commit()
        return r.lead_id


# ---------------------------------------------------------------- prices


def test_list_price():
    assert spend.list_price(HAIKU, 1000, 200) == pytest.approx(HAIKU_COST)
    # Cache reads cost 0.1x input, writes 1.25x.
    assert spend.list_price(HAIKU, 0, 0, 1_000_000, 1_000_000) == pytest.approx(0.01 + 0.125)
    assert spend.list_price("fake", 1000, 200) is None


# ---------------------------------------------------------------- drafts


def test_a_relay_drafts_cost_lands_on_the_key_that_passed_in_the_message(world):
    operator_id, operator = make_key(world, "ThirtyPlus operator")
    _, other = make_key(world, "other")
    pass_in(world, operator)
    pass_in(world, other, lead="919800000000")

    [first, second] = world.draft(outcome(), outcome(input_tokens=500))

    with world.factory() as session:
        stored = {
            m.external_id: m.api_key_id
            for m in session.scalars(select(Message).where(Message.direction == "in"))
        }
    assert stored["wamid.919812345678-1"] == operator_id
    draft = world.draft_row(first)
    assert draft.cost_usd == pytest.approx(HAIKU_COST)
    calls = {c.ref_id: c for c in spent(world)}
    assert calls[first].api_key_id == operator_id
    assert (calls[first].kind, calls[first].model) == ("draft", HAIKU)
    assert (calls[first].input_tokens, calls[first].output_tokens) == (1000, 200)
    assert calls[first].cost_usd == pytest.approx(HAIKU_COST)
    assert calls[first].day == world.clock().date()
    assert calls[second].api_key_id != operator_id


def test_a_draft_answering_a_burst_counts_against_the_key_of_the_newest_message(world):
    _, first = make_key(world, "first")
    second_id, second = make_key(world, "second")
    pass_in(world, first, n=1)
    pass_in(world, second, n=2)

    [draft_id] = world.draft(outcome())

    [call] = spent(world)
    assert (call.ref_id, call.api_key_id) == (draft_id, second_id)


@pytest.mark.parametrize("channel", ["whatsapp_cloud", "simulator"])
def test_cloud_api_and_simulator_drafts_are_wingmans_own_spend(world, channel):
    receive(world, channel)

    [draft_id] = world.draft(outcome())

    [call] = spent(world)
    assert (call.ref_id, call.api_key_id, call.kind) == (draft_id, None, "draft")


def test_a_draft_that_used_no_tokens_records_no_spend(world):
    receive(world, "simulator")

    [draft_id] = world.draft(result())  # the fake drafter: no Claude call

    assert spent(world) == []
    assert world.draft_row(draft_id).cost_usd is None


def test_a_draft_on_an_unlisted_model_is_recorded_without_a_cost(world):
    receive(world, "simulator")

    [draft_id] = world.draft(outcome(model="claude-mystery-1"))

    [call] = spent(world)
    assert call.cost_usd is None and call.input_tokens == 1000
    assert world.draft_row(draft_id).cost_usd is None


def test_a_superseded_draft_still_records_its_spend(world):
    receive(world, "simulator")
    world.clock.at += timedelta(seconds=30)

    def draft_while_the_lead_writes(*args, **kwargs):
        with world.factory() as session:
            world.core.receive_inbound(
                session,
                channel="simulator",
                external_lead_id="lead-1",
                external_message_id="simulator-lead-1-2",
                kind="text",
                body="Also, is there parking?",
                received_at=world.clock(),
                display_name="Asha",
            )
            session.commit()
        return outcome()

    world.drafter.draft = draft_while_the_lead_writes
    world.worker_pass()

    with world.factory() as session:
        draft = session.scalars(select(Draft)).one()
    assert draft.status == "superseded"
    assert [c.ref_id for c in spent(world)] == [draft.id]


# ---------------------------------------------------------------- opening lines


def written(line: str | None = "Hi Asha!") -> Written:
    return Written(line, HAIKU, input_tokens=1000, output_tokens=200)


def test_an_opening_line_asked_for_through_the_api_lands_on_the_calling_key(world):
    key_id, secret = make_key(world, "operator")
    lead_id = pass_in(world, secret)["lead_id"]
    writer = SimpleNamespace(write=lambda *args: written())

    with world.factory() as session:
        line = opening.suggest(
            session, lead_id, "Asha", None, world.holder.current, writer, world.clock(), key_id
        )
        session.commit()

    assert line.line == "Hi Asha!"
    [call] = spent(world)
    assert (call.kind, call.ref_id, call.api_key_id) == ("opening", lead_id, key_id)
    assert call.cost_usd == pytest.approx(HAIKU_COST)


def test_an_opening_line_from_the_dashboard_is_wingmans_own_spend(world):
    lead_id = receive(world, "whatsapp_cloud")
    world.client.app.state.deps.opener.write = lambda *args: written()

    response = world.client.post(f"/leads/{lead_id}/brief/opening")

    assert response.status_code == 303
    [call] = spent(world)
    assert (call.kind, call.api_key_id) == ("opening", None)


def test_an_opening_line_that_failed_still_records_what_it_used(world):
    lead_id = receive(world, "simulator")
    world.client.app.state.deps.opener.write = lambda *args: written(None)

    world.client.post(f"/leads/{lead_id}/brief/opening")

    [call] = spent(world)
    assert call.kind == "opening"


def test_claude_opener_reports_the_answering_model_and_its_tokens(world):
    usage = SimpleNamespace(
        input_tokens=1000,
        output_tokens=200,
        cache_read_input_tokens=50,
        cache_creation_input_tokens=0,
    )
    response = SimpleNamespace(
        model="claude-sonnet-5-5",
        usage=usage,
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text='"Hi Asha!"')],
    )
    client = SimpleNamespace(
        beta=SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: response))
    )
    from wingman_leads.assistant.models import DraftingChoice

    opener = ClaudeOpener(client, lambda: DraftingChoice(HAIKU, "low"))
    got = opener.write(world.holder.current, "Asha", None, [])

    assert got.line == "Hi Asha!"
    assert (got.model, got.input_tokens, got.output_tokens, got.cache_read_tokens) == (
        "claude-sonnet-5-5",
        1000,
        200,
        50,
    )


# ---------------------------------------------------------------- setup and template drafts


def setup_run(**overrides) -> SetupRun:
    fields = dict(model=HAIKU, effort="low", input_tokens=1000, output_tokens=200)
    fields.update(overrides)
    return SetupRun(**fields)


def test_a_setup_run_asked_for_through_the_api_lands_on_the_calling_key(world):
    key_id, _ = make_key(world, "operator")

    with world.factory() as session:
        row = save_run(session, setup_run(), now=world.clock(), api_key_id=key_id)

    [call] = spent(world)
    assert (call.kind, call.ref_id, call.api_key_id) == ("setup", row.id, key_id)
    assert call.cost_usd == pytest.approx(row.cost_usd)


def test_a_setup_run_from_the_page_or_cli_is_wingmans_own_spend(world):
    with world.factory() as session:
        save_run(session, setup_run(), now=world.clock())

    [call] = spent(world)
    assert call.api_key_id is None


def test_template_drafts_record_each_drafting_call_against_its_key(world):
    key_id, _ = make_key(world, "operator")
    run = DraftRun(purpose="confirmation", model=HAIKU, effort="low", input_tokens=1000)

    with world.factory() as session:
        row = draft_store.start(session, run, world.clock(), api_key_id=key_id)
        again = DraftRun(purpose="confirmation", model=HAIKU, effort="low", output_tokens=200)
        draft_store.regenerated(session, row, again, "shorter", world.clock())

    calls = spent(world)
    assert [(c.kind, c.ref_id, c.api_key_id) for c in calls] == [
        ("template_draft", row.id, key_id),
        ("template_draft", row.id, None),
    ]


# ---------------------------------------------------------------- the usage view


def test_per_day_totals_match_the_records(world):
    key_id, secret = make_key(world, "operator")
    pass_in(world, secret)
    world.draft(outcome())
    receive(world, "simulator", lead="lead-9")
    world.draft(outcome(input_tokens=3000))
    world.clock.at = START + timedelta(days=1)
    pass_in(world, secret, n=2, lead="919811111111")
    world.draft(outcome(output_tokens=1000))

    body = world.client.get(
        "/api/usage?from=2026-12-16&to=2026-12-17", headers={"Authorization": f"Bearer {secret}"}
    ).json()

    calls = spent(world)
    for row in body["usage"]:
        mine = [
            c
            for c in calls
            if c.day.isoformat() == row["date"] and c.api_key_id == row["key"]["id"]
        ]
        assert row["claude_calls"] == len(mine)
        assert row["cost_usd"] == pytest.approx(sum(c.cost_usd for c in mine))
        assert row["input_tokens"] == sum(c.input_tokens for c in mine)
        assert row["output_tokens"] == sum(c.output_tokens for c in mine)
    keys = {(r["date"], r["key"]["id"], r["key"]["name"]) for r in body["usage"]}
    assert ("2026-12-16", None, "Wingman itself") in keys
    assert ("2026-12-17", key_id, "operator") in keys
    assert body["claude_calls"] == len(calls) == 3
    assert body["cost_usd"] == pytest.approx(sum(c.cost_usd for c in calls))


def test_usage_for_one_key_leaves_out_wingmans_own_spend(world):
    key_id, secret = make_key(world, "operator")
    pass_in(world, secret)
    receive(world, "simulator", lead="lead-9")
    world.draft(outcome(), outcome())

    body = world.client.get(
        f"/api/usage?key={key_id}", headers={"Authorization": f"Bearer {secret}"}
    ).json()

    assert {r["key"]["id"] for r in body["usage"]} == {key_id}
    assert body["claude_calls"] == 1


def test_unpriced_calls_are_counted_apart(world):
    receive(world, "simulator")
    world.draft(outcome(model="claude-mystery-1"))
    _, secret = make_key(world, "reader")

    body = world.client.get("/api/usage", headers={"Authorization": f"Bearer {secret}"}).json()

    [row] = [r for r in body["usage"] if r["key"]["id"] is None]
    assert (row["claude_calls"], row["unpriced_claude_calls"], row["cost_usd"]) == (1, 1, 0)


def test_the_settings_page_shows_spend_per_key_per_day(world):
    _, secret = make_key(world, "ThirtyPlus operator")
    pass_in(world, secret)
    world.draft(outcome())
    receive(world, "whatsapp_cloud", lead="lead-9")
    world.draft(outcome())

    page = world.client.get("/settings").text
    table = page[page.index('id="api-usage"') :]

    assert "Wingman itself" in table
    assert "ThirtyPlus operator" in table
    assert f"${HAIKU_COST:.4f}" in table
    assert "1000 / 200" in table


# ---------------------------------------------------------------- review fixes


def test_a_regeneration_overtaken_by_another_change_still_records_its_spend(world):
    run = DraftRun(purpose="confirmation", model=HAIKU, effort="low", input_tokens=1000)
    with world.factory() as session:
        row = draft_store.start(session, run, world.clock())
        seen = row.revision
        # Someone edits the draft while the regeneration calls Claude.
        row.revision += 1
        session.commit()
        again = DraftRun(purpose="confirmation", model=HAIKU, effort="low", output_tokens=200)
        with pytest.raises(draft_store.Stale):
            draft_store.regenerated(session, row, again, "shorter", world.clock(), seen)

    assert [(c.kind, c.ref_id, c.output_tokens) for c in spent(world)] == [
        ("template_draft", row.id, 0),
        ("template_draft", row.id, 200),
    ]


def usage_of(model: str, read: int, written: int) -> dict:
    return {
        "model": model,
        "input_tokens": read,
        "output_tokens": written,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }


def test_each_response_of_a_setup_run_is_one_call(world):
    key_id, _ = make_key(world, "operator")
    run = setup_run(
        input_tokens=3000,
        output_tokens=300,
        calls=[usage_of(HAIKU, 1000, 100), usage_of(HAIKU, 2000, 200)],
    )

    with world.factory() as session:
        row = save_run(session, run, now=world.clock(), api_key_id=key_id)

    calls = spent(world)
    assert [(c.ref_id, c.api_key_id, c.input_tokens) for c in calls] == [
        (row.id, key_id, 1000),
        (row.id, key_id, 2000),
    ]
    assert sum(c.cost_usd for c in calls) == pytest.approx(row.cost_usd)


def test_each_drafting_attempt_is_one_call_on_the_model_that_answered(world):
    receive(world, "simulator")
    retried = outcome(
        input_tokens=1500,
        output_tokens=300,
        calls=[usage_of("claude-sonnet-5-5", 500, 100), usage_of(HAIKU, 1000, 200)],
    )

    [draft_id] = world.draft(retried)

    calls = spent(world)
    assert [(c.ref_id, c.model, c.input_tokens) for c in calls] == [
        (draft_id, "claude-sonnet-5-5", 500),
        (draft_id, HAIKU, 1000),
    ]
    # The draft's cost is the sum of its attempts, each at its own model's price.
    assert world.draft_row(draft_id).cost_usd == pytest.approx(sum(c.cost_usd for c in calls))
    _, secret = make_key(world, "reader")
    body = world.client.get("/api/usage", headers={"Authorization": f"Bearer {secret}"}).json()
    assert body["claude_calls"] == 2


def test_the_drafters_and_the_setup_agents_usage_is_kept_per_response():
    from wingman_leads.assistant.drafter import _add_usage as add_draft_usage
    from wingman_leads.setup_agent.agent import _add_usage as add_run_usage

    def answer(model, read, written):
        usage = SimpleNamespace(
            input_tokens=read,
            output_tokens=written,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=0,
        )
        return SimpleNamespace(model=model, usage=usage)

    draft = DraftOutcome(result=None, error=None, model=HAIKU, prompt_version=PROMPT_VERSION)
    run = setup_run(input_tokens=0, output_tokens=0)
    for target, add in ((draft, add_draft_usage), (run, add_run_usage)):
        add(target, answer(HAIKU, 10, 1))
        add(target, answer(None, 20, 2))
        assert target.calls == [usage_of(HAIKU, 10, 1), usage_of(HAIKU, 20, 2)]
        assert (target.input_tokens, target.output_tokens) == (30, 3)


def test_a_draft_with_an_attempt_on_an_unlisted_model_has_no_cost(world):
    receive(world, "simulator")
    retried = outcome(calls=[usage_of("claude-mystery-1", 500, 100), usage_of(HAIKU, 500, 100)])

    [draft_id] = world.draft(retried)

    assert world.draft_row(draft_id).cost_usd is None
