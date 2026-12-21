"""Knowledge versions (BW-59): each set of files that goes live is kept, and can be restored."""

import os
import shutil
from pathlib import Path

import httpx
import pytest

from wingman_leads.db.base import Base, make_engine, make_session_factory
from wingman_leads.knowledge.holder import CHANGED_ON_DISK, KnowledgeHolder
from wingman_leads.knowledge.loader import FILES, file_version
from wingman_leads.knowledge.offerings_api import OfferingsApi
from wingman_leads.knowledge.versions import KEEP, VersionLog

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
URL = "https://shop.example.com/api/offerings"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


@pytest.fixture
def log(tmp_path: Path) -> VersionLog:
    engine = make_engine(f"sqlite:///{tmp_path / 'wingman.db'}")
    Base.metadata.create_all(engine)
    return VersionLog(make_session_factory(engine))


@pytest.fixture
def holder(folder: Path, log: VersionLog) -> KnowledgeHolder:
    holder = KnowledgeHolder(folder)
    holder.keep_versions(log)
    return holder


def _edit(holder: KnowledgeHolder, folder: Path, name: str, old: bytes, new: bytes):
    content = (folder / name).read_bytes()
    assert old in content
    return holder.save(name, content.replace(old, new, 1), file_version(content))


def test_the_version_live_at_start_is_kept_once(folder, log, holder):
    rows = log.recent()
    assert [(r.how, r.version) for r in rows] == [("start", holder.current.version)]
    assert rows[0].files == {name: (folder / name).read_text() for name in FILES}

    # A restart with the same files adds nothing.
    KnowledgeHolder(folder).keep_versions(log)
    assert len(log.recent()) == 1


def test_a_save_adds_a_version_naming_the_file_it_changed(folder, log, holder):
    result = _edit(holder, folder, "faqs.yaml", b"limited street parking", b"Paid parking")

    newest = log.recent()[0]
    assert result.ok
    assert (newest.how, newest.version, newest.changed) == ("save", result.version, ["faqs.yaml"])
    assert "Paid parking" in newest.files["faqs.yaml"]


def test_a_refused_save_adds_no_version(folder, log, holder):
    result = _edit(holder, folder, "offerings.yaml", b"price: 1500", b"price: fifteen hundred")

    assert not result.ok
    assert len(log.recent()) == 1


def test_a_reload_of_files_edited_on_disk_adds_a_version(folder, log, holder):
    policies = (folder / "policies.md").read_text()
    (folder / "policies.md").write_text(policies + "\n## Pets\n\nNo pets, please.\n")

    result = holder.reload()

    newest = log.recent()[0]
    assert result.ok
    assert (newest.how, newest.version, newest.changed) == (
        "reload",
        result.version,
        ["policies.md"],
    )


def test_a_reload_with_nothing_changed_adds_nothing(log, holder):
    holder.reload()

    assert len(log.recent()) == 1


def test_restoring_an_older_version_writes_its_files_and_goes_live_as_a_new_version(
    folder, log, holder
):
    first = log.recent()[0]
    _edit(holder, folder, "faqs.yaml", b"limited street parking", b"Paid parking")

    result = holder.restore(first.files)

    assert result.ok and result.errors == []
    assert result.version == holder.current.version == first.version
    assert (folder / "faqs.yaml").read_text() == first.files["faqs.yaml"]
    newest = log.recent()[0]
    assert (newest.how, newest.version, newest.changed) == ("restore", first.version, ["faqs.yaml"])
    assert len(log.recent()) == 3
    # The writes went through temp files that are gone now.
    assert sorted(p.name for p in folder.iterdir()) == sorted(FILES)


def test_a_restore_that_fails_the_check_leaves_the_live_version_alone(folder, log, holder):
    old = dict(log.recent()[0].files)
    old["offerings.yaml"] = old["offerings.yaml"].replace("price: 1500", "price: lots", 1)
    live = holder.current
    on_disk = (folder / "offerings.yaml").read_bytes()

    result = holder.restore(old)

    assert not result.ok
    assert any("offerings.yaml" in e and "price" in e for e in result.errors)
    assert holder.current is live and result.version == live.version
    assert (folder / "offerings.yaml").read_bytes() == on_disk
    assert len(log.recent()) == 1


def test_a_restore_does_not_overwrite_a_file_changed_on_disk_since_it_went_live(
    folder, log, holder
):
    first = log.recent()[0]
    _edit(holder, folder, "faqs.yaml", b"limited street parking", b"Paid parking")
    (folder / "faqs.yaml").write_text("# someone's edit on disk, not reloaded\n")

    result = holder.restore(first.files)

    assert not result.ok and result.errors == [CHANGED_ON_DISK]
    assert (folder / "faqs.yaml").read_text() == "# someone's edit on disk, not reloaded\n"


def test_restoring_the_live_files_changes_nothing(log, holder):
    live = holder.current

    result = holder.restore(log.recent()[0].files)

    assert result.ok and holder.current is live
    assert len(log.recent()) == 1


def test_a_restore_removes_a_file_the_version_did_not_have(folder, log, holder):
    """A version whose offerings came from offerings_url had no offerings.yaml."""
    api_files = dict(log.recent()[0].files)
    del api_files["offerings.yaml"]
    api_files["settings.yaml"] += f"offerings_url: {URL}\n"
    body = (EXAMPLES / "api" / "eventco-offerings.json").read_bytes()
    api = OfferingsApi(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
        )
    )
    holder = KnowledgeHolder(folder, api)
    holder.keep_versions(log)

    result = holder.restore(api_files)

    assert result.ok, result.errors
    assert not (folder / "offerings.yaml").exists()
    assert holder.offerings_url == URL
    newest = log.recent()[0]
    assert "offerings.yaml" not in newest.files
    assert newest.changed == ["settings.yaml", "offerings.yaml"]


def test_only_the_last_versions_are_kept(folder, log, holder):
    path = folder / "policies.md"
    base = path.read_text()
    for n in range(KEEP + 3):
        content = path.read_bytes()
        assert holder.save(
            "policies.md", f"{base}\n## Note {n}\n\nNote {n}.\n".encode(), file_version(content)
        ).ok

    rows = log.recent()
    assert len(rows) == KEEP
    assert "Note 52" in rows[0].files["policies.md"]
    assert "Note 3" in rows[-1].files["policies.md"]


def test_a_draft_s_knowledge_version_can_be_found(folder, log, holder):
    drafted_with = holder.current.version
    _edit(holder, folder, "faqs.yaml", b"limited street parking", b"Paid parking")

    assert [r.version for r in log.recent(version=drafted_with)] == [drafted_with]
    assert log.recent(version="not-a-version") == []


def test_a_version_log_that_fails_does_not_stop_a_save(folder, log, holder, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr(log, "record", broken)

    result = _edit(holder, folder, "faqs.yaml", b"limited street parking", b"Paid parking")

    assert result.ok and "Paid parking" in holder.current.entry("faq:parking").answer


def _fail_writing(monkeypatch, failing: str, *, delete: bool = False):
    """Make renaming a temp file over `failing` (or, with `delete`, removing it) fail once."""
    if delete:
        real_unlink = Path.unlink

        def unlink(self, *args, **kwargs):
            if self.name == failing:
                raise PermissionError(13, "Permission denied")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
        return
    real_replace = os.replace

    def replace(src, dst, *args, **kwargs):
        if Path(dst).name == failing:
            raise PermissionError(13, "Permission denied")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)


def test_a_restore_that_fails_partway_puts_back_the_files_it_already_wrote(
    folder, log, holder, monkeypatch
):
    first = log.recent()[0]
    _edit(holder, folder, "faqs.yaml", b"limited street parking", b"Paid parking")
    policies = (folder / "policies.md").read_bytes()
    assert holder.save(
        "policies.md", policies + b"\n## Pets\n\nNo pets.\n", file_version(policies)
    ).ok
    before = {name: (folder / name).read_bytes() for name in FILES}
    live = holder.current
    # faqs.yaml is renamed into place first; policies.md then fails.
    _fail_writing(monkeypatch, "policies.md")

    result = holder.restore(first.files)

    assert not result.ok
    assert any("could not be written" in e for e in result.errors)
    assert holder.current is live
    assert {name: (folder / name).read_bytes() for name in FILES} == before
    assert sorted(p.name for p in folder.iterdir()) == sorted(FILES)
    assert log.recent()[0].version == live.version


def test_a_restore_whose_delete_fails_puts_back_the_files_it_already_wrote(
    folder, log, holder, monkeypatch
):
    """Back to a version whose offerings came from offerings_url: settings.yaml is written, then
    offerings.yaml can't be removed."""
    api_files = dict(log.recent()[0].files)
    del api_files["offerings.yaml"]
    api_files["settings.yaml"] += f"offerings_url: {URL}\n"
    body = (EXAMPLES / "api" / "eventco-offerings.json").read_bytes()
    api = OfferingsApi(
        client=httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
        )
    )
    holder = KnowledgeHolder(folder, api)
    before = {name: (folder / name).read_bytes() for name in FILES}
    _fail_writing(monkeypatch, "offerings.yaml", delete=True)

    result = holder.restore(api_files)

    assert not result.ok
    assert {name: (folder / name).read_bytes() for name in FILES} == before
    assert holder.offerings_url is None
