"""Refreshing templates.yaml from Meta (BW-65): Meta's side is replaced, what the owner filled in
(purpose, each variable's source) is kept, and templates gone from the account are reported."""

import shutil
from pathlib import Path

import pytest
import yaml

from wingman_leads.channels.whatsapp_templates import (
    FetchedTemplates,
    TemplatesFetchError,
)
from wingman_leads.knowledge.check import check_knowledge, check_templates
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import load_knowledge, load_templates
from wingman_leads.knowledge.models import KnowledgeError, Template
from wingman_leads.knowledge.templates_refresh import (
    merge,
    refresh_folder,
    refresh_holder,
    to_yaml,
)

EVENTCO = Path(__file__).resolve().parents[2] / "examples" / "eventco"


def template(name="hello", **fields) -> Template:
    base = dict(
        name=name,
        language="en",
        status="approved",
        category="utility",
        meta_id=f"id-{name}",
        body="Hi {{1}}!",
        variables=[{"part": "body", "key": "1", "example": "Asha"}],
    )
    base.update(fields)
    return Template.model_validate(base)


def owned(name="hello", **fields) -> Template:
    """As the owner left it: a purpose and every source filled in."""
    return template(
        name,
        purpose="welcome",
        variables=[{"part": "body", "key": "1", "example": "Asha", "source": "lead.name"}],
        **fields,
    )


def test_a_new_template_is_added_without_a_purpose():
    merged, report = merge([], [template()])

    assert merged == [template()]
    assert report.added == ["hello (en)"]
    assert report.changed == report.gone == report.given == []


def test_the_owners_purpose_and_sources_survive_a_refresh():
    fresh = template(status="paused", body="Hi {{1}}! Welcome.")

    merged, report = merge([owned()], [fresh])

    (t,) = merged
    assert t.purpose == "welcome"
    assert t.variables[0].source == "lead.name"
    assert (t.status, t.body) == ("paused", "Hi {{1}}! Welcome.")
    assert report.changed == ["hello (en)"]
    assert report.added == []


def test_nothing_changed_is_reported_as_nothing():
    merged, report = merge([owned()], [template()])

    assert merged == [owned()]
    assert report.added == report.changed == report.gone == report.given == []
    assert report.total == 1


def test_a_template_gone_from_meta_is_kept_as_missing_and_reported():
    merged, report = merge([owned(), owned("bye")], [template()])

    assert [(t.name, t.status, t.purpose) for t in merged] == [
        ("hello", "approved", "welcome"),
        ("bye", "missing", "welcome"),
    ]
    assert report.gone == ["bye (en)"]

    # Still missing next time: not reported again.
    _, again = merge(merged, [template()])
    assert again.gone == []


def test_a_template_meta_returned_but_wingman_couldnt_read_is_kept_as_it_was():
    # Meta still has "bye"; the parser skipped it. That is not a removal.
    merged, report = merge([owned(), owned("bye")], [template()], unread=["bye (en)"])

    assert [(t.name, t.status, t.purpose) for t in merged] == [
        ("hello", "approved", "welcome"),
        ("bye", "approved", "welcome"),
    ]
    assert report.gone == []


def test_when_the_list_was_cut_short_nothing_is_marked_missing():
    merged, report = merge([owned(), owned("bye")], [template()], complete=False)

    assert [(t.name, t.status) for t in merged] == [("hello", "approved"), ("bye", "approved")]
    assert report.gone == []
    assert report.incomplete
    assert any("not every template" in line for line in report.summary())


def test_a_new_language_takes_the_purpose_and_sources_of_the_one_already_there():
    hindi = template(
        language="hi",
        body="Namaste {{1}}, {{2}}!",
        variables=[
            {"part": "body", "key": "1", "example": "Asha"},
            {"part": "body", "key": "2", "example": "aaiye"},
        ],
    )

    merged, report = merge([owned()], [template(), hindi])

    assert [(t.language, t.purpose) for t in merged] == [("en", "welcome"), ("hi", "welcome")]
    assert [(v.key, v.source) for v in merged[1].variables] == [("1", "lead.name"), ("2", "given")]
    assert report.added == ["hello (hi)"]
    # Only the variable with nothing to copy is the owner's to look at.
    assert report.given == ["hello (hi): {{2}} in the body"]


def test_a_template_the_path_sends_is_in_use_even_without_a_purpose():
    # Sources filled in, no purpose: the path still needs every variable to have one.
    sourced = template(
        variables=[{"part": "body", "key": "1", "example": "A", "source": "lead.name"}]
    )
    fresh = template(
        body="Hi {{1}}, {{2}}!",
        variables=[
            {"part": "body", "key": "1", "example": "A"},
            {"part": "body", "key": "2", "example": "B"},
        ],
    )

    merged, report = merge([sourced], [fresh, template(language="hi")], in_use={"hello"})

    assert [(v.key, v.source) for v in merged[0].variables] == [("1", "lead.name"), ("2", "given")]
    assert merged[0].purpose is None
    assert [(v.key, v.source) for v in merged[1].variables] == [("1", "lead.name")]
    assert report.given == ["hello (en): {{2}} in the body"]


def test_refresh_keeps_the_path_passing_when_a_path_template_without_a_purpose_grows(folder):
    text = (folder / "templates.yaml").read_text()
    (folder / "templates.yaml").write_text(text.replace("purpose: welcome\n", "purpose: null\n"))
    templates = load_templates((folder / "templates.yaml").read_bytes())
    welcome = next(t for t in templates if t.name == "event_welcome")
    grown = welcome.model_copy(
        update={
            "body": welcome.body + " {{4}}",
            "variables": [v.model_copy(update={"source": None}) for v in welcome.variables]
            + [welcome.variables[0].model_copy(update={"key": "4", "source": None})],
        }
    )
    others = [t for t in templates if t.name != "event_welcome"]

    report = refresh_folder(folder, FakeSource(grown, *others))
    k = load_knowledge(folder)
    holder_outcome = refresh_holder(KnowledgeHolder(folder), FakeSource(grown, *others))

    assert report.given == ["event_welcome (en): {{4}} in the body"]
    assert check_knowledge(k) == []
    assert holder_outcome.ok, holder_outcome.errors


def test_a_new_language_of_a_template_without_a_purpose_stays_without_one():
    merged, report = merge([template()], [template(), template(language="hi")])

    assert [(t.language, t.purpose) for t in merged] == [("en", None), ("hi", None)]
    assert report.given == []


def test_a_new_variable_in_a_template_with_a_purpose_is_set_to_given_and_reported():
    fresh = template(
        body="Hi {{1}}, see you on {{2}}!",
        variables=[
            {"part": "body", "key": "1", "example": "Asha"},
            {"part": "body", "key": "2", "example": "Sat"},
        ],
    )

    merged, report = merge([owned()], [fresh])

    assert [(v.key, v.source) for v in merged[0].variables] == [("1", "lead.name"), ("2", "given")]
    assert report.given == ["hello (en): {{2}} in the body"]
    # So the file still passes its checks after a refresh.
    assert check_templates(merged) == []


def test_existing_order_is_kept_and_new_ones_follow_in_metas_order():
    merged, _ = merge(
        [owned("b"), owned("a")], [template("c"), template("a"), template("b"), template("d")]
    )

    assert [t.name for t in merged] == ["b", "a", "c", "d"]


def test_the_yaml_round_trips_and_shows_the_fields_to_fill_in():
    templates = [owned(), template("bye", header_format="image")]

    text = to_yaml(templates).decode()

    assert text.startswith("# ")
    assert load_templates(text.encode()) == templates
    entries = yaml.safe_load(text)
    assert entries[1]["purpose"] is None
    assert entries[1]["variables"][0]["source"] is None
    assert "footer" not in entries[1]


class FakeSource:
    def __init__(
        self, *templates: Template, skipped=(), complete=True, fails_with: str | None = None
    ):
        self.fetched = FetchedTemplates(list(templates), list(skipped), complete=complete)
        self.fails_with = fails_with

    def fetch(self) -> FetchedTemplates:
        if self.fails_with is not None:
            raise TemplatesFetchError(self.fails_with)
        return self.fetched


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


def test_refresh_folder_writes_the_merged_file(folder):
    before = load_templates((folder / "templates.yaml").read_bytes())
    welcome = next(t for t in before if t.name == "event_welcome")
    fresh = welcome.model_copy(update={"purpose": None, "status": "paused"})
    fresh = fresh.model_copy(
        update={"variables": [v.model_copy(update={"source": None}) for v in fresh.variables]}
    )

    report = refresh_folder(folder, FakeSource(fresh, template("new_one"), skipped=["odd (en)"]))

    after = load_knowledge(folder).templates
    by_name = {t.name: t for t in after}
    assert by_name["event_welcome"].status == "paused"
    assert by_name["event_welcome"].purpose == "welcome"
    assert by_name["new_one"].purpose is None
    assert by_name["ticket_confirmation"].status == "missing"
    assert report.added == ["new_one (en)"]
    assert report.changed == ["event_welcome (en)"]
    assert "ticket_confirmation (en)" in report.gone
    assert report.skipped == ["odd (en)"]


def test_refresh_folder_keeps_a_template_meta_returned_but_wingman_couldnt_read(folder):
    before = {t.name: t for t in load_templates((folder / "templates.yaml").read_bytes())}
    others = [t for name, t in before.items() if name != "ticket_confirmation"]

    report = refresh_folder(folder, FakeSource(*others, skipped=["ticket_confirmation (en)"]))

    after = {t.name: t for t in load_knowledge(folder).templates}
    assert after["ticket_confirmation"] == before["ticket_confirmation"]
    assert report.gone == []
    assert report.skipped == ["ticket_confirmation (en)"]


def test_refresh_holder_marks_nothing_missing_from_a_list_cut_short(folder):
    holder = KnowledgeHolder(folder)

    outcome = refresh_holder(holder, FakeSource(template(), complete=False))

    assert outcome.ok
    assert outcome.report.gone == []
    assert outcome.report.incomplete
    assert "missing" not in {t.status for t in holder.current.templates}


def test_refresh_folder_starts_a_file_that_isnt_there(folder):
    (folder / "templates.yaml").unlink()

    report = refresh_folder(folder, FakeSource(template()))

    assert [t.name for t in load_knowledge(folder).templates] == ["hello"]
    assert report.added == ["hello (en)"]


def test_refresh_folder_wont_merge_into_a_broken_file(folder):
    (folder / "templates.yaml").write_text("- name: [broken\n")

    with pytest.raises(KnowledgeError) as raised:
        refresh_folder(folder, FakeSource(template()))

    assert raised.value.errors[0].startswith("templates.yaml:")
    assert (folder / "templates.yaml").read_text() == "- name: [broken\n"


def test_refresh_holder_saves_through_the_holder_and_goes_live(folder):
    holder = KnowledgeHolder(folder)
    before = holder.current.version

    outcome = refresh_holder(holder, FakeSource(template()))

    assert outcome.ok, outcome.errors
    assert holder.current.version != before
    assert "hello" in [t.name for t in holder.current.templates]
    assert outcome.report.added == ["hello (en)"]


def test_refresh_holder_reports_a_failed_fetch_and_changes_nothing(folder):
    holder = KnowledgeHolder(folder)
    before = (folder / "templates.yaml").read_bytes()

    outcome = refresh_holder(holder, FakeSource(fails_with="token"))

    assert not outcome.ok
    assert outcome.report is None
    assert "access token" in outcome.errors[0]
    assert (folder / "templates.yaml").read_bytes() == before


def test_the_owners_header_media_link_survives_a_refresh():
    link = "https://example.com/mixer.jpg"
    old = owned(header_format="image", header_media=link)

    merged, report = merge([old], [template(header_format="image")])

    assert merged[0].header_media == link
    assert report.changed == []
    assert yaml.safe_load(to_yaml(merged).decode())[0]["header_media"] == link


def test_a_header_media_link_is_dropped_when_the_header_is_no_longer_media():
    old = owned(header_format="image", header_media="https://example.com/mixer.jpg")

    merged, _ = merge([old], [template(header_format="text", header="Hello")])

    assert merged[0].header_media is None
