"""Editing the knowledge YAML files through forms (BW-60)."""

import html
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode

import pytest
from world import EVENTCO, World

from wingman_leads.knowledge import forms
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import file_version, load_knowledge


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "knowledge"
    shutil.copytree(EVENTCO, copy)
    return copy


@pytest.fixture
def world(tmp_path: Path, folder: Path) -> World:
    w = World(tmp_path, holder=KnowledgeHolder(folder))
    w.login()
    return w


class _Fields(HTMLParser):
    """The fields a browser would post from the page's form (without any submit button)."""

    def __init__(self):
        super().__init__()
        self.fields: list[tuple[str, str]] = []
        self.inside = False
        self._open: tuple[str, str] | None = None  # (tag, name) of a textarea or select
        self._text = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and (a.get("action") or "").startswith("/knowledge/form"):
            self.inside = True
        if not self.inside:
            return
        name = a.get("name")
        if tag == "input" and name and a.get("type") != "submit":
            if a.get("type") == "checkbox":
                if "checked" in a:
                    self.fields.append((name, "on"))
            else:
                self.fields.append((name, a.get("value") or ""))
        elif tag in ("textarea", "select") and name:
            self._open, self._text = (tag, name), ""
        elif tag == "option" and self._open and "selected" in a:
            self._text = a.get("value") or ""

    def handle_data(self, data):
        if self._open and self._open[0] == "textarea":
            self._text += data

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False
        if self._open and tag == self._open[0]:
            self.fields.append((self._open[1], self._text))
            self._open = None


def _form(page: str) -> list[tuple[str, str]]:
    parser = _Fields()
    parser.feed(page)
    assert parser.fields, "no form on the page"
    return parser.fields


def _set(fields: list[tuple[str, str]], name: str, value: str) -> list[tuple[str, str]]:
    out = [(k, v) for k, v in fields if k != name]
    return out + [(name, value)]


def _post(world: World, file: str, fields: list[tuple[str, str]], action: str = "save"):
    return world.client.post(
        f"/knowledge/form?file={file}",
        content=urlencode(fields + [("action", action)]),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


@pytest.mark.parametrize("file", sorted(forms.SPECS))
def test_each_form_saves_unchanged_values_that_load_back_the_same(world, folder, file):
    before = load_knowledge(folder)
    original = (folder / file).read_text()
    page = world.client.get(f"/knowledge/form?file={file}")
    assert page.status_code == 200

    saved = _post(world, file, _form(page.text))

    assert saved.status_code == 303, saved.text
    after = load_knowledge(folder)
    assert after.model_dump(exclude={"version"}) == before.model_dump(exclude={"version"})
    # Saved without changes, the file is as it was: comments, quotes and blank lines included.
    assert (folder / file).read_text() == original


def test_an_edited_offering_is_saved_and_goes_live(world, folder):
    fields = _form(world.client.get("/knowledge/form?file=offerings.yaml").text)
    fields = _set(fields, "f-0-price", "1750")
    fields = _set(fields, "f-0-location", "New place, Bandra")

    saved = _post(world, "offerings.yaml", fields)

    assert saved.status_code == 303
    live = world.holder.current.entry("offering:ev1")
    assert str(live.price) == "1750" and live.location == "New place, Bandra"
    text = (folder / "offerings.yaml").read_text()
    assert "# Sat 19 Dec 2026, 7 PM Mumbai time" in text
    assert "# Everything EventCo sells." in text


def test_add_remove_and_reorder_change_the_form_and_save_in_that_order(world, folder):
    fields = _form(world.client.get("/knowledge/form?file=faqs.yaml").text)
    page = _post(world, "faqs.yaml", fields, action="add")
    assert page.status_code == 200
    assert 'value="faq-10"' in page.text  # a suggested, editable id

    fields = _form(page.text)
    fields = _set(fields, "f-9-id", "refunds")
    fields = _set(fields, "f-9-question", "Can I get a refund?")
    fields = _set(fields, "f-9-answer", "Up to 48 hours before the event.")
    fields = _form(_post(world, "faqs.yaml", fields, action="remove-0").text)
    fields = _form(_post(world, "faqs.yaml", fields, action="up-8").text)

    assert _post(world, "faqs.yaml", fields).status_code == 303
    faqs = world.holder.current.faqs
    ids = [f.id for f in faqs]
    assert ids[0] == "coming-alone" and "what-happens" not in ids
    assert ids[-2:] == ["refunds", "call-time"]
    # The form doesn't show reply buttons (BW-94), and a save keeps them.
    assert faqs[-1].buttons == ["11 AM – 3 PM", "3 – 6 PM", "6 – 9 PM"]


def test_add_does_not_save(world, folder):
    before = (folder / "faqs.yaml").read_bytes()
    fields = _form(world.client.get("/knowledge/form?file=faqs.yaml").text)
    _post(world, "faqs.yaml", fields, action="add")
    assert (folder / "faqs.yaml").read_bytes() == before


def test_a_bad_field_is_shown_next_to_the_field_and_nothing_is_saved(world, folder):
    before = (folder / "offerings.yaml").read_bytes()
    fields = _form(world.client.get("/knowledge/form?file=offerings.yaml").text)
    fields = _set(fields, "f-0-price", "lots")

    page = _post(world, "offerings.yaml", fields)

    assert page.status_code == 422
    field = re.search(r'id="f0-price".*?</div>', page.text, re.S).group(0)
    assert 'aria-invalid="true"' in field
    assert 'class="field-error" id="f0-price-err">Should be a number' in field
    assert (folder / "offerings.yaml").read_bytes() == before


def test_a_bad_timezone_is_shown_next_to_its_field(world):
    fields = _form(world.client.get("/knowledge/form?file=settings.yaml").text)
    page = _post(world, "settings.yaml", _set(fields, "f-0-timezone", "Mars/Olympus"))
    assert page.status_code == 422
    field = re.search(r'id="f0-timezone".*?</div>', page.text, re.S).group(0)
    assert "not a known timezone" in field


def test_an_existing_id_cannot_be_renamed(world, folder):
    page = world.client.get("/knowledge/form?file=offerings.yaml").text
    assert re.search(r'name="f-0-id" value="ev1"[^>]*readonly', page)

    fields = _set(_form(page), "f-0-id", "renamed")
    result = _post(world, "offerings.yaml", fields)

    assert result.status_code == 422
    assert "drafts cite" in result.text
    assert world.holder.current.entry("offering:ev1") is not None
    assert "renamed" not in (folder / "offerings.yaml").read_text()


def test_settings_keeps_the_fields_the_form_does_not_show(world, folder):
    fields = _form(world.client.get("/knowledge/form?file=settings.yaml").text)
    renamed = _set(fields, "f-0-name", "EventCo Mumbai")
    assert _post(world, "settings.yaml", renamed).status_code == 303
    s = world.holder.current.settings
    assert s.name == "EventCo Mumbai"
    assert s.currency_symbols == ["₹", "Rs", "Rs.", "INR"] and s.priority.slow_minutes == 60


def test_a_category_checkbox_saves(world):
    fields = _form(world.client.get("/knowledge/form?file=categories.yaml").text)
    assert ("f-0-sensitive", "on") not in fields
    _post(world, "categories.yaml", fields + [("f-0-sensitive", "on")])
    assert world.holder.current.category("date_venue").sensitive is True
    page = world.client.get("/knowledge/form?file=categories.yaml").text
    fields = [f for f in _form(page) if f[0] != "f-5-sensitive"]
    _post(world, "categories.yaml", fields)
    assert world.holder.current.category("safety").sensitive is False


def test_a_file_changed_since_opened_is_not_overwritten(world, folder):
    fields = _form(world.client.get("/knowledge/form?file=faqs.yaml").text)
    (folder / "faqs.yaml").write_text((folder / "faqs.yaml").read_text() + "\n# someone else\n")
    result = _post(world, "faqs.yaml", fields)
    assert result.status_code == 409
    assert "# someone else" in (folder / "faqs.yaml").read_text()


def test_a_save_that_breaks_the_folder_is_refused_like_the_text_editor(world, folder):
    # Valid on its own, but the folder check refuses offerings.yaml next to an offerings_url.
    (folder / "offerings.yaml").write_text((folder / "offerings.yaml").read_text())
    fields = _form(world.client.get("/knowledge/form?file=settings.yaml").text)
    fields = _set(fields, "f-0-offerings_url", "https://shop.example.com/api/offerings")
    result = _post(world, "settings.yaml", fields)
    assert result.status_code == 422
    assert "Not saved" in result.text
    assert world.holder.current.settings.offerings_url is None


def test_markdown_files_stay_in_the_text_editor_and_every_form_links_to_text(world):
    page = world.client.get("/knowledge/form?file=faqs.yaml").text
    assert 'href="/knowledge/edit?file=business.md"' in page
    assert 'href="/knowledge/edit?file=faqs.yaml">Edit as text' in page
    assert world.client.get("/knowledge/form?file=business.md").status_code == 404
    text = world.client.get("/knowledge/edit?file=faqs.yaml").text
    assert 'href="/knowledge/form?file=faqs.yaml">Edit as form' in text


def test_a_file_that_is_not_yaml_points_to_the_text_editor(world, folder):
    (folder / "faqs.yaml").write_text("- id: [unclosed\n")
    page = world.client.get("/knowledge/form?file=faqs.yaml").text
    assert "can't be shown as a form" in page


def test_the_save_carries_the_files_opened_version(world, folder):
    page = world.client.get("/knowledge/form?file=faqs.yaml").text
    assert f'name="opened" value="{file_version((folder / "faqs.yaml").read_bytes())}"' in page


def test_a_sensitive_value_the_loader_accepts_shows_ticked_and_survives_a_save(world, folder):
    path = folder / "categories.yaml"
    path.write_text(path.read_text().replace("sensitive: true", 'sensitive: "yes"', 1))
    world.holder.reload()
    assert world.holder.current.category("safety").sensitive is True

    fields = _form(world.client.get("/knowledge/form?file=categories.yaml").text)
    assert ("f-5-sensitive", "on") in fields
    assert _post(world, "categories.yaml", fields).status_code == 303

    assert world.holder.current.category("safety").sensitive is True
    assert 'sensitive: "yes"' in path.read_text()


def test_a_time_with_an_offset_is_shown_and_edited_in_the_business_time_zone(world, folder):
    path = folder / "offerings.yaml"
    # 13:30Z is 19:00 in Asia/Kolkata.
    path.write_text(path.read_text().replace("2026-12-19T19:00", "2026-12-19T13:30:00Z", 1))
    world.holder.reload()

    fields = _form(world.client.get("/knowledge/form?file=offerings.yaml").text)
    assert ("f-0-starts_at", "2026-12-19T19:00") in fields
    # Unchanged, the original timestamp stays as written.
    assert _post(world, "offerings.yaml", fields).status_code == 303
    assert "2026-12-19T13:30:00Z" in path.read_text()

    fields = _form(world.client.get("/knowledge/form?file=offerings.yaml").text)
    assert (
        _post(
            world, "offerings.yaml", _set(fields, "f-0-starts_at", "2026-12-19T19:30")
        ).status_code
        == 303
    )
    zone = world.holder.current.settings.zone
    starts = world.holder.current.entry("offering:ev1").starts_at.astimezone(zone)
    assert (starts.hour, starts.minute) == (19, 30)


def test_the_offerings_url_field_allows_http_for_localhost_like_the_model(world):
    page = world.client.get("/knowledge/form?file=settings.yaml").text
    field = re.search(r'<input id="f0-offerings_url"[^>]*>', page).group(0)
    pattern = html.unescape(re.search(r'pattern="([^"]*)"', field).group(1))
    for ok in (
        "https://shop.example.com/x",
        "http://localhost:8080/offerings",
        "http://127.0.0.1/x",
    ):
        assert re.fullmatch(pattern, ok)
    for bad in ("http://shop.example.com/x", "http://localhost.evil.com/x"):
        assert not re.fullmatch(pattern, bad)
    # Payment links stay https only.
    offerings = world.client.get("/knowledge/form?file=offerings.yaml").text
    link = re.search(r'<input id="f0-payment_link"[^>]*>', offerings).group(0)
    assert 'pattern="https://.+"' in link


@pytest.mark.parametrize("answer", ["Yes", "No", "1500", "null", "on"])
def test_an_answer_yaml_would_read_as_another_type_is_saved_as_text(world, folder, answer):
    fields = _form(world.client.get("/knowledge/form?file=faqs.yaml").text)
    fields = _form(_post(world, "faqs.yaml", fields, action="add").text)
    fields = _set(fields, "f-9-question", "Is it on?")
    fields = _set(fields, "f-9-answer", answer)

    assert _post(world, "faqs.yaml", fields).status_code == 303
    assert world.holder.current.faqs[-1].answer == answer


def test_a_multi_line_answer_round_trips(world):
    fields = _form(world.client.get("/knowledge/form?file=faqs.yaml").text)
    text = "First line.\nSecond: with a colon."
    assert _post(world, "faqs.yaml", _set(fields, "f-0-answer", text)).status_code == 303
    assert world.holder.current.faqs[0].answer == text


def test_a_form_opened_before_an_entry_was_removed_gets_the_conflict_not_id_errors(world, folder):
    fields = _form(world.client.get("/knowledge/form?file=faqs.yaml").text)
    path = folder / "faqs.yaml"
    # Someone else removes the first entry: every row's position now points at the next one.
    entries = path.read_text().split("\n\n")
    path.write_text("\n\n".join(entries[1:]))

    result = _post(world, "faqs.yaml", fields)

    assert result.status_code == 409
    assert "can&#39;t be changed" not in result.text and "can't be changed" not in result.text
    assert 'href="/knowledge/form?file=faqs.yaml">Open the latest' in result.text


@pytest.mark.parametrize("price", ["9007199254740993", "1499.99", "0.1"])
def test_a_price_is_saved_exactly(world, folder, price):
    fields = _form(world.client.get("/knowledge/form?file=offerings.yaml").text)
    assert _post(world, "offerings.yaml", _set(fields, "f-0-price", price)).status_code == 303
    assert f"price: {price}\n" in (folder / "offerings.yaml").read_text()


def test_an_exact_quoted_price_is_kept_when_the_form_is_saved_unchanged(world, folder):
    path = folder / "offerings.yaml"
    path.write_text(path.read_text().replace("price: 1500", 'price: "9007199254740993"', 1))
    world.holder.reload()
    fields = _form(world.client.get("/knowledge/form?file=offerings.yaml").text)
    assert _post(world, "offerings.yaml", fields).status_code == 303
    assert 'price: "9007199254740993"' in path.read_text()
    assert str(world.holder.current.entry("offering:ev1").price) == "9007199254740993"
