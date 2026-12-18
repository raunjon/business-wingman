from pathlib import Path

import pytest

from wingman_leads.assistant.schema import DraftResult
from wingman_leads.checks.run import PRICE_MISMATCH, UNKNOWN_PHONE, CheckFailure
from wingman_leads.core.routing import Route, decide
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Knowledge

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture(scope="module")
def k() -> Knowledge:
    return load_knowledge(EXAMPLES / "eventco")


def result(**overrides) -> DraftResult:
    fields = dict(
        categories=["price"],
        reply="Tickets are ₹1500.",
        citations=["offering:ev1"],
        confidence="high",
        needs_human=False,
        needs_human_reason="",
        language="en",
    )
    fields.update(overrides)
    return DraftResult(**fields)


AUTO = {"price": "auto", "logistics": "auto", "safety": "auto"}


def route(k, draft=None, failures=(), modes=AUTO, window_open=True) -> Route:
    return decide(
        result() if draft is None else draft,
        list(failures),
        modes,
        k,
        window_open=window_open,
    )


def test_auto_when_all_conditions_met(k):
    assert route(k) == Route(auto=True, reasons=[])


def test_auto_with_several_auto_categories(k):
    assert route(k, result(categories=["price", "logistics"])).auto


# One row per condition of the rule: what breaks it, and the reason the owner sees.
BLOCKED = [
    ("approval_mode", dict(modes={"price": "approval"}), "'price' is set to approval"),
    ("missing_mode", dict(modes={}), "'price' is set to approval"),
    (
        "one_category_not_auto",
        dict(draft=result(categories=["price", "logistics"]), modes={"price": "auto"}),
        "'logistics' is set to approval",
    ),
    ("sensitive", dict(draft=result(categories=["safety"])), "'safety' is sensitive"),
    (
        "unknown_category",
        dict(draft=result(categories=["other"])),
        "a category the business doesn't have",
    ),
    ("no_category", dict(draft=result(categories=[])), "no question category was recognised"),
    (
        "check_failure",
        dict(failures=[CheckFailure(PRICE_MISMATCH, "₹999 doesn't match ₹1500")]),
        "check failed: price_mismatch",
    ),
    (
        "needs_human",
        dict(draft=result(needs_human=True, needs_human_reason="Asked about a refund")),
        "the assistant asked for a person to answer",
    ),
    ("non_english", dict(draft=result(language="other")), "the lead didn't write in English"),
    ("window_closed", dict(window_open=False), "the 24-hour reply window is closed"),
]


@pytest.mark.parametrize(("case", "args", "reason"), BLOCKED, ids=[c for c, _, _ in BLOCKED])
def test_each_condition_blocks_auto(k, case, args, reason):
    decided = route(k, **args)

    assert decided.auto is False
    assert decided.reasons == [reason]


def test_blocked_when_result_none(k):
    decided = decide(None, [], AUTO, k, window_open=True)

    assert decided == Route(auto=False, reasons=["no draft was produced"])


def test_every_blocking_reason_is_listed(k):
    decided = route(
        k,
        result(categories=["price", "safety"], needs_human=True, language="other"),
        failures=[
            CheckFailure(PRICE_MISMATCH, "a"),
            CheckFailure(UNKNOWN_PHONE, "b"),
            CheckFailure(PRICE_MISMATCH, "c"),
        ],
        modes={"safety": "auto"},
        window_open=False,
    )

    assert decided.auto is False
    assert decided.reasons == [
        "the assistant asked for a person to answer",
        "the lead didn't write in English",
        "'price' is set to approval",
        "'safety' is sensitive",
        "check failed: price_mismatch",
        "check failed: unknown_phone",
        "the 24-hour reply window is closed",
    ]


def test_unknown_categories_give_one_fixed_reason(k):
    decided = route(k, result(categories=["other", "Call +91 98765 43210", "price"]))

    assert decided.reasons == ["a category the business doesn't have"]


def test_reasons_never_carry_draft_or_lead_text(k):
    """Reasons go into phone notifications: fixed phrases plus ids from the knowledge folder."""
    decided = route(
        k,
        result(
            categories=["price", "refund for +91 98765 43210"],
            needs_human=True,
            needs_human_reason="Lead +91 98765 43210 asked about refunds",
        ),
        failures=[CheckFailure(UNKNOWN_PHONE, "+91 98765 43210 isn't in the knowledge files")],
    )

    assert not any("98765" in reason or "refund" in reason for reason in decided.reasons)
