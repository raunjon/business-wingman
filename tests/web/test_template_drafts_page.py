"""Template drafts on the Setup page (BW-69): each missing template can be drafted, edited,
regenerated with a note, approved (ready to submit) or thrown away. Every version is kept."""

import json
from html import unescape
from pathlib import Path

import pytest
from setup_world import StubClient, response, save_proposal, tool_use, unlabelled_folder
from world import World

from wingman_leads.db.models import TemplateDraft
from wingman_leads.knowledge.holder import KnowledgeHolder

GOOD = {
    "name": "event_thank_you",
    "language": "en",
    "category": "marketing",
    "category_reason": "It thanks a guest and invites them back.",
    "header": "",
    "body": "Hi {{1}}, thank you for coming to {{2}}! See you at the next one.",
    "footer": "EventCo",
    "buttons": [{"type": "quick_reply", "text": "Next event?", "url": None, "phone_number": None}],
    "variables": [
        {"part": "body", "key": "1", "example": "Asha", "source": "lead.name"},
        {"part": "body", "key": "2", "example": "Saturday Mixer", "source": "offering.name"},
    ],
}
SHORTER = {**GOOD, "body": "Thanks for coming, {{1}}! Loved having you at {{2}} tonight."}
BROKEN = {**GOOD, "body": "{{1}}, thanks for coming to {{2}}"}


def drafted(*drafts):
    return StubClient(
        *[response(tool_use("record_draft", d, f"t{i}")) for i, d in enumerate(drafts)]
    )


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return unlabelled_folder(tmp_path)


def make_world(tmp_path, folder, client) -> World:
    w = World(tmp_path, holder=KnowledgeHolder(folder), claude=client)
    w.login()
    save_proposal(w, folder)
    return w


def page(world, url="/setup") -> str:
    r = world.client.get(url)
    assert r.status_code == 200, r.text
    return unescape(r.text)


def row(world, did=1) -> TemplateDraft:
    with world.factory() as session:
        return session.get(TemplateDraft, did)


def form(draft: dict, **overrides) -> dict:
    data = {k: draft[k] for k in ("name", "language", "category", "category_reason")}
    data |= {k: draft[k] for k in ("header", "body", "footer")}
    data |= {
        "button_type": [b["type"] for b in draft["buttons"]] + ["quick_reply"],
        "button_text": [b["text"] for b in draft["buttons"]] + [""],
        "button_value": [b["url"] or b["phone_number"] or "" for b in draft["buttons"]] + [""],
        "var_part": [v["part"] for v in draft["variables"]],
        "var_key": [v["key"] for v in draft["variables"]],
        "var_example": [v["example"] for v in draft["variables"]],
        "var_source": [v["source"] or "" for v in draft["variables"]],
    }
    data.update(overrides)
    return data


def test_each_gap_can_be_drafted(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    html = page(w)
    assert html.count("Draft it") == 3  # thank you, follow up, and the unapproved reminder

    r = w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    assert r.status_code == 303
    assert r.headers["location"] == "/setup#draft-1"
    saved = row(w)
    assert saved.purpose == "thank_you"
    assert saved.state == "draft"
    assert saved.draft == GOOD
    assert saved.problems == []
    assert [v["by"] for v in saved.history] == ["agent"]
    assert saved.cost_usd and saved.cost_usd > 0
    html = page(w)
    for text in (
        "event_thank_you",
        "Hi {{1}}, thank you for coming to {{2}}!",
        "Next event?",
        "lead.name",
        "Category: marketing.",
        "Meta decides the category",
        "See the draft",
    ):
        assert text in html, text
    assert html.count("Draft it") == 2


def test_a_draft_that_still_breaks_the_rules_shows_why_and_cant_be_approved(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(BROKEN, BROKEN))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    html = page(w)

    assert "Meta would refuse this as it is" in html
    assert "start or end" in html
    r = w.client.post("/setup/drafts/1/approve")
    assert r.status_code == 422
    assert "Fix the problems" in unescape(r.text)
    assert row(w).state == "draft"


def test_an_edit_is_saved_as_the_owners_version(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})
    edit = page(w, "/setup/drafts/1")
    assert "Save my version" in edit and 'value="event_thank_you"' in edit

    r = w.client.post("/setup/drafts/1", data=form(GOOD, body=SHORTER["body"]))

    assert r.status_code == 303
    saved = row(w)
    assert saved.draft["body"] == SHORTER["body"]
    assert [v["by"] for v in saved.history] == ["agent", "owner"]
    assert saved.history[0]["draft"]["body"] == GOOD["body"]  # Wingman's version is kept


def test_an_edit_that_breaks_a_rule_is_saved_with_its_problems(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    body = "Hi {{1}}, thanks for {{2}}, see you at {{3}} again."
    r = w.client.post("/setup/drafts/1", data=form(GOOD, body=body))

    assert r.status_code == 200
    html = unescape(r.text)
    assert "Saved as your version, but Meta would refuse it" in html
    assert "body {{3}}: say where its value comes from" in html
    # The new placeholder gets a row to fill in.
    assert html.count('name="var_key"') == 3
    assert row(w).draft["body"] == body


def test_regenerating_sends_the_note_and_keeps_it(tmp_path, folder):
    client = drafted(GOOD, SHORTER)
    w = make_world(tmp_path, folder, client)
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    r = w.client.post("/setup/drafts/1/regenerate", data={"note": "shorter, mention the venue"})

    assert r.status_code == 303
    turn = client.calls[-1]["messages"][0]["content"]
    assert "shorter, mention the venue" in turn
    assert GOOD["body"] in turn.replace("\\u2019", "'")
    saved = row(w)
    assert saved.note == "shorter, mention the venue"
    assert saved.draft == SHORTER
    assert [(v["by"], v["note"]) for v in saved.history] == [
        ("agent", None),
        ("agent", "shorter, mention the venue"),
    ]
    assert "shorter, mention the venue" in page(w)


def test_approving_marks_it_ready_to_submit_and_it_can_be_copied_out(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    r = w.client.post("/setup/drafts/1/approve")

    assert r.status_code == 303
    assert row(w).state == "approved"
    html = page(w)
    assert "ready to submit" in html
    assert "Copy for Meta" in html
    payload = w.client.get("/setup/drafts/1/meta.json").json()
    assert payload["name"] == "event_thank_you"
    assert payload["category"] == "MARKETING"
    assert payload["components"][0]["example"] == {"body_text": [["Asha", "Saturday Mixer"]]}
    assert json.dumps(payload["components"][0]["text"])[1:-1] in html.replace("&#34;", '"')


def test_editing_an_approved_draft_makes_it_a_draft_again(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})
    w.client.post("/setup/drafts/1/approve")

    w.client.post("/setup/drafts/1", data=form(GOOD, footer="EventCo Mumbai"))

    assert row(w).state == "draft"


def test_throwing_a_draft_away_brings_the_gap_back(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    r = w.client.post("/setup/drafts/1/discard")

    assert r.status_code == 303
    assert row(w).state == "discarded"
    html = page(w)
    assert "event_thank_you" not in html
    assert html.count("Draft it") == 3
    assert w.client.post("/setup/drafts/1/regenerate", data={"note": ""}).status_code == 409


def test_a_refusal_is_shown_and_can_be_retried(tmp_path, folder):
    client = StubClient(
        response(stop_reason="refusal"), response(tool_use("record_draft", GOOD, "t1"))
    )
    w = make_world(tmp_path, folder, client)

    w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    assert row(w).draft is None
    assert "The last drafting gave no draft" in page(w)
    w.client.post("/setup/drafts/1/regenerate", data={"note": ""})
    assert row(w).draft == GOOD
    assert row(w).error is None


def test_drafting_needs_claude(tmp_path, folder):
    w = make_world(tmp_path, folder, None)
    assert w.client.post("/setup/drafts", data={"purpose": "thank_you"}).status_code == 409


def test_draft_pages_need_the_login(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})
    w.client.post("/logout")

    for method, url in [
        ("post", "/setup/drafts"),
        ("get", "/setup/drafts/1"),
        ("post", "/setup/drafts/1"),
        ("post", "/setup/drafts/1/approve"),
        ("post", "/setup/drafts/1/discard"),
        ("get", "/setup/drafts/1/meta.json"),
    ]:
        r = getattr(w.client, method)(url)
        assert r.status_code in (303, 401), (url, r.status_code)


def test_an_open_setup_page_reloads_when_a_draft_changes_elsewhere(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    state = page(w).split("/setup/live?s=")[1].split('"')[0]
    assert w.client.get(f"/setup/live?s={state}").status_code == 204

    w.client.post("/setup/drafts", data={"purpose": "thank_you"})

    assert w.client.get(f"/setup/live?s={state}").headers.get("HX-Refresh") == "true"


def test_drafts_stay_on_the_page_when_the_latest_run_failed(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})
    save_proposal(w, folder, error="refusal: cyber")

    html = page(w)

    assert "No proposal" in html
    assert "event_thank_you" in html and "Regenerate" in html


def test_a_regeneration_overtaken_by_another_change_is_not_saved(tmp_path, folder):
    def discard_meanwhile(**kwargs):
        with w.factory() as session:
            row = session.get(TemplateDraft, 1)
            row.state, row.revision = "discarded", row.revision + 1
            session.commit()
        return response(tool_use("record_draft", SHORTER, "t9"))

    client = drafted(GOOD)
    w = make_world(tmp_path, folder, client)
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})
    client.beta.messages.create = discard_meanwhile

    r = w.client.post("/setup/drafts/1/regenerate", data={"note": "shorter"})

    assert r.status_code == 409
    saved = row(w)
    assert saved.state == "discarded"
    assert saved.draft == GOOD
    assert len(saved.history) == 1


def test_an_edit_from_an_older_copy_is_not_saved(tmp_path, folder):
    w = make_world(tmp_path, folder, drafted(GOOD, SHORTER))
    w.client.post("/setup/drafts", data={"purpose": "thank_you"})
    edit = page(w, "/setup/drafts/1")
    revision = edit.split('name="revision" value="')[1].split('"')[0]
    w.client.post("/setup/drafts/1/regenerate", data={"note": "shorter"})

    r = w.client.post("/setup/drafts/1", data=form(GOOD, footer="Old tab", revision=revision))

    assert r.status_code == 409
    assert "changed since you opened it" in unescape(r.text)
    assert row(w).draft == SHORTER
