import shutil
import threading
from pathlib import Path

import pytest

from wingman_leads.knowledge import holder as holder_module
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.models import KnowledgeError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copy = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", copy)
    return copy


def _edit_faq_answer(folder: Path) -> None:
    path = folder / "faqs.yaml"
    path.write_text(path.read_text().replace("limited street parking", "Paid parking", 1))


def test_loads_on_start(folder: Path):
    holder = KnowledgeHolder(folder)

    assert len(holder.current.faqs) == 9


def test_refuses_to_start_with_bad_knowledge(folder: Path):
    (folder / "offerings.yaml").write_text("- id: [unclosed\n")

    with pytest.raises(KnowledgeError) as exc:
        KnowledgeHolder(folder)

    assert any("offerings.yaml" in e for e in exc.value.errors)


def test_refuses_to_start_when_checks_fail(folder: Path):
    with (folder / "categories.yaml").open("a") as f:
        f.write("- id: other\n  description: x\n")

    with pytest.raises(KnowledgeError) as exc:
        KnowledgeHolder(folder)

    assert any("reserved" in e for e in exc.value.errors)


def test_reload_picks_up_changes(folder: Path):
    holder = KnowledgeHolder(folder)
    before = holder.current.version
    _edit_faq_answer(folder)

    result = holder.reload()

    assert result.ok is True
    assert result.errors == []
    assert result.version == holder.current.version != before
    assert "Paid parking" in holder.current.entry("faq:parking").answer


def test_reload_with_no_changes_keeps_version(folder: Path):
    holder = KnowledgeHolder(folder)

    result = holder.reload()

    assert result.ok is True and result.version == holder.current.version


@pytest.mark.parametrize(
    "breakage",
    ["invalid_yaml", "duplicate_faq_id", "reserved_category", "missing_file"],
)
def test_reload_keeps_previous_on_error(folder: Path, breakage: str):
    """Review Focus 3: a broken edit is rejected and the last good version stays live."""
    holder = KnowledgeHolder(folder)
    previous = holder.current
    if breakage == "invalid_yaml":
        (folder / "offerings.yaml").write_text("- id: ev1\n  name: [unclosed\n")
    elif breakage == "duplicate_faq_id":
        with (folder / "faqs.yaml").open("a") as f:
            f.write("\n- id: parking\n  question: Again?\n  answer: Again.\n")
    elif breakage == "reserved_category":
        with (folder / "categories.yaml").open("a") as f:
            f.write("- id: other\n  description: x\n")
    else:
        (folder / "policies.md").unlink()

    result = holder.reload()

    assert result.ok is False
    assert result.errors
    assert result.version == previous.version
    assert holder.current is previous


def test_reload_recovers_after_fix(folder: Path):
    holder = KnowledgeHolder(folder)
    good = (folder / "offerings.yaml").read_text()
    (folder / "offerings.yaml").write_text("- id: [unclosed\n")
    assert holder.reload().ok is False

    (folder / "offerings.yaml").write_text(good)
    _edit_faq_answer(folder)

    assert holder.reload().ok is True
    assert "Paid parking" in holder.current.entry("faq:parking").answer


def test_snapshot_taken_before_reload_is_unchanged(folder: Path):
    """A draft that grabbed the knowledge keeps one consistent version for its whole run."""
    holder = KnowledgeHolder(folder)
    snapshot = holder.current
    answer_before = snapshot.entry("faq:parking").answer
    _edit_faq_answer(folder)

    holder.reload()

    assert snapshot.entry("faq:parking").answer == answer_before
    assert holder.current is not snapshot


def test_readers_are_not_blocked_by_a_slow_reload(folder: Path, monkeypatch):
    holder = KnowledgeHolder(folder)
    previous = holder.current
    loading = threading.Event()
    release = threading.Event()
    real_build = holder_module.build_knowledge

    def slow_build(files, offerings_json, **kwargs):
        loading.set()
        assert release.wait(5)
        return real_build(files, offerings_json, **kwargs)

    monkeypatch.setattr(holder_module, "build_knowledge", slow_build)
    _edit_faq_answer(folder)
    reloader = threading.Thread(target=holder.reload)
    reloader.start()
    try:
        assert loading.wait(5)
        assert holder.current is previous  # served immediately while reload is in flight
    finally:
        release.set()
        reloader.join(5)

    assert holder.current is not previous


def test_concurrent_reloads_end_on_the_latest_files(folder: Path):
    holder = KnowledgeHolder(folder)
    _edit_faq_answer(folder)
    errors: list[BaseException] = []

    def reload_many():
        try:
            for _ in range(10):
                assert holder.reload().ok
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=reload_many) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert errors == []
    assert "Paid parking" in holder.current.entry("faq:parking").answer
