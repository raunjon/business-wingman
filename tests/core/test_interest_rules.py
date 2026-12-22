"""Interest rules (BW-76): fixed rules turn a lead's current signals into warm, cool or cold."""

from datetime import UTC, datetime, timedelta

import pytest

from wingman_leads.core.interest import evaluate
from wingman_leads.db.models import LeadSignal
from wingman_leads.knowledge.models import BUILTIN_RULES, InterestRules

NOW = datetime(2026, 12, 22, 10, tzinfo=UTC)
TODAY = NOW - timedelta(hours=1)


def current(**strengths: str) -> dict[str, LeadSignal]:
    return {t: LeadSignal(type=t, strength=s) for t, s in strengths.items()}


def rules(*items: dict, otherwise=("cool", "Nothing yet")) -> InterestRules:
    return InterestRules.model_validate(
        {"rules": list(items), "otherwise": {"level": otherwise[0], "reason": otherwise[1]}}
    )


def test_asking_how_to_pay_is_warm():
    assert evaluate(BUILTIN_RULES, current(ready_to_book="clear"), TODAY, NOW) == (
        "warm",
        ["Asked how to pay or to book"],
    )


def test_every_matching_rule_of_the_deciding_level_gives_its_reason():
    level, reasons = evaluate(
        BUILTIN_RULES, current(ready_to_book="clear", wants_a_call="weak"), TODAY, NOW
    )

    assert level == "warm"
    assert reasons == ["Asked how to pay or to book", "Asked for a call"]


def test_no_signals_falls_to_otherwise():
    assert evaluate(BUILTIN_RULES, {}, TODAY, NOW) == (
        "cool",
        ["Nothing yet shows strong interest either way"],
    )


def test_the_first_matching_rule_decides():
    quiet = NOW - timedelta(days=15)

    assert evaluate(BUILTIN_RULES, current(ready_to_book="clear"), quiet, NOW) == (
        "cold",
        ["Hasn't written in two weeks"],
    )


def test_strength_clear_ignores_a_hint():
    hinted = evaluate(BUILTIN_RULES, current(interested="weak"), TODAY, NOW)
    said = evaluate(BUILTIN_RULES, current(interested="clear"), TODAY, NOW)

    assert hinted[0] == "cool"
    assert said == ("warm", ["Clearly interested and wrote this week"])


def test_wrote_within_days():
    last_week = NOW - timedelta(days=8)

    assert evaluate(BUILTIN_RULES, current(interested="clear"), last_week, NOW)[0] == "cool"


@pytest.mark.parametrize(
    ("when", "signals", "matches"),
    [
        ({"all_signals": ["interested", "asked_price"]}, {"interested": "clear"}, False),
        (
            {"all_signals": ["interested", "asked_price"]},
            {"interested": "clear", "asked_price": "weak"},
            True,
        ),
        ({"signals": ["interested"], "without": ["objection"]}, {"interested": "clear"}, True),
        (
            {"signals": ["interested"], "without": ["objection"]},
            {"interested": "clear", "objection": "weak"},
            False,
        ),
        ({"quiet_for_days": 3}, {}, False),
    ],
)
def test_conditions(when, signals, matches):
    one = rules({"level": "warm", "reason": "Matched", "when": when})

    level, _ = evaluate(one, current(**signals), TODAY, NOW)

    assert (level == "warm") is matches


def test_the_version_follows_the_rules_not_their_layout():
    a = rules({"level": "warm", "reason": "Ready", "when": {"signals": ["ready_to_book"]}})
    same = InterestRules.model_validate(a.model_dump())
    other = rules({"level": "warm", "reason": "Ready!", "when": {"signals": ["ready_to_book"]}})

    assert a.version == same.version
    assert a.version != other.version


def test_the_sweep_skips_leads_another_pass_holds():
    from sqlalchemy.dialects import postgresql

    from wingman_leads.core.interest import sweep_query

    sql = str(sweep_query(BUILTIN_RULES, NOW).compile(dialect=postgresql.dialect()))

    assert sql.endswith("FOR UPDATE SKIP LOCKED")
