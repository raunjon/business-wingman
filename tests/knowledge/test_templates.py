"""templates.yaml (BW-65): the account's WhatsApp templates as a knowledge file. Optional, and
loaded and checked like the others."""

import shutil
from pathlib import Path

import pytest

from wingman_leads.knowledge.check import check_knowledge, check_templates
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import KnowledgeError, Template

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"

TICKET = """\
- name: ticket_confirmation
  language: en
  status: approved
  category: utility
  meta_id: "1234567890"
  purpose: confirmation
  header_format: text
  header: "Your ticket for {{1}}"
  body: "Hi {{1}}, you're in for {{2}} on {{3}}. Show this message at the door."
  footer: EventCo
  buttons:
    - type: url
      text: View ticket
      url: "https://eventco.example.com/t/{{1}}"
    - type: quick_reply
      text: Thanks!
  variables:
    - {part: header, key: "1", example: Saturday Mixer, source: offering.name}
    - {part: body, key: "1", example: Asha, source: lead.name}
    - {part: body, key: "2", example: Saturday Mixer, source: offering.name}
    - {part: body, key: "3", example: "Sat 20 Dec, 7pm", source: offering.date}
    - {part: button 1, key: "1", example: abc123, source: given}
"""


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    (copy / "templates.yaml").unlink(missing_ok=True)
    # These tests are about templates.yaml alone; the path checks it against its stages.
    (copy / "path.yaml").unlink(missing_ok=True)
    return copy


def write(folder: Path, text: str) -> None:
    (folder / "templates.yaml").write_text(text, encoding="utf-8")


def test_the_file_is_optional(folder):
    knowledge = load_knowledge(folder)

    assert knowledge.templates == []
    assert check_knowledge(knowledge) == []


def test_a_template_is_loaded_with_its_parts_variables_and_purpose(folder):
    write(folder, TICKET)

    knowledge = load_knowledge(folder)

    assert check_knowledge(knowledge) == []
    (t,) = knowledge.templates
    assert (t.name, t.language, t.status, t.category) == (
        "ticket_confirmation",
        "en",
        "approved",
        "utility",
    )
    assert t.purpose == "confirmation"
    assert t.header == "Your ticket for {{1}}"
    assert t.footer == "EventCo"
    assert [b.type for b in t.buttons] == ["url", "quick_reply"]
    assert t.buttons[0].url == "https://eventco.example.com/t/{{1}}"
    assert [(v.part, v.key, v.source) for v in t.variables] == [
        ("header", "1", "offering.name"),
        ("body", "1", "lead.name"),
        ("body", "2", "offering.name"),
        ("body", "3", "offering.date"),
        ("button 1", "1", "given"),
    ]
    assert t.label == "ticket_confirmation (en)"


def test_the_file_is_part_of_the_knowledge_version(folder):
    before = load_knowledge(folder).version
    write(folder, TICKET)

    assert load_knowledge(folder).version != before


def test_purpose_and_sources_can_be_left_out_until_someone_fills_them_in(folder):
    write(
        folder,
        """\
- name: hello
  language: en_US
  status: pending
  category: marketing
  body: "Hi {{1}}!"
  variables:
    - {part: body, key: "1", example: Asha}
""",
    )

    knowledge = load_knowledge(folder)

    assert check_knowledge(knowledge) == []
    assert knowledge.templates[0].purpose is None
    assert knowledge.templates[0].variables[0].source is None


@pytest.mark.parametrize(
    ("line", "wrong"),
    [
        ("purpose: confirmation", "purpose: upsell"),
        ("status: approved", "status: live"),
        ("category: utility", "category: promo"),
    ],
)
def test_unknown_values_are_refused_with_the_field_named(folder, line, wrong):
    write(folder, TICKET.replace(line, wrong))

    with pytest.raises(KnowledgeError) as raised:
        load_knowledge(folder)

    (error,) = raised.value.errors
    assert error.startswith("templates.yaml: entry 1 (name 'ticket_confirmation'), ")
    assert f"field '{line.split(':')[0]}'" in error


def test_an_unknown_value_source_is_refused(folder):
    write(folder, TICKET.replace("source: lead.name", "source: lead.mood"))

    with pytest.raises(KnowledgeError) as raised:
        load_knowledge(folder)

    assert any("source" in e and "templates.yaml" in e for e in raised.value.errors)


def test_the_file_must_be_a_list(folder):
    write(folder, "name: hello\n")

    with pytest.raises(KnowledgeError) as raised:
        load_knowledge(folder)

    assert any(e.startswith("templates.yaml:") for e in raised.value.errors)


def template(**fields) -> Template:
    base = dict(
        name="hello",
        language="en",
        status="approved",
        category="marketing",
        body="Hi {{1}}!",
        variables=[{"part": "body", "key": "1", "example": "Asha"}],
    )
    base.update(fields)
    return Template.model_validate(base)


def test_a_name_may_appear_once_per_language():
    problems = check_templates([template(), template(language="hi"), template()])

    assert problems == ["templates.yaml: 'hello' in language 'en' is listed more than once"]


def test_with_a_purpose_every_variable_needs_a_source():
    problems = check_templates([template(purpose="welcome")])

    assert problems == [
        "templates.yaml: hello (en) has purpose 'welcome', so {{1}} in the body needs a "
        "source: say where its value comes from (for example lead.name, or given)"
    ]


def test_a_placeholder_without_a_variable_entry_is_reported():
    problems = check_templates([template(body="Hi {{1}}, see you {{2}}", variables=[])])

    assert problems == [
        "templates.yaml: hello (en): {{1}} in the body has no entry under variables",
        "templates.yaml: hello (en): {{2}} in the body has no entry under variables",
    ]


def test_a_variable_the_text_does_not_use_is_reported():
    problems = check_templates(
        [
            template(
                variables=[
                    {"part": "body", "key": "1"},
                    {"part": "header", "key": "1"},
                    {"part": "button 2", "key": "1"},
                ]
            )
        ]
    )

    assert problems == [
        "templates.yaml: hello (en): variables lists {{1}} in the header, which the header "
        "doesn't use",
        "templates.yaml: hello (en): variables lists {{1}} in button 2, but there is no button 2",
    ]


def test_named_parameters_and_button_urls_are_matched_too():
    problems = check_templates(
        [
            template(
                body="Hi {{first_name}}",
                buttons=[{"type": "url", "text": "Pay", "url": "https://pay.example.com/{{1}}"}],
                variables=[
                    {"part": "body", "key": "first_name", "source": "lead.name"},
                    {"part": "button 1", "key": "1", "source": "given"},
                ],
                purpose="payment_link",
            )
        ]
    )

    assert problems == []


def test_check_knowledge_includes_the_template_problems(folder):
    write(folder, TICKET.replace("source: lead.name", "source: null"))

    problems = check_knowledge(load_knowledge(folder))

    assert problems == [
        "templates.yaml: ticket_confirmation (en) has purpose 'confirmation', so {{1}} in the "
        "body needs a source: say where its value comes from (for example lead.name, or given)"
    ]
