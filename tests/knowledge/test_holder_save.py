"""Saving one knowledge file (BW-58): checked first, written only if it passes."""

import os
import shutil
from pathlib import Path

import httpx
import pytest

from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, KnowledgeHolder
from wingman_leads.knowledge.loader import file_version
from wingman_leads.knowledge.offerings_api import OfferingsApi

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
URL = "https://shop.example.com/api/offerings"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


def _opened(folder: Path, name: str) -> tuple[bytes, str]:
    content = (folder / name).read_bytes()
    return content, file_version(content)


def test_a_valid_edit_goes_live_and_is_written(folder: Path):
    holder = KnowledgeHolder(folder)
    before = holder.current.version
    content, opened = _opened(folder, "faqs.yaml")
    edited = content.replace(b"limited street parking", b"Paid parking", 1)

    result = holder.save("faqs.yaml", edited, opened)

    assert result.ok is True and result.errors == []
    assert result.version == holder.current.version != before
    assert "Paid parking" in holder.current.entry("faq:parking").answer
    assert (folder / "faqs.yaml").read_bytes() == edited
    # The write went through a temp file that is gone now.
    assert sorted(os.listdir(folder)) == sorted(os.listdir(EXAMPLES / "eventco"))


def test_a_broken_edit_is_refused_and_nothing_changes(folder: Path):
    holder = KnowledgeHolder(folder)
    live = holder.current
    content, opened = _opened(folder, "offerings.yaml")
    broken = content.replace(b"price: 1500", b"price: fifteen hundred", 1)

    result = holder.save("offerings.yaml", broken, opened)

    assert result.ok is False
    assert any("offerings.yaml" in e and "price" in e for e in result.errors)
    assert result.version == live.version
    assert holder.current is live
    assert (folder / "offerings.yaml").read_bytes() == content


def test_a_save_against_a_file_changed_since_it_was_opened_is_refused(folder: Path):
    holder = KnowledgeHolder(folder)
    content, opened = _opened(folder, "faqs.yaml")
    someone_else = content.replace(b"limited street parking", b"Valet parking", 1)
    (folder / "faqs.yaml").write_bytes(someone_else)
    live = holder.current

    result = holder.save("faqs.yaml", content.replace(b"limited", b"some", 1), opened)

    assert result.ok is False
    assert result.errors == [CHANGED_SINCE_OPENED]
    assert holder.current is live
    assert (folder / "faqs.yaml").read_bytes() == someone_else


def test_an_unknown_file_is_refused(folder: Path):
    holder = KnowledgeHolder(folder)

    result = holder.save("../secrets.yaml", b"x: 1\n", file_version(None))

    assert result.ok is False
    assert not (folder.parent / "secrets.yaml").exists()


def test_a_save_uses_the_live_files_not_a_broken_one_on_disk(folder: Path):
    """Someone's half-finished edit on disk (not yet reloaded) doesn't block a dashboard save."""
    holder = KnowledgeHolder(folder)
    (folder / "categories.yaml").write_text("- id: [unclosed\n")
    content, opened = _opened(folder, "faqs.yaml")

    result = holder.save("faqs.yaml", content.replace(b"limited", b"some", 1), opened)

    assert result.ok is True
    assert holder.current.categories  # still the live categories


def test_a_write_that_fails_leaves_the_live_version(folder: Path):
    holder = KnowledgeHolder(folder)
    live = holder.current
    content, opened = _opened(folder, "faqs.yaml")
    folder.chmod(0o500)
    try:
        result = holder.save("faqs.yaml", content.replace(b"limited", b"some", 1), opened)
    finally:
        folder.chmod(0o700)

    assert result.ok is False
    assert any("could not be written" in e for e in result.errors)
    assert holder.current is live
    assert (folder / "faqs.yaml").read_bytes() == content


def test_read_file_gives_the_text_on_disk_and_its_version(folder: Path):
    holder = KnowledgeHolder(folder)
    (folder / "faqs.yaml").write_text("on disk, not reloaded\n")

    content, version = holder.read_file("faqs.yaml")

    assert content == b"on disk, not reloaded\n"
    assert version == file_version(content)


# ------------------------------------------------------- offerings from an API


@pytest.fixture
def api_folder(folder: Path) -> Path:
    (folder / "offerings.yaml").unlink()
    with (folder / "settings.yaml").open("a") as f:
        f.write(f"offerings_url: {URL}\n")
    return folder


@pytest.fixture
def api(tmp_path: Path) -> OfferingsApi:
    body = (EXAMPLES / "api" / "eventco-offerings.json").read_bytes()
    client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
    )
    return OfferingsApi(client=client, saved_copy=tmp_path / "data" / "offerings.json")


def test_offerings_from_an_api_cannot_be_saved_as_a_file(api_folder: Path, api: OfferingsApi):
    holder = KnowledgeHolder(api_folder, api)
    assert holder.offerings_url == URL

    result = holder.save("offerings.yaml", b"- id: ev1\n", file_version(None))

    assert result.ok is False
    assert any("offerings API" in e or "offerings_url" in e for e in result.errors)
    assert not (api_folder / "offerings.yaml").exists()


def test_saving_settings_fetches_the_offerings(api_folder: Path, api: OfferingsApi):
    holder = KnowledgeHolder(api_folder, api)
    content, opened = _opened(api_folder, "settings.yaml")

    result = holder.save("settings.yaml", content.replace(b"EventCo", b"EventCo Mumbai", 1), opened)

    assert result.ok is True
    assert holder.current.offerings  # fetched again as part of the check


def test_an_edit_on_disk_during_the_offerings_fetch_is_not_overwritten(
    api_folder: Path, api: OfferingsApi, monkeypatch
):
    """The fetch runs between the first version check and the write; check again before it."""
    holder = KnowledgeHolder(api_folder, api)
    content, opened = _opened(api_folder, "settings.yaml")
    someone_else = content.replace(b"EventCo", b"EventCo (edited on disk)", 1)
    real_fetch = api.fetch

    def fetch_while_someone_edits(url):
        (api_folder / "settings.yaml").write_bytes(someone_else)
        return real_fetch(url)

    monkeypatch.setattr(api, "fetch", fetch_while_someone_edits)
    live = holder.current

    result = holder.save("settings.yaml", content.replace(b"EventCo", b"Mine", 1), opened)

    assert result.ok is False
    assert result.errors == [CHANGED_SINCE_OPENED]
    assert holder.current is live
    assert (api_folder / "settings.yaml").read_bytes() == someone_else
    assert not [p for p in api_folder.iterdir() if p.name.endswith(".tmp")]


def test_a_save_keeps_the_files_permissions(folder: Path):
    holder = KnowledgeHolder(folder)
    (folder / "faqs.yaml").chmod(0o640)
    content, opened = _opened(folder, "faqs.yaml")

    assert holder.save("faqs.yaml", content.replace(b"limited", b"some", 1), opened).ok

    assert (folder / "faqs.yaml").stat().st_mode & 0o777 == 0o640


def test_a_new_file_is_readable_by_others(folder: Path):
    """A saved file must stay readable to host-side tools, not get mkstemp's 0600."""
    holder = KnowledgeHolder(folder)
    content, opened = _opened(folder, "policies.md")
    (folder / "policies.md").unlink()

    assert holder.save("policies.md", content, file_version(None)).ok

    assert (folder / "policies.md").stat().st_mode & 0o777 == 0o644


def test_a_save_works_where_os_has_no_fchmod(folder: Path, monkeypatch):
    """Windows on Python 3.12 has no os.fchmod; a save must not depend on it."""
    monkeypatch.delattr(os, "fchmod", raising=False)
    holder = KnowledgeHolder(folder)
    content, opened = _opened(folder, "faqs.yaml")

    assert holder.save("faqs.yaml", content.replace(b"limited", b"some", 1), opened).ok
