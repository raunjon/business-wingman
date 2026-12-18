import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from wingman_leads import __version__
from wingman_leads.cli import app
from wingman_leads.knowledge.loader import load_knowledge

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Run in an empty folder with no settings, so a developer's .env is never read."""
    monkeypatch.chdir(tmp_path)
    for name in ("KNOWLEDGE_DIR", "DASHBOARD_PASSWORD", "SESSION_SECRET"):
        monkeypatch.delenv(name, raising=False)


def test_version_command_prints_version():
    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0
    assert __version__ in result.output


def test_check_ok():
    folder = EXAMPLES / "eventco"

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 0
    assert result.output.strip() == f"OK {load_knowledge(folder).version}"


def test_check_fails_on_check_problem(tmp_path: Path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    with (folder / "categories.yaml").open("a") as f:
        f.write("- id: other\n  description: Anything else.\n")

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 1
    assert "OK" not in result.output
    assert "other" in result.output and "reserved" in result.output


def test_check_fails_on_load_problems(tmp_path: Path):
    folder = tmp_path / "eventco"
    shutil.copytree(EXAMPLES / "eventco", folder)
    (folder / "faqs.yaml").unlink()
    with (folder / "categories.yaml").open("a") as f:
        f.write("- id: price\n  description: Again.\n")

    result = CliRunner().invoke(app, ["check", str(folder)])

    assert result.exit_code == 1
    assert "2 problems" in result.output
    assert "faqs.yaml" in result.output and "categories.yaml" in result.output


def test_check_defaults_to_knowledge_dir(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_DIR", str(EXAMPLES / "shopco"))

    result = CliRunner().invoke(app, ["check"])

    assert result.exit_code == 0
    assert result.output.startswith("OK ")


def test_check_default_reads_dot_env(tmp_path: Path):
    (tmp_path / ".env").write_text(f"KNOWLEDGE_DIR={EXAMPLES / 'shopco'}\n")

    result = CliRunner().invoke(app, ["check"])

    assert result.exit_code == 0


def test_check_missing_folder():
    result = CliRunner().invoke(app, ["check", "no-such-folder"])

    assert result.exit_code == 1
    assert "no-such-folder" in result.output and "not a folder" in result.output
