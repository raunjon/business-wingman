import shutil
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Faq, KnowledgeError, Offering, Section

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture
def eventco_copy(tmp_path: Path) -> Path:
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    return folder


def test_loads_eventco():
    k = load_knowledge(EXAMPLES / "eventco")

    assert "offering:ev1" in k.entry_ids()
    current = k.entry("offering:ev1")
    assert isinstance(current, Offering)
    assert current.price == Decimal("1500")
    assert current.starts_at is not None and current.starts_at.tzinfo is not None
    assert len(k.faqs) == 8
    assert k.category("safety").sensitive is True
    assert k.category("price").sensitive is False
    assert k.category("nope") is None
    assert len(k.version) == 12


def test_naive_event_time_is_read_in_business_timezone():
    k = load_knowledge(EXAMPLES / "eventco")

    starts_at = k.entry("offering:ev1").starts_at
    assert starts_at == datetime(2026, 12, 19, 19, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    assert starts_at.utcoffset().total_seconds() == 5.5 * 3600


def test_explicit_timezone_is_kept(eventco_copy: Path):
    path = eventco_copy / "offerings.yaml"
    path.write_text(
        path.read_text().replace("starts_at: 2026-12-19T19:00", "starts_at: 2026-12-19T19:00Z")
    )

    k = load_knowledge(eventco_copy)

    assert k.entry("offering:ev1").starts_at.utcoffset().total_seconds() == 0


def test_loads_shopco():
    k = load_knowledge(EXAMPLES / "shopco")

    assert k.offerings
    assert all(o.starts_at is None for o in k.offerings)
    assert k.category("complaint").sensitive is True


def test_entry_ids_cover_every_kind():
    k = load_knowledge(EXAMPLES / "eventco")
    ids = k.entry_ids()

    assert "business:about-us" in ids
    assert "faq:coming-alone" in ids
    assert "policy:age-limit" in ids
    assert isinstance(k.entry("faq:coming-alone"), Faq)
    assert isinstance(k.entry("policy:refunds"), Section)
    assert k.entry("faq:does-not-exist") is None
    assert k.entry("nonsense") is None


def test_known_urls_and_phones(eventco_copy: Path):
    path = eventco_copy / "faqs.yaml"
    path.write_text(
        path.read_text()
        + "\n- id: call-us\n  question: Can I call you?\n"
        + "  answer: Ring +91 98200 12345 or see https://example.com/contact.\n"
    )

    k = load_knowledge(eventco_copy)

    assert "https://pay.example.com/ev1" in k.known_urls()
    assert "https://example.com/contact" in k.known_urls()
    assert "919820012345" in k.known_phones()


def test_version_changes_with_content(eventco_copy: Path):
    before = load_knowledge(eventco_copy).version
    path = eventco_copy / "faqs.yaml"
    path.write_text(path.read_text() + "\n- id: extra\n  question: Extra?\n  answer: Yes.\n")

    after = load_knowledge(eventco_copy).version

    assert before != after
    assert len(after) == 12


def test_version_is_stable():
    assert (
        load_knowledge(EXAMPLES / "eventco").version == load_knowledge(EXAMPLES / "eventco").version
    )


def test_collects_all_errors(eventco_copy: Path):
    path = eventco_copy / "offerings.yaml"
    path.write_text(path.read_text().replace("price: 1500", 'price: "abc"'))
    (eventco_copy / "faqs.yaml").unlink()

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    errors = exc.value.errors
    assert len(errors) == 2
    offering_errors = [e for e in errors if "offerings.yaml" in e]
    faq_errors = [e for e in errors if "faqs.yaml" in e]
    assert len(offering_errors) == 1 and "price" in offering_errors[0]
    assert "ev1" in offering_errors[0]
    assert len(faq_errors) == 1 and "missing" in faq_errors[0]
    assert "offerings.yaml" in str(exc.value) and "faqs.yaml" in str(exc.value)


def test_bad_yaml_is_reported(eventco_copy: Path):
    (eventco_copy / "categories.yaml").write_text("- id: price\n  description: [unclosed\n")

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    assert len(exc.value.errors) == 1
    assert "categories.yaml" in exc.value.errors[0]


def test_list_file_that_is_not_a_list(eventco_copy: Path):
    (eventco_copy / "faqs.yaml").write_text("id: one\nquestion: Q\nanswer: A\n")

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    assert exc.value.errors == ["faqs.yaml: should be a list of entries, each starting with '- '"]


def test_unknown_timezone_is_reported(eventco_copy: Path):
    path = eventco_copy / "settings.yaml"
    path.write_text(path.read_text().replace("Asia/Kolkata", "Mars/Olympus"))

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    assert len(exc.value.errors) == 1
    assert "settings.yaml" in exc.value.errors[0] and "timezone" in exc.value.errors[0]


def test_priority_thresholds_are_read(eventco_copy: Path):
    path = eventco_copy / "settings.yaml"
    path.write_text(path.read_text().replace("slow_minutes: 60", "slow_minutes: 30"))

    rules = load_knowledge(eventco_copy).settings.priority

    assert (rules.window_warning_hours, rules.slow_minutes) == (4, 30)


def test_priority_thresholds_default_when_left_out(eventco_copy: Path):
    path = eventco_copy / "settings.yaml"
    path.write_text(path.read_text().split("# When an open chat")[0])

    rules = load_knowledge(eventco_copy).settings.priority

    assert (rules.window_warning_hours, rules.slow_minutes) == (4, 60)


@pytest.mark.parametrize(
    ("line", "field"),
    [("slow_minutes: 0", "slow_minutes"), ("window_warning_hours: 30", "window_warning_hours")],
)
def test_bad_priority_thresholds_are_reported(eventco_copy: Path, line: str, field: str):
    path = eventco_copy / "settings.yaml"
    old = "slow_minutes: 60" if field == "slow_minutes" else "window_warning_hours: 4"
    path.write_text(path.read_text().replace(old, line))

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    assert len(exc.value.errors) == 1
    assert "settings.yaml" in exc.value.errors[0] and field in exc.value.errors[0]


def test_duplicate_ids_are_reported(eventco_copy: Path):
    path = eventco_copy / "faqs.yaml"
    path.write_text(path.read_text() + "\n- id: parking\n  question: Again?\n  answer: Yes.\n")

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    assert exc.value.errors == ["faqs.yaml: id 'parking' is used more than once"]


def test_markdown_sections(eventco_copy: Path):
    (eventco_copy / "policies.md").write_text(
        "## Refund Policy\n\nFull refund up to 48 hours before.\n\n"
        "## Age limit\n\nGuests must be 25 to 45.\n"
    )

    k = load_knowledge(eventco_copy)

    assert [s.id for s in k.policies] == ["refund-policy", "age-limit"]
    assert k.policies[0].title == "Refund Policy"
    assert k.policies[0].body == "Full refund up to 48 hours before."
    assert "policy:refund-policy" in k.entry_ids()


def test_markdown_text_before_first_heading_is_reported(eventco_copy: Path):
    (eventco_copy / "policies.md").write_text("Some intro.\n\n## Refunds\n\nText.\n")

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    assert len(exc.value.errors) == 1
    assert "policies.md" in exc.value.errors[0] and "heading" in exc.value.errors[0]


@pytest.mark.parametrize("bad", ["2026-13-19", "2026-12-19T25:00:00"])
def test_invalid_unquoted_date_is_reported(eventco_copy: Path, bad: str):
    path = eventco_copy / "offerings.yaml"
    path.write_text(path.read_text().replace("starts_at: 2026-12-19T19:00", f"starts_at: {bad}"))
    (eventco_copy / "faqs.yaml").unlink()

    with pytest.raises(KnowledgeError) as exc:
        load_knowledge(eventco_copy)

    errors = exc.value.errors
    assert len(errors) == 2
    assert any("offerings.yaml" in e and "date" in e for e in errors)
    assert any("faqs.yaml" in e for e in errors)


def test_phone_numbers_are_kept_apart(eventco_copy: Path):
    path = eventco_copy / "faqs.yaml"
    path.write_text(
        path.read_text()
        + "\n- id: numbers\n  question: Numbers?\n"
        + "  answer: |-\n    9820012345\n    9876543210\n"
        + "    Or 9811122233 9822233344, or (022) 2640 1234.\n"
    )

    phones = load_knowledge(eventco_copy).known_phones()

    assert {"9820012345", "9876543210", "9811122233", "9822233344", "02226401234"} <= phones
    assert not any(len(p) > 15 for p in phones)


def _with_faq_answer(folder: Path, answer: str) -> Path:
    path = folder / "faqs.yaml"
    quoted = answer.replace("'", "''")
    path.write_text(path.read_text() + f"\n- id: extra\n  question: Extra?\n  answer: '{quoted}'\n")
    return folder


def test_country_code_before_parenthesised_area_code(eventco_copy: Path):
    k = load_knowledge(
        _with_faq_answer(eventco_copy, "Call +1 (415) 555-2671 or +44 (20) 7946 0958.")
    )

    assert {"14155552671", "442079460958"} <= k.known_phones()
    assert "4155552671" not in k.known_phones()


def test_urls_keep_balanced_parentheses(eventco_copy: Path):
    k = load_knowledge(
        _with_faq_answer(
            eventco_copy,
            "See https://en.wikipedia.org/wiki/Mumbai_(city), "
            "(or https://example.com/a) and [map](https://example.com/map).",
        )
    )

    urls = k.known_urls()
    assert "https://en.wikipedia.org/wiki/Mumbai_(city)" in urls
    assert "https://example.com/a" in urls
    assert "https://example.com/map" in urls
