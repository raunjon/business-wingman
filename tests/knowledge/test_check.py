from decimal import Decimal
from pathlib import Path

import pytest

from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Category, Faq, Knowledge, Offering, Section

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture
def eventco() -> Knowledge:
    return load_knowledge(EXAMPLES / "eventco")


@pytest.mark.parametrize("name", ["eventco", "shopco"])
def test_examples_have_no_problems(name: str):
    assert check_knowledge(load_knowledge(EXAMPLES / name)) == []


def test_duplicate_faq_id(eventco: Knowledge):
    k = eventco.model_copy(
        update={"faqs": [*eventco.faqs, Faq(id="parking", question="Q", answer="A")]}
    )

    problems = check_knowledge(k)

    assert len(problems) == 1
    assert "faq" in problems[0] and "parking" in problems[0]


@pytest.mark.parametrize(
    ("field", "extra"),
    [
        ("offerings", Offering(id="ev1", name="Again", status="past")),
        ("categories", Category(id="price", description="Again")),
        ("business", Section(id="about-us", title="About us", body="Again")),
        ("policies", Section(id="refunds", title="Refunds", body="Again")),
    ],
)
def test_duplicate_ids_in_every_list(eventco: Knowledge, field: str, extra):
    k = eventco.model_copy(update={field: [*getattr(eventco, field), extra]})

    problems = check_knowledge(k)

    assert len(problems) == 1
    assert extra.id in problems[0]


@pytest.mark.parametrize("category_id", ["other", "Other"])
def test_reserved_other_category(eventco: Knowledge, category_id: str):
    k = eventco.model_copy(
        update={"categories": [*eventco.categories, Category(id=category_id, description="x")]}
    )

    problems = check_knowledge(k)

    assert len(problems) == 1
    assert "other" in problems[0] and "reserved" in problems[0]


def test_upcoming_offering_but_none_current(eventco: Knowledge):
    # Something is on sale soon but nothing is marked as the one being sold now.
    statuses = {"ev1": "upcoming", "ev0": "past"}
    offerings = [o.model_copy(update={"status": statuses[o.id]}) for o in eventco.offerings]
    k = eventco.model_copy(update={"offerings": offerings})

    problems = check_knowledge(k)

    assert len(problems) == 1
    assert "current" in problems[0]


def test_only_past_offerings_is_fine(eventco: Knowledge):
    # Between events: nothing to sell yet, but leads can still ask about past ones.
    past_only = [o.model_copy(update={"status": "past"}) for o in eventco.offerings]

    assert check_knowledge(eventco.model_copy(update={"offerings": past_only})) == []


def test_no_offerings_at_all_is_fine(eventco: Knowledge):
    # The path's ad maps to ev1, so it goes too.
    assert check_knowledge(eventco.model_copy(update={"offerings": [], "path": None})) == []


@pytest.mark.parametrize("link", ["http://pay.example.com/ev1", "pay.example.com/ev1"])
def test_payment_link_must_be_https(eventco: Knowledge, link: str):
    past = Offering(id="ev9", name="Old", status="past", price=Decimal("1"), payment_link=link)
    k = eventco.model_copy(update={"offerings": [*eventco.offerings, past]})

    problems = check_knowledge(k)

    assert len(problems) == 1
    assert "ev9" in problems[0] and "https://" in problems[0]


def test_all_problems_reported_together(eventco: Knowledge):
    k = eventco.model_copy(
        update={
            "faqs": [*eventco.faqs, Faq(id="parking", question="Q", answer="A")],
            "categories": [*eventco.categories, Category(id="other", description="x")],
            "offerings": [o.model_copy(update={"status": "upcoming"}) for o in eventco.offerings],
        }
    )

    assert len(check_knowledge(k)) == 3
