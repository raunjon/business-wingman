import json
from datetime import date
from pathlib import Path

LEDGER = Path(__file__).resolve().parent.parent / "docs" / "decisions.jsonl"


def test_decision_ledger_entries_are_well_formed():
    entries = [json.loads(line) for line in LEDGER.read_text().splitlines() if line.strip()]

    assert entries, "the ledger is seeded with the design decisions"
    assert [e["id"] for e in entries] == list(range(1, len(entries) + 1))
    for entry in entries:
        assert set(entry) == {"id", "date", "decision", "why", "origin"}
        date.fromisoformat(entry["date"])
        assert entry["decision"].strip() and entry["why"].strip()
        assert entry["origin"] in {"builder", "owner"}
