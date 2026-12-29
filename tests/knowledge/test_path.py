"""path.yaml (BW-66): the conversion path, an optional knowledge file checked against the
templates and offerings."""

import shutil
from pathlib import Path

import pytest
import yaml

from wingman_leads.knowledge.check import check_knowledge, path_notices
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import KnowledgeError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


def path_of(folder: Path) -> dict:
    return yaml.safe_load((folder / "path.yaml").read_text())


def write_path(folder: Path, data: dict) -> None:
    (folder / "path.yaml").write_text(yaml.safe_dump(data, sort_keys=False))


def problems_with(folder: Path, change) -> list[str]:
    data = path_of(folder)
    change(data)
    write_path(folder, data)
    return check_knowledge(load_knowledge(folder))


def load_errors(folder: Path, change) -> list[str]:
    data = path_of(folder)
    change(data)
    write_path(folder, data)
    with pytest.raises(KnowledgeError) as caught:
        load_knowledge(folder)
    return caught.value.errors


def stage(data: dict, stage_id: str) -> dict:
    return next(s for s in data["stages"] if s["id"] == stage_id)


@pytest.mark.parametrize("business", ["eventco", "shopco"])
def test_both_example_paths_load_and_pass_check(business):
    k = load_knowledge(EXAMPLES / business)

    assert k.path is not None
    assert k.path.stages
    assert check_knowledge(k) == []


def test_eventco_path_in_order():
    path = load_knowledge(EXAMPLES / "eventco").path

    assert [(s.id, s.kind, s.template) for s in path.stages] == [
        ("welcome", "assistant", "event_welcome"),
        ("engaged", "assistant", None),
        ("call", "human", None),
        ("payment", "assistant", "event_payment_link"),
        ("ticket", "assistant", "ticket_confirmation"),
    ]
    assert path.ending == "close"
    assert path.confirmation_template == "ticket_confirmation"
    assert [(a.ad_id, a.offering) for a in path.ads] == [("120210000000001", "ev1")]
    assert path.stages[1].when.signals == ["asked_price", "asked_venue", "asked_who_comes"]
    assert path.stages[3].when.event == "outcome_positive"


def test_path_is_optional(folder):
    (folder / "path.yaml").unlink()

    k = load_knowledge(folder)

    assert k.path is None
    assert check_knowledge(k) == []


def test_path_changes_the_knowledge_version(folder):
    before = load_knowledge(folder).version
    data = path_of(folder)
    stage(data, "call")["name"] = "Phone call"
    write_path(folder, data)

    assert load_knowledge(folder).version != before


# Cross-file checks


def test_a_template_not_in_templates_yaml(folder):
    problems = problems_with(folder, lambda d: stage(d, "payment").update(template="pay_now"))

    assert problems == [
        "path.yaml: stage 'payment' sends template 'pay_now', which isn't in templates.yaml"
    ]


def test_a_template_that_isnt_approved_is_a_notice_not_a_problem(folder):
    # Meta approves and pauses templates on its own: that can't make the knowledge unusable.
    text = (folder / "templates.yaml").read_text()
    (folder / "templates.yaml").write_text(text.replace("status: approved", "status: paused", 1))

    k = load_knowledge(folder)

    assert check_knowledge(k) == []
    assert path_notices(k) == [
        "path.yaml: stage 'welcome' sends template 'event_welcome', which isn't approved on "
        "WhatsApp (it is paused), so it can't be sent yet"
    ]


def test_a_confirmation_template_no_stage_sends_gets_a_notice_too(folder):
    text = (folder / "templates.yaml").read_text()
    head, sep, rest = text.partition("- name: ticket_confirmation")
    (folder / "templates.yaml").write_text(
        head + sep + rest.replace("status: approved", "status: pending", 1)
    )

    problems = problems_with(folder, lambda d: stage(d, "ticket").update(template=None))

    assert problems == []
    assert path_notices(load_knowledge(folder)) == [
        "path.yaml: the confirmation template 'ticket_confirmation' isn't approved on WhatsApp "
        "(it is pending), so it can't be sent yet"
    ]


def test_a_template_that_isnt_approved_still_needs_its_sources(folder):
    problems = problems_with(folder, lambda d: d.update(confirmation_template="event_reminder"))

    assert problems[0] == (
        "path.yaml: the confirmation template 'event_reminder', but {{1}} in the body has no "
        "source in templates.yaml: say where its value comes from"
    )


def test_the_examples_have_no_notices():
    for business in ("eventco", "shopco"):
        assert path_notices(load_knowledge(EXAMPLES / business)) == []


HINDI_WELCOME = """
- name: event_welcome
  language: hi
  status: pending
  category: marketing
  body: "Namaste {{1}}!"
  variables:
    - {part: body, key: "1", example: Asha}
"""


def test_every_language_of_a_path_template_needs_its_sources_whatever_its_status(folder):
    with (folder / "templates.yaml").open("a") as f:
        f.write(HINDI_WELCOME)

    problems = check_knowledge(load_knowledge(folder))

    assert problems == [
        "path.yaml: stage 'welcome' sends template 'event_welcome' (hi), but {{1}} in the body "
        "has no source in templates.yaml: say where its value comes from"
    ]


def test_pausing_a_language_never_changes_the_problems(folder):
    with (folder / "templates.yaml").open("a") as f:
        f.write(HINDI_WELCOME)
    before = check_knowledge(load_knowledge(folder))
    text = (folder / "templates.yaml").read_text()
    (folder / "templates.yaml").write_text(text.replace("status: approved", "status: paused", 1))

    k = load_knowledge(folder)

    assert check_knowledge(k) == before
    assert path_notices(k) == [
        "path.yaml: stage 'welcome' sends template 'event_welcome', which isn't approved on "
        "WhatsApp (it is paused or pending), so it can't be sent yet"
    ]


def test_a_template_variable_without_a_source(folder):
    text = (folder / "templates.yaml").read_text()
    text = text.replace("source: lead.name\n", "source: null\n", 1)
    (folder / "templates.yaml").write_text(text)
    # The welcome template no longer says where {{1}} comes from. Clear its purpose too, so only
    # the path asks for sources.
    (folder / "templates.yaml").write_text(text.replace("purpose: welcome\n", "purpose: null\n", 1))

    problems = check_knowledge(load_knowledge(folder))

    assert problems == [
        "path.yaml: stage 'welcome' sends template 'event_welcome', but {{1}} in the body has "
        "no source in templates.yaml: say where its value comes from"
    ]


def test_the_confirmation_template_must_exist(folder):
    problems = problems_with(folder, lambda d: d.update(confirmation_template="ticket"))

    assert problems == ["path.yaml: the confirmation template 'ticket' isn't in templates.yaml"]


def test_a_path_with_templates_but_no_templates_file(folder):
    (folder / "templates.yaml").unlink()

    problems = check_knowledge(load_knowledge(folder))

    assert problems == [
        "path.yaml: names templates (event_welcome, event_payment_link, ticket_confirmation), "
        "but there is no templates.yaml; add it, or run `wingman templates refresh`"
    ]


def test_a_required_fact_a_current_offering_lacks(folder):
    offerings = yaml.safe_load((folder / "offerings.yaml").read_text())
    del offerings[0]["payment_link"]
    (folder / "offerings.yaml").write_text(yaml.safe_dump(offerings, sort_keys=False))

    problems = check_knowledge(load_knowledge(folder))

    assert problems == [
        "path.yaml: stage 'payment' needs offering.payment_link, but current offering 'ev1' "
        "has no payment_link in offerings.yaml"
    ]


def test_a_required_fact_that_isnt_an_offering_field(folder):
    errors = load_errors(
        folder, lambda d: stage(d, "payment")["required_facts"].append("offering.paid_event")
    )

    assert len(errors) == 1
    assert errors[0].startswith("path.yaml: field 'stages.3.required_facts.3'")
    assert "offering.payment_link" in errors[0]


def test_stage_ids_are_unique(folder):
    problems = problems_with(folder, lambda d: stage(d, "engaged").update(id="welcome"))

    assert problems == ["path.yaml: stage id 'welcome' is used more than once"]


def test_custom_events_are_named_once_and_never_as_a_built_in(folder):
    def change(d):
        d["events"] = ["ticket_scanned", "ticket_scanned", "payment_received"]

    problems = problems_with(folder, change)

    assert problems == [
        "path.yaml: event 'ticket_scanned' is listed more than once under events",
        "path.yaml: 'payment_received' is a built-in event; take it out of events",
    ]


def test_a_custom_event_must_be_listed(folder):
    problems = problems_with(
        folder, lambda d: stage(d, "ticket").update(when={"event": "ticket_paid"})
    )

    assert problems == [
        "path.yaml: stage 'ticket' starts on event 'ticket_paid', which is neither a built-in "
        "event nor listed under events"
    ]


def test_a_listed_custom_event_can_start_a_stage(folder):
    def change(d):
        d["events"] = ["ticket_paid"]
        stage(d, "ticket")["when"] = {"event": "ticket_paid"}

    assert problems_with(folder, change) == []


def test_ads_map_to_real_offerings_once_each(folder):
    def change(d):
        d["ads"] = [
            {"ad_id": "1", "offering": "ev1"},
            {"ad_id": "1", "offering": "ev0"},
            {"ad_id": "2", "offering": "ev9"},
        ]

    problems = problems_with(folder, change)

    assert problems == [
        "path.yaml: ad '1' is mapped more than once",
        "path.yaml: ad '2' maps to offering 'ev9', which isn't in offerings.yaml",
    ]


def test_events_that_need_a_previous_stage(folder):
    def change(d):
        stage(d, "welcome")["when"] = {"event": "template_sent"}
        # Order becomes welcome, engaged, payment, call, ticket.
        d["stages"][2], d["stages"][3] = d["stages"][3], d["stages"][2]
        stage(d, "call")["when"] = {"event": "template_sent"}
        stage(d, "ticket")["when"] = {"event": "template_sent"}

    problems = problems_with(folder, change)

    assert problems == [
        "path.yaml: stage 'welcome' starts on template_sent, but it is the first stage",
        "path.yaml: stage 'payment' starts on outcome_positive, but the stage before it "
        "('engaged') is not a human step",
        "path.yaml: stage 'ticket' starts on template_sent, but the stage before it "
        "('call') sends no template",
    ]


def test_a_stage_starts_on_signals_or_one_event_not_both(folder):
    errors = load_errors(
        folder,
        lambda d: stage(d, "call").update(when={"signals": ["ready"], "event": "first_message"}),
    )

    assert errors == ["path.yaml: field 'stages.2.when': say either signals or event, not both"]


def test_a_stage_needs_a_start(folder):
    errors = load_errors(folder, lambda d: stage(d, "call").update(when={}))

    assert errors == ["path.yaml: field 'stages.2.when': say when it starts: signals or an event"]


def test_kind_and_ending_are_from_their_lists(folder):
    def change(d):
        d["ending"] = "done"
        stage(d, "call")["kind"] = "robot"

    errors = load_errors(folder, change)

    assert len(errors) == 2
    assert errors[0].startswith("path.yaml: field 'ending'")
    assert errors[1].startswith("path.yaml: field 'stages.2.kind'")


def test_a_path_needs_stages(folder):
    errors = load_errors(folder, lambda d: d.update(stages=[]))

    assert len(errors) == 1
    assert errors[0].startswith("path.yaml: field 'stages'")


def test_a_path_that_isnt_a_mapping(folder):
    (folder / "path.yaml").write_text("- welcome\n- call\n")

    with pytest.raises(KnowledgeError) as caught:
        load_knowledge(folder)

    assert caught.value.errors == [
        "path.yaml: should be a set of 'field: value' lines (ending, confirmation_template, "
        "stages, ...)"
    ]


def test_a_media_header_template_the_path_sends_needs_a_link(folder):
    # A notice, not a problem: Meta refuses the send, but the rest of the knowledge still works.
    text = (folder / "templates.yaml").read_text()
    (folder / "templates.yaml").write_text(
        text.replace("  purpose: welcome\n", "  purpose: welcome\n  header_format: image\n", 1)
    )

    k = load_knowledge(folder)

    assert check_knowledge(k) == []
    assert path_notices(k) == [
        "path.yaml: stage 'welcome' sends template 'event_welcome', which has an image header "
        "but no header_media link in templates.yaml, so WhatsApp would refuse it"
    ]

    (folder / "templates.yaml").write_text(
        text.replace(
            "  purpose: welcome\n",
            "  purpose: welcome\n  header_format: image\n"
            "  header_media: https://example.com/mixer.jpg\n",
            1,
        )
    )
    assert path_notices(load_knowledge(folder)) == []
