"""The Setup page (BW-68): run the setup agent from the dashboard, then approve or reject each
change it proposes. An approved change is saved like any knowledge edit: checked with the files
already live, kept as a version and live at once. Nothing else is written."""

import hashlib
from html import unescape
from pathlib import Path

import pytest
from setup_world import PROPOSAL, StubClient, response, save_proposal, tool_use, unlabelled_folder
from world import World

from wingman_leads.core.live import cursor
from wingman_leads.db.models import KnowledgeVersion, SetupProposal
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import load_templates

WELCOME = "template:event_welcome:en"
PAYMENT = "template:event_payment_link:en"
TICKET = "template:ticket_confirmation:en"
REMINDER = "template:event_reminder:en"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return unlabelled_folder(tmp_path)


def make_world(tmp_path, folder, **kwargs) -> World:
    w = World(tmp_path, holder=KnowledgeHolder(folder), **kwargs)
    w.login()
    return w


def page(world: World, url: str = "/setup") -> str:
    r = world.client.get(url)
    assert r.status_code == 200, r.text
    return unescape(r.text)


def digest(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


def purposes(folder: Path) -> dict[str, str | None]:
    return {t.name: t.purpose for t in load_templates((folder / "templates.yaml").read_bytes())}


def versions(world: World) -> int:
    with world.factory() as session:
        return session.query(KnowledgeVersion).count()


def decide(world, pid, verb, change=None):
    data = {"change": change} if change else {"all": "1"}
    return world.client.post(f"/setup/{pid}/{verb}", data=data)


def test_shows_each_proposed_change_with_its_reason_and_the_missing_templates(tmp_path, folder):
    w = make_world(tmp_path, folder)
    save_proposal(w, folder)

    html = page(w)

    assert "EventCo closes on a call." in html
    for text in (
        "event_welcome",
        "Greets a new lead and names the next evening.",
        "event_payment_link",
        "ticket_confirmation",
        "event_reminder",
        "Conversion path",
        "Guests book after a short call, then pay by link.",
        "Payment link",
        "lead.name",
    ):
        assert text in html, text
    assert html.count('name="change"') == 5
    # The gaps: no thank-you or follow-up template, and the reminder isn't approved yet.
    for text in ("Thank you", "Follow up", "Missing templates", "pending"):
        assert text in html, text
    # The file change, on demand.
    assert "+  purpose: welcome" in html


def test_approving_one_change_writes_only_that_change_as_a_new_version(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    before_version, before_count = w.holder.current.version, versions(w)

    r = decide(w, pid, "approve", WELCOME)

    assert r.status_code == 303
    assert purposes(folder) == {
        "event_welcome": "welcome",
        "event_payment_link": None,
        "ticket_confirmation": None,
        "event_reminder": None,
    }
    welcome = next(
        t
        for t in load_templates((folder / "templates.yaml").read_bytes())
        if t.name == "event_welcome"
    )
    assert [v.source for v in welcome.variables] == ["lead.name", "offering.name", "offering.date"]
    assert not (folder / "path.yaml").exists()
    assert w.holder.current.version != before_version
    assert versions(w) == before_count + 1
    html = page(w)
    assert "Approved" in html
    assert html.count('name="change"') == 4


def test_rejecting_a_change_writes_nothing(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    before, version = digest(folder), w.holder.current.version

    assert decide(w, pid, "reject", PAYMENT).status_code == 303

    assert digest(folder) == before
    assert w.holder.current.version == version
    html = page(w)
    assert "Rejected" in html
    assert html.count('name="change"') == 4


def test_approve_all_applies_every_change_still_open(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    decide(w, pid, "approve", WELCOME)
    decide(w, pid, "reject", REMINDER)

    r = decide(w, pid, "approve")

    assert r.status_code == 303, r.text
    assert purposes(folder) == {
        "event_welcome": "welcome",
        "event_payment_link": "payment_link",
        "ticket_confirmation": "confirmation",
        "event_reminder": None,
    }
    with w.factory() as session:
        after = session.get(SetupProposal, pid).files["path.yaml"]["after"]
    assert (folder / "path.yaml").read_text() == after
    assert w.holder.current.path is not None
    assert 'name="change"' not in page(w)


def test_a_change_that_fails_the_checks_with_those_approved_is_refused(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    before, version = digest(folder), w.holder.current.version

    # The path sends templates whose variables have no source until their changes are approved.
    r = decide(w, pid, "approve", "path")

    assert r.status_code == 422
    html = unescape(r.text)
    assert "Not saved" in html
    assert "has no source in templates.yaml" in html
    assert digest(folder) == before
    assert w.holder.current.version == version
    # Still open: it can be approved once the templates it needs are.
    assert html.count('name="change"') == 5
    for change in (WELCOME, PAYMENT, TICKET):
        decide(w, pid, "approve", change)
    assert decide(w, pid, "approve", "path").status_code == 303
    assert (folder / "path.yaml").exists()


def test_a_proposal_whose_files_changed_since_is_out_of_date_and_cannot_be_approved(
    tmp_path, folder
):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    templates = folder / "templates.yaml"
    templates.write_text(templates.read_text() + "\n# edited by hand\n")
    before = digest(folder)

    html = page(w)
    assert "Out of date" in html

    for args in (("approve", WELCOME), ("approve", None)):
        r = decide(w, pid, *args)
        assert r.status_code == 409
        assert "Out of date" in unescape(r.text)
    assert digest(folder) == before


def test_its_own_approvals_dont_make_a_proposal_out_of_date(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    decide(w, pid, "approve", WELCOME)

    assert "Out of date" not in page(w)
    assert decide(w, pid, "approve", PAYMENT).status_code == 303
    assert purposes(folder)["event_payment_link"] == "payment_link"


def test_an_older_proposal_is_shown_but_only_the_latest_can_be_approved(tmp_path, folder):
    w = make_world(tmp_path, folder)
    old = save_proposal(w, folder)
    save_proposal(w, folder)

    html = page(w)
    assert "Earlier proposals" in html
    assert f"/setup?proposal={old}" in html

    older = page(w, f"/setup?proposal={old}")
    assert 'name="change"' not in older
    assert decide(w, old, "approve", WELCOME).status_code == 409
    assert purposes(folder)["event_welcome"] is None


def test_a_run_that_ended_without_a_proposal_says_why(tmp_path, folder):
    w = make_world(tmp_path, folder)
    save_proposal(w, folder, error="refusal: cyber")

    html = page(w)

    assert "No proposal" in html
    assert "refusal: cyber" in html


def test_without_a_proposal_it_offers_to_run_setup(tmp_path, folder):
    html = page(make_world(tmp_path, folder))

    assert "No proposal yet" in html
    assert 'action="/setup/run"' in html


def test_run_asks_the_agent_in_the_background_and_shows_its_proposal(tmp_path, folder):
    client = StubClient(response(tool_use("record_proposal", PROPOSAL, "t1")))
    w = make_world(tmp_path, folder, claude=client)
    before = digest(folder)

    r = w.client.post("/setup/run")

    assert r.status_code == 303
    w.client.app.state.setup_runner.join(timeout=10)
    html = page(w)
    assert "EventCo closes on a call." in html
    assert html.count('name="change"') == 5
    assert digest(folder) == before  # a run only proposes


def test_while_running_the_page_says_so_and_waits_for_the_result(tmp_path, folder):
    w = make_world(tmp_path, folder)
    runner = w.client.app.state.setup_runner
    runner.running = True
    try:
        html = page(w)
        assert "Wingman is reading your templates and files" in html
        assert 'hx-get="/setup/live?s=' in html
        assert "disabled" in html
    finally:
        runner.running = False


def test_the_page_is_told_when_a_new_proposal_arrives(tmp_path, folder):
    w = make_world(tmp_path, folder)
    html = page(w)
    state = html.split("/setup/live?s=")[1].split('"')[0]
    assert w.client.get(f"/setup/live?s={state}").status_code == 204

    with w.factory() as session:
        seen = cursor(session)
    save_proposal(w, folder)
    with w.factory() as session:
        # The push stream wakes open pages when the cursor moves.
        assert cursor(session) != seen

    r = w.client.get(f"/setup/live?s={state}")
    assert r.status_code == 200
    assert r.headers["HX-Refresh"] == "true"


def test_without_claude_the_run_button_explains_why(tmp_path, folder):
    html = page(make_world(tmp_path, folder))

    assert "DRAFTER" in html or "Claude isn't set up" in html


def test_setup_is_in_the_navigation(tmp_path, folder):
    html = page(make_world(tmp_path, folder), "/overview")

    assert 'href="/setup"' in html


def test_the_setup_page_needs_a_login(tmp_path, folder):
    w = World(tmp_path, holder=KnowledgeHolder(folder))
    pid = save_proposal(w, folder)
    before = digest(folder)

    for r in (
        w.client.get("/setup"),
        w.client.post("/setup/run"),
        w.client.post(f"/setup/{pid}/approve", data={"all": "1"}),
        w.client.post(f"/setup/{pid}/reject", data={"all": "1"}),
    ):
        assert r.status_code in (303, 401), r.status_code
        assert "/login" in r.headers.get("location", "/login")
    assert digest(folder) == before


def test_path_card_lists_the_stages_in_order(tmp_path, folder):
    w = make_world(tmp_path, folder)
    save_proposal(w, folder)

    html = page(w)
    stages = [s["name"] for s in PROPOSAL["path"]["stages"]]
    positions = [html.index(f'<span class="step-name">{name}</span>') for name in stages]
    assert positions == sorted(positions)


def test_approve_all_does_not_overwrite_a_path_edited_while_it_runs(tmp_path, folder):
    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    save = w.holder.save
    edited = "# written by hand while the templates were being saved\n"

    def save_then_edit_path(name, content, opened):
        result = save(name, content, opened)
        if name == "templates.yaml":
            (folder / "path.yaml").write_text(edited)
        return result

    w.holder.save = save_then_edit_path
    r = decide(w, pid, "approve")

    assert r.status_code == 409
    assert (folder / "path.yaml").read_text() == edited
    assert purposes(folder)["event_welcome"] == "welcome"


def test_a_decision_made_from_an_older_copy_keeps_the_others(tmp_path, folder):
    from datetime import UTC, datetime

    from wingman_leads.setup_agent import review

    w = make_world(tmp_path, folder)
    pid = save_proposal(w, folder)
    now = datetime(2026, 12, 22, 11, 0, tzinfo=UTC)
    with w.factory() as first:
        stale = first.get(SetupProposal, pid)
        assert stale.decisions is None
        # Another tab decides meanwhile.
        assert decide(w, pid, "reject", PAYMENT).status_code == 303
        review.reject(first, stale, w.holder, [REMINDER], now)
    with w.factory() as session:
        decisions = session.get(SetupProposal, pid).decisions
    assert decisions[PAYMENT]["state"] == "rejected"
    assert decisions[REMINDER]["state"] == "rejected"
