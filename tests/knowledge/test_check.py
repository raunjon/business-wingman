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


# ---------------------------------------------------------------- FAQ buttons (BW-94)


def _with_buttons(k: Knowledge, buttons: list[str]) -> Knowledge:
    faq = Faq(id="call-slot", question="When can you call?", answer="Pick a slot.", buttons=buttons)
    return k.model_copy(update={"faqs": [*k.faqs, faq]})


@pytest.mark.parametrize(
    "buttons",
    [[], ["Morning"], ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"], ["Exactly twenty chars"]],
)
def test_faq_buttons_within_the_limits(eventco: Knowledge, buttons: list[str]):
    assert len("Exactly twenty chars") == 20
    assert check_knowledge(_with_buttons(eventco, buttons)) == []


def test_faq_with_a_fourth_button(eventco: Knowledge):
    problems = check_knowledge(_with_buttons(eventco, ["A", "B", "C", "D"]))

    assert problems == ["faqs.yaml: 'call-slot' has 4 buttons; WhatsApp allows at most 3"]


def test_faq_button_over_twenty_characters(eventco: Knowledge):
    problems = check_knowledge(_with_buttons(eventco, ["Morning", "Twenty-one characters"]))

    assert problems == [
        "faqs.yaml: 'call-slot' button 'Twenty-one characters' has 21 characters; WhatsApp "
        "allows at most 20"
    ]


@pytest.mark.parametrize("twin", ["Morning", " morning "])
def test_faq_duplicate_button_titles(eventco: Knowledge, twin: str):
    problems = check_knowledge(_with_buttons(eventco, ["Morning", twin]))

    assert problems == ["faqs.yaml: 'call-slot' has the button 'Morning' more than once"]


def test_faq_blank_button(eventco: Knowledge):
    problems = check_knowledge(_with_buttons(eventco, ["Morning", "  "]))

    assert problems == ["faqs.yaml: 'call-slot' has a blank button title"]


def test_faq_buttons_load_from_yaml(tmp_path):
    import shutil

    folder = tmp_path / "k"
    shutil.copytree(EXAMPLES / "eventco", folder)
    with (folder / "faqs.yaml").open("a") as f:
        f.write(
            "\n- id: call-slot\n  question: When can you call me?\n  answer: Pick a time.\n"
            "  buttons: ['11 AM – 3 PM', '3 – 6 PM', '6 – 9 PM']\n"
        )

    k = load_knowledge(folder)

    faq = next(f for f in k.faqs if f.id == "call-slot")
    assert faq.buttons == ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"]
    assert next(f for f in k.faqs if f.id == "parking").buttons == []
