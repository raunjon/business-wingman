"""The setup agent and template drafts on the messaging API (BW-89): runs, proposals and their
changes, and a template draft's whole life, with the same rows, versions and checks as the Setup
page, and the events `setup.proposal_ready` and `template.status_changed`."""

from pathlib import Path

import httpx
import pytest
from setup_world import PROPOSAL, StubClient, response, save_proposal, tool_use, unlabelled_folder
from sqlalchemy import select
from test_template_drafts_page import BROKEN, GOOD, SHORTER
from test_template_submission import CREATED, REFUSED, Graph, status, templates, webhook
from world import World

from wingman_leads.db.models import (
    ClaudeCall,
    Event,
    KnowledgeVersion,
    SetupProposal,
    TemplateDraft,
)
from wingman_leads.knowledge.holder import KnowledgeHolder

KEY = "wk_test_0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
WELCOME = "template:event_welcome:en"
PAYMENT = "template:event_payment_link:en"
REMINDER = "template:event_reminder:en"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return unlabelled_folder(tmp_path)


def make_world(tmp_path, folder, claude=None, graph: Graph | None = None) -> World:
    w = World(
        tmp_path,
        holder=KnowledgeHolder(folder),
        claude=claude,
        api_key=KEY,
        events=True,
        whatsapp=graph is not None,
        templates_source=graph.source() if graph else None,
    )
    w.login()
    return w


def proposing():
    return StubClient(response(tool_use("record_proposal", PROPOSAL, "t1")))


def drafting(*drafts):
    return StubClient(
        *[response(tool_use("record_draft", d, f"t{i}")) for i, d in enumerate(drafts)]
    )


def call(world, method, url, **kwargs):
    return world.client.request(method, url, headers=AUTH, **kwargs)


def ok(r, status_code=200):
    assert r.status_code == status_code, r.text
    return r.json()


def events(world, type: str) -> list[dict]:
    with world.factory() as session:
        rows = session.scalars(select(Event).where(Event.type == type).order_by(Event.id))
        return [r.payload for r in rows]


def spent(world) -> list[ClaudeCall]:
    with world.factory() as session:
        return list(session.scalars(select(ClaudeCall).order_by(ClaudeCall.id)))


def versions(world) -> list[tuple]:
    with world.factory() as session:
        rows = session.scalars(select(KnowledgeVersion).order_by(KnowledgeVersion.id))
        return [(v.version, v.how, v.changed, v.files) for v in rows]


def proposal_rows(world) -> list[tuple]:
    with world.factory() as session:
        rows = session.scalars(select(SetupProposal).order_by(SetupProposal.id))
        return [
            (r.summary, r.files, r.diffs, r.reasons, r.gaps, r.problems, r.error, r.cost_usd)
            for r in rows
        ]


def run_through_api(world) -> dict:
    started = ok(call(world, "POST", "/api/setup/runs"), 202)
    world.client.app.state.setup_runner.join(timeout=10)
    return ok(call(world, "GET", f"/api/setup/runs/{started['id']}"))


# ---------------------------------------------------------------- runs


def test_an_api_run_makes_the_same_proposal_as_the_page(tmp_path, folder):
    by_page = make_world(tmp_path / "page", folder, proposing())
    other = unlabelled_folder(tmp_path / "other")
    by_api = make_world(tmp_path / "api", other, proposing())
    try:
        assert by_page.client.post("/setup/run").status_code == 303
        by_page.client.app.state.setup_runner.join(timeout=10)

        run = run_through_api(by_api)

        assert run["state"] == "done"
        assert proposal_rows(by_api) == proposal_rows(by_page)
        proposal = run["proposal"]
        assert proposal["latest"] and not proposal["out_of_date"]
        assert proposal["summary"] == "EventCo closes on a call."
        assert [i["id"] for i in proposal["items"]][:2] == [WELCOME, PAYMENT]
        assert proposal["items"][-1]["kind"] == "path"
        assert "thank_you" in {m["purpose"] for m in proposal["missing"]}
        # Its spend is the calling key's; the page's run is Wingman's own.
        assert [c.api_key_id for c in spent(by_api)] == [1]
        assert [c.api_key_id for c in spent(by_page)] == [None]
        [event] = events(by_api, "setup.proposal_ready")
        assert event["lead"] is None
        assert event["data"]["run_id"] == run["id"]
        assert event["data"]["proposal_id"] == proposal["id"]
        assert event["data"]["error"] is None
        assert len(events(by_page, "setup.proposal_ready")) == 1
    finally:
        by_page.engine.dispose()
        by_api.engine.dispose()


def test_a_run_that_fails_before_proposing_says_why_and_is_announced(tmp_path, folder):
    w = make_world(tmp_path, folder, proposing())
    (folder / "faqs.yaml").write_text("- id: x\n")  # broken on disk after the start

    run = run_through_api(w)

    assert run["state"] == "failed"
    assert run["proposal"] is None
    assert "The knowledge doesn't load" in run["failure"]
    [event] = events(w, "setup.proposal_ready")
    assert event["data"]["proposal_id"] is None
    assert event["data"]["error"] == run["failure"]


def test_one_run_at_a_time_and_none_without_claude(tmp_path, folder):
    w = make_world(tmp_path, folder, proposing())
    runner = w.client.app.state.setup_runner
    runner.running = True
    try:
        r = call(w, "POST", "/api/setup/runs")
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "already_running"
    finally:
        runner.running = False

    none = make_world(tmp_path / "none", folder)
    r = call(none, "POST", "/api/setup/runs")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_claude"
    assert call(w, "GET", "/api/setup/runs/nope").status_code == 404


# ---------------------------------------------------------------- deciding


def test_approving_an_item_makes_the_same_version_as_the_page(tmp_path, folder):
    by_page = make_world(tmp_path / "page", folder)
    other = unlabelled_folder(tmp_path / "other")
    by_api = make_world(tmp_path / "api", other)
    try:
        page_pid = save_proposal(by_page, folder)
        pid = save_proposal(by_api, other)
        r = by_page.client.post(f"/setup/{page_pid}/approve", data={"change": WELCOME})
        assert r.status_code == 303

        got = ok(call(by_api, "POST", f"/api/setup/proposals/{pid}/items/{WELCOME}/approve"))

        assert versions(by_api) == versions(by_page)
        assert (other / "templates.yaml").read_bytes() == (folder / "templates.yaml").read_bytes()
        states = {i["id"]: i["state"] for i in got["items"]}
        assert states[WELCOME] == "approved"
        assert states[PAYMENT] == "open"
    finally:
        by_page.engine.dispose()
        by_api.engine.dispose()


def test_reject_and_approve_all(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)

    ok(call(w, "POST", f"/api/setup/proposals/{pid}/items/{REMINDER}/reject"))
    got = ok(call(w, "POST", f"/api/setup/proposals/{pid}/approve-all"))

    states = {i["id"]: i["state"] for i in got["items"]}
    assert states.pop(REMINDER) == "rejected"
    assert set(states.values()) == {"approved"}
    assert (folder / "path.yaml").exists()


def test_a_decided_or_unknown_item_is_refused(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    ok(call(w, "POST", f"/api/setup/proposals/{pid}/items/{WELCOME}/reject"))

    r = call(w, "POST", f"/api/setup/proposals/{pid}/items/{WELCOME}/approve")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "already_decided"
    assert r.json()["error"]["item"]["state"] == "rejected"

    r = call(w, "POST", f"/api/setup/proposals/{pid}/items/template:nope:en/approve")
    assert r.json()["error"]["code"] == "item_not_found"
    r = call(w, "POST", "/api/setup/proposals/999/approve-all")
    assert r.json()["error"]["code"] == "proposal_not_found"


def test_an_out_of_date_proposal_refuses_approvals(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    with (folder / "templates.yaml").open("a") as f:
        f.write("# edited by hand\n")
    before = versions(w)

    assert ok(call(w, "GET", f"/api/setup/proposals/{pid}"))["out_of_date"]
    r = call(w, "POST", f"/api/setup/proposals/{pid}/items/{WELCOME}/approve")

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "out_of_date"
    assert versions(w) == before


def test_only_the_latest_proposal_can_be_decided(tmp_path, folder):
    w = make_world(tmp_path, folder)
    old = save_proposal(w, folder)
    save_proposal(w, folder)

    assert not ok(call(w, "GET", f"/api/setup/proposals/{old}"))["latest"]
    r = call(w, "POST", f"/api/setup/proposals/{old}/items/{WELCOME}/approve")

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_latest"


def test_a_change_that_fails_the_checks_is_422(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    # The proposed path.yaml no longer loads: approving it can't pass the checks.
    with w.factory() as session:
        row = session.get(SetupProposal, pid)
        files = dict(row.files)
        files["path.yaml"] = {**files["path.yaml"], "after": "stages: not a list\n"}
        row.files = files
        session.commit()

    r = call(w, "POST", f"/api/setup/proposals/{pid}/items/path/approve")

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "invalid_knowledge"
    assert r.json()["error"]["problems"]
    assert not (folder / "path.yaml").exists()


# ---------------------------------------------------------------- template drafts


def test_a_template_drafts_whole_life_ends_in_templates_yaml(tmp_path, folder):
    graph = Graph()
    graph.answers.append(httpx.Response(200, json=CREATED))
    w = make_world(tmp_path, folder, drafting(GOOD), graph)
    save_proposal(w, folder)

    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    assert made["draft"]["name"] == "event_thank_you"
    assert made["can_approve"] and made["copy_for_meta"]["name"] == "event_thank_you"
    assert made["last_by"] == "agent"
    assert [c.api_key_id for c in spent(w)] == [1]

    edited = ok(
        call(
            w,
            "PUT",
            f"/api/setup/template-drafts/{made['id']}",
            json={"draft": SHORTER, "revision": made["revision"]},
        )
    )
    assert edited["draft"]["body"] == SHORTER["body"]
    assert edited["last_by"] == "owner" and edited["versions"] == 2

    rev = edited["revision"]
    approved = ok(
        call(w, "POST", f"/api/setup/template-drafts/{made['id']}/approve", json={"revision": rev})
    )
    assert approved["state"] == "approved"
    submitted = ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/submit"))
    assert (submitted["state"], submitted["meta_status"]) == ("submitted", "pending")

    webhook(w, "message_template_status_update", status("APPROVED"))
    webhook(w, "message_template_status_update", status("APPROVED"))  # Meta redelivers

    got = ok(call(w, "GET", f"/api/setup/template-drafts/{made['id']}"))
    assert got["meta_status"] == "approved"
    t = templates(folder)[("event_thank_you", "en")]
    assert (t.purpose, t.status, t.body) == ("thank_you", "approved", SHORTER["body"])
    [event] = events(w, "template.status_changed")
    assert event["lead"] is None
    assert event["data"]["draft_id"] == made["id"]
    assert event["data"]["status"] == "approved"
    assert event["data"]["name"] == "event_thank_you"


def test_regenerate_with_a_note_spends_against_the_key(tmp_path, folder):
    client = drafting(GOOD, SHORTER)
    w = make_world(tmp_path, folder, client)
    save_proposal(w, folder)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)

    again = ok(
        call(
            w,
            "POST",
            f"/api/setup/template-drafts/{made['id']}/regenerate",
            json={"note": "Shorter, please", "revision": made["revision"]},
        )
    )

    assert again["draft"]["body"] == SHORTER["body"]
    assert again["note"] == "Shorter, please"
    assert "Shorter, please" in str(client.calls[-1]["messages"])
    assert [c.api_key_id for c in spent(w)] == [1, 1]


def test_an_old_revision_is_refused_and_nothing_overwritten(tmp_path, folder):
    w = make_world(tmp_path, folder, drafting(GOOD))
    save_proposal(w, folder)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    url = f"/api/setup/template-drafts/{made['id']}"
    ok(call(w, "PUT", url, json={"draft": SHORTER, "revision": made["revision"]}))

    r = call(w, "PUT", url, json={"draft": GOOD, "revision": made["revision"]})

    assert r.status_code == 409
    assert r.json()["error"]["code"] == "changed"
    assert ok(call(w, "GET", url))["draft"]["body"] == SHORTER["body"]
    r = call(w, "POST", f"{url}/approve", json={"revision": made["revision"]})
    assert r.status_code == 409


def test_a_draft_with_problems_cant_be_approved(tmp_path, folder):
    w = make_world(tmp_path, folder, drafting(GOOD))
    save_proposal(w, folder)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    url = f"/api/setup/template-drafts/{made['id']}"
    broken = ok(call(w, "PUT", url, json={"draft": BROKEN}))
    assert broken["problems"] and not broken["can_approve"]

    r = call(w, "POST", f"{url}/approve")

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "has_problems"
    assert r.json()["error"]["problems"]


def test_discard_and_list(tmp_path, folder):
    w = make_world(tmp_path, folder, drafting(GOOD))
    save_proposal(w, folder)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    assert [d["id"] for d in ok(call(w, "GET", "/api/setup/template-drafts"))["drafts"]] == [
        made["id"]
    ]

    gone = ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/discard"))

    assert gone["state"] == "discarded"
    assert ok(call(w, "GET", "/api/setup/template-drafts"))["drafts"] == []
    with w.factory() as session:
        assert session.get(TemplateDraft, made["id"]).state == "discarded"


def test_submit_without_credentials_or_approval_is_refused(tmp_path, folder):
    w = make_world(tmp_path, folder, drafting(GOOD))
    save_proposal(w, folder)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)

    r = call(w, "POST", f"/api/setup/template-drafts/{made['id']}/submit")
    assert r.json()["error"]["code"] == "no_credentials"
    assert call(w, "POST", "/api/setup/template-drafts/check").status_code == 409

    graph = Graph()
    w2 = make_world(tmp_path / "w2", folder, drafting(GOOD), graph)
    made = ok(call(w2, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    r = call(w2, "POST", f"/api/setup/template-drafts/{made['id']}/submit")
    assert r.json()["error"]["code"] == "not_approved"


def test_metas_refusal_is_422_and_marks_nothing(tmp_path, folder):
    graph = Graph()
    graph.answers.append(httpx.Response(400, json=REFUSED))
    w = make_world(tmp_path, folder, drafting(GOOD), graph)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/approve"))

    r = call(w, "POST", f"/api/setup/template-drafts/{made['id']}/submit")

    assert r.status_code == 422
    assert r.json()["error"]["code"] == "meta_refused"
    assert "already English content" in r.json()["error"]["message"]
    assert ok(call(w, "GET", f"/api/setup/template-drafts/{made['id']}"))["state"] == "approved"


def test_check_with_whatsapp_applies_metas_decision(tmp_path, folder):
    graph = Graph()
    graph.answers.append(httpx.Response(200, json=CREATED))
    w = make_world(tmp_path, folder, drafting(GOOD), graph)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/approve"))
    ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/submit"))
    listed = {**made["copy_for_meta"], "id": "594425479261596", "status": "REJECTED"}
    graph.listed = [listed]

    got = ok(call(w, "POST", "/api/setup/template-drafts/check"))

    assert got["decisions"] == [
        {"draft_id": made["id"], "name": "event_thank_you", "status": "rejected", "reason": None}
    ]
    [event] = events(w, "template.status_changed")
    assert event["data"]["status"] == "rejected"


def test_an_unknown_purpose_or_draft(tmp_path, folder):
    w = make_world(tmp_path, folder, drafting(GOOD))
    assert call(w, "POST", "/api/setup/template-drafts", json={"purpose": "x"}).status_code == 422
    r = call(w, "GET", "/api/setup/template-drafts/9")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "draft_not_found"


def test_the_routes_need_a_key(tmp_path, folder):
    w = make_world(tmp_path, folder)
    assert w.client.post("/api/setup/runs").status_code == 401
    assert w.client.get("/api/setup/template-drafts").status_code == 401


class Stopped(Exception):
    """Wingman stopping mid-request."""


def test_a_status_event_lost_to_a_crash_is_sent_on_metas_retry(tmp_path, folder, monkeypatch):
    """The draft's new status is committed before the event: if Wingman stops in between, Meta's
    redelivery (or Check with WhatsApp) must still send it, once."""
    from wingman_leads.setup_agent import submission

    graph = Graph()
    graph.answers.append(httpx.Response(200, json=CREATED))
    w = make_world(tmp_path, folder, drafting(GOOD), graph)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/approve"))
    ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/submit"))

    real = submission._on_file

    def crash(*args, **kwargs):
        real(*args, **kwargs)
        raise Stopped("stopped after the file, before the event")

    monkeypatch.setattr(submission, "_on_file", crash)
    # The webhook answers 500 (Meta delivers it again) with the draft already approved.
    with pytest.raises(AssertionError, match="500"):
        webhook(w, "message_template_status_update", status("APPROVED"))
    monkeypatch.setattr(submission, "_on_file", real)
    assert ok(call(w, "GET", f"/api/setup/template-drafts/{made['id']}"))["meta_status"] == (
        "approved"
    )
    assert events(w, "template.status_changed") == []

    webhook(w, "message_template_status_update", status("APPROVED"))
    webhook(w, "message_template_status_update", status("APPROVED"))

    [event] = events(w, "template.status_changed")
    assert event["data"]["status"] == "approved"


def test_a_submission_is_not_announced_as_metas_decision(tmp_path, folder):
    graph = Graph()
    graph.answers.append(httpx.Response(200, json=CREATED))
    w = make_world(tmp_path, folder, drafting(GOOD), graph)
    made = ok(call(w, "POST", "/api/setup/template-drafts", json={"purpose": "thank_you"}), 201)
    ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/approve"))
    ok(call(w, "POST", f"/api/setup/template-drafts/{made['id']}/submit"))

    webhook(w, "message_template_status_update", status("PENDING"))

    assert events(w, "template.status_changed") == []
