"""Content checks for the example knowledge folders until the knowledge loader (BW-5) exists."""

import re
from datetime import datetime
from pathlib import Path

import pytest
import yaml

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
FILES = (
    "settings.yaml",
    "business.md",
    "offerings.yaml",
    "faqs.yaml",
    "policies.md",
    "categories.yaml",
    "templates.yaml",
    "path.yaml",
    "signals.yaml",
    "rules.yaml",
)
URL = re.compile(r"https?://[^\s)>\"']+")


@pytest.fixture(params=["eventco", "shopco"])
def folder(request) -> Path:
    return EXAMPLES / request.param


def load(folder: Path, name: str):
    return yaml.safe_load((folder / name).read_text(encoding="utf-8"))


def test_has_every_knowledge_file(folder):
    assert sorted(p.name for p in folder.iterdir()) == sorted(FILES)


def test_ids_are_unique(folder):
    for name in ("offerings.yaml", "faqs.yaml", "categories.yaml", "signals.yaml"):
        ids = [entry["id"] for entry in load(folder, name)]
        assert len(ids) == len(set(ids)), name


def test_every_link_is_fictional(folder):
    for name in FILES:
        for url in URL.findall((folder / name).read_text(encoding="utf-8")):
            assert re.match(r"https?://([a-z0-9-]+\.)*example\.com/", url), (name, url)


def test_markdown_files_are_split_into_sections(folder):
    for name in ("business.md", "policies.md"):
        assert (folder / name).read_text(encoding="utf-8").startswith("## "), name


def test_eventco_matches_the_ticket():
    folder = EXAMPLES / "eventco"
    settings = load(folder, "settings.yaml")
    assert settings["timezone"] == "Asia/Kolkata"
    assert settings["currency_symbols"] == ["₹", "Rs", "Rs.", "INR"]

    offerings = {o["id"]: o for o in load(folder, "offerings.yaml")}
    assert offerings["ev1"]["status"] == "current"
    assert datetime.fromisoformat(str(offerings["ev1"]["starts_at"])) == datetime(2026, 12, 19, 19)
    assert offerings["ev1"]["price"] == 1500
    assert offerings["ev0"]["status"] == "past"

    # Eight from the ticket, plus call-time with its reply buttons (BW-94).
    assert len(load(folder, "faqs.yaml")) == 9
    sensitive = {c["id"] for c in load(folder, "categories.yaml") if c.get("sensitive")}
    assert sensitive == {"safety", "is_this_for_me", "complaint"}


def test_shopco_products_have_no_dates():
    folder = EXAMPLES / "shopco"
    offerings = load(folder, "offerings.yaml")
    assert all("starts_at" not in o for o in offerings)
    assert all(o["payment_link"] for o in offerings if o["status"] == "current")
    sensitive = {c["id"] for c in load(folder, "categories.yaml") if c.get("sensitive")}
    assert sensitive == {"complaint"}
