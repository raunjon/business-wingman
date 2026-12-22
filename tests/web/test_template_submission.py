"""Submitting approved template drafts to WhatsApp and following Meta's review (BW-70), with
recorded Graph API responses and webhook payloads."""

import hashlib
import hmac
import json
from html import unescape
from pathlib import Path

import httpx
import pytest
from setup_world import StubClient, response, save_proposal, tool_use, unlabelled_folder
from test_template_drafts_page import GOOD
from world import WHATSAPP_APP_SECRET, World

from wingman_leads.channels.whatsapp_templates import MetaTemplates
from wingman_leads.db.models import TemplateDraft
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import load_templates

META_ID = "594425479261596"
CREATED = {"id": META_ID, "status": "PENDING", "category": "MARKETING"}
REFUSED = {
    "error": {
        "message": "Invalid parameter",
        "code": 100,
        "error_subcode": 2388024,
        "error_user_title": "Content in this language already exists",
        "error_user_msg": "There is already English content for this template.",
    }
}


class Graph:
    """Meta's Graph API for the templates, answering with recorded responses."""

    def __init__(self):
        self.answers: list[httpx.Response] = []
        self.requests: list[httpx.Request] = []
        self.listed: list[dict] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": self.listed})
        return self.answers.pop(0)

    def source(self) -> MetaTemplates:
        client = httpx.Client(transport=httpx.MockTransport(self.handle))
        return MetaTemplates("EAAG-test-token", "102290129340398", version="v23.0", client=client)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return unlabelled_folder(tmp_path)


def make_world(tmp_path, folder, graph: Graph | None) -> World:
    claude = StubClient(*[response(tool_use("record_draft", GOOD, f"t{i}")) for i in range(3)])
    w = World(
        tmp_path,
        holder=KnowledgeHolder(folder),
        claude=claude,
        whatsapp=True,
        templates_source=graph.source() if graph else None,
    )
    w.login()
    save_proposal(w, folder)
    return w


def approved_draft(w: World) -> None:
    assert w.client.post("/setup/drafts", data={"purpose": "thank_you"}).status_code == 303
    assert w.client.post("/setup/drafts/1/approve").status_code == 303


def row(w: World) -> TemplateDraft:
    with w.factory() as session:
        return session.get(TemplateDraft, 1)


def page(w: World, url="/setup") -> str:
    r = w.client.get(url)
    assert r.status_code == 200, r.text
    return unescape(r.text)


def webhook(w: World, field: str, value: dict):
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "102290129340398",
                    "time": 1766400000,
                    "changes": [{"field": field, "value": value}],
                }
            ],
        }
    ).encode()
    sig = "sha256=" + hmac.new(WHATSAPP_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    r = w.client.post(
        "/webhooks/whatsapp",
        content=body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig},
    )
    assert r.status_code == 200, r.text
    return r


def status(event: str, **extra) -> dict:
    return {
        "event": event,
        "message_template_id": int(META_ID),
        "message_template_name": "event_thank_you",
        "message_template_language": "en",
        "reason": extra.pop("reason", "NONE"),
        **extra,
    }


def submitted(tmp_path, folder) -> tuple[World, Graph]:
    graph = Graph()
    graph.answers.append(httpx.Response(200, json=CREATED))
    w = make_world(tmp_path, folder, graph)
    approved_draft(w)
    assert w.client.post("/setup/drafts/1/submit").status_code == 303
    return w, graph


def templates(folder: Path) -> dict:
    return {
        (t.name, t.language): t for t in load_templates((folder / "templates.yaml").read_bytes())
    }


def test_submitting_creates_the_template_and_keeps_metas_id(tmp_path, folder):
    w, graph = submitted(tmp_path, folder)

    request = graph.requests[-1]
    assert request.url.path.endswith("/102290129340398/message_templates")
    sent = json.loads(request.content)
    assert sent["name"] == "event_thank_you"
    assert sent["components"][0]["example"] == {"body_text": [["Asha", "Saturday Mixer"]]}
    saved = row(w)
    assert (saved.state, saved.meta_id, saved.meta_status) == ("submitted", META_ID, "pending")
    html = page(w)
    assert "in review at WhatsApp" in html
    assert "Check with WhatsApp" in html
    assert "Submit to WhatsApp" not in html


def test_a_refused_submission_shows_metas_reason_and_marks_nothing(tmp_path, folder):
    graph = Graph()
    graph.answers.append(httpx.Response(400, json=REFUSED))
    w = make_world(tmp_path, folder, graph)
    approved_draft(w)

    r = w.client.post("/setup/drafts/1/submit")

    assert r.status_code == 422
    assert "There is already English content for this template." in unescape(r.text)
    saved = row(w)
    assert (saved.state, saved.meta_id, saved.meta_status) == ("approved", None, None)


def test_without_credentials_there_is_no_submit_button(tmp_path, folder):
    w = make_world(tmp_path, folder, None)
    approved_draft(w)

    html = page(w)

    assert "Submit to WhatsApp" not in html
    assert "Copy for Meta" in html and "your own system" in html
    assert w.client.post("/setup/drafts/1/submit").status_code == 422
    assert row(w).state == "approved"


def test_approval_adds_the_template_to_templates_yaml_with_its_purpose(tmp_path, folder):
    w, _ = submitted(tmp_path, folder)

    webhook(w, "message_template_status_update", status("APPROVED"))

    saved = row(w)
    assert saved.meta_status == "approved"
    assert saved.added_version == w.holder.current.version
    t = templates(folder)[("event_thank_you", "en")]
    assert (t.status, t.purpose, t.meta_id) == ("approved", "thank_you", META_ID)
    assert {v.key: v.source for v in t.variables} == {"1": "lead.name", "2": "offering.name"}
    assert "approved by WhatsApp" in page(w)
    assert "event_thank_you" in page(w, "/knowledge/templates")
    title, body, url = w.notifier.sent[-1]
    assert "approved event_thank_you" in body and url.endswith("/setup#draft-1")


def test_a_rejection_shows_the_reason_and_can_be_edited_and_resubmitted(tmp_path, folder):
    w, graph = submitted(tmp_path, folder)

    webhook(
        w,
        "message_template_status_update",
        status(
            "REJECTED",
            reason="INVALID_FORMAT",
            other_info={"title": "Invalid format", "description": "Too many variables."},
        ),
    )

    saved = row(w)
    assert (saved.meta_status, saved.meta_reason) == (
        "rejected",
        "Invalid format: Too many variables.",
    )
    assert "Invalid format: Too many variables." in page(w)
    assert "Invalid format: Too many variables." in page(w, "/setup/drafts/1")
    assert "rejected event_thank_you" in w.notifier.sent[-1][1]
    assert ("event_thank_you", "en") not in templates(folder)

    edit = page(w, "/setup/drafts/1")
    revision = edit.split('name="revision" value="')[1].split('"')[0]
    form = {
        "revision": revision,
        "name": "event_thank_you",
        "language": "en",
        "category": "marketing",
        "category_reason": "r",
        "header": "",
        "body": "Hi {{1}}, thanks for coming!",
        "footer": "",
        "button_type": ["quick_reply"],
        "button_text": [""],
        "button_value": [""],
        "var_part": ["body"],
        "var_key": ["1"],
        "var_example": ["Asha"],
        "var_source": ["lead.name"],
    }
    assert w.client.post("/setup/drafts/1", data=form).status_code == 303
    assert w.client.post("/setup/drafts/1/approve").status_code == 303
    graph.answers.append(httpx.Response(200, json={"success": True}))
    assert w.client.post("/setup/drafts/1/submit").status_code == 303

    assert graph.requests[-1].url.path == f"/v23.0/{META_ID}"
    saved = row(w)
    assert (saved.state, saved.meta_status, saved.meta_reason) == ("submitted", "pending", None)


def test_paused_and_recategorised_update_the_draft(tmp_path, folder):
    w, _ = submitted(tmp_path, folder)
    webhook(w, "message_template_status_update", status("APPROVED"))

    webhook(
        w,
        "template_category_update",
        {
            "message_template_id": int(META_ID),
            "message_template_name": "event_thank_you",
            "message_template_language": "en",
            "previous_category": "MARKETING",
            "new_category": "UTILITY",
        },
    )
    webhook(
        w,
        "message_template_status_update",
        status("PAUSED", other_info={"title": "Paused", "description": "Low quality."}),
    )

    saved = row(w)
    assert saved.meta_category == "utility"
    assert saved.meta_status == "paused"
    t = templates(folder)[("event_thank_you", "en")]
    assert (t.status, t.category) == ("paused", "utility")
    html = page(w)
    assert "Meta changed the category from marketing to utility" in html
    assert "paused by WhatsApp" in html
    assert "Paused: Low quality." in page(w, "/knowledge/templates")


def test_a_wrong_signature_changes_nothing(tmp_path, folder):
    w, _ = submitted(tmp_path, folder)
    body = json.dumps({"object": "whatsapp_business_account", "entry": []}).encode()

    r = w.client.post(
        "/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": "sha256=" + "0" * 64}
    )

    assert r.status_code == 403
    assert row(w).meta_status == "pending"


def test_check_with_whatsapp_reads_the_status_when_no_webhook_came(tmp_path, folder):
    w, graph = submitted(tmp_path, folder)
    graph.listed = [
        {
            "id": META_ID,
            "name": "event_thank_you",
            "language": "en",
            "status": "APPROVED",
            "category": "MARKETING",
            "components": [{"type": "BODY", "text": GOOD["body"]}],
        }
    ]

    r = w.client.post("/setup/check-templates")

    assert r.status_code == 303
    assert row(w).meta_status == "approved"
    assert templates(folder)[("event_thank_you", "en")].purpose == "thank_you"


def test_a_template_in_review_cant_be_edited(tmp_path, folder):
    w, _ = submitted(tmp_path, folder)

    edit = page(w, "/setup/drafts/1")
    revision = edit.split('name="revision" value="')[1].split('"')[0]
    r = w.client.post(
        "/setup/drafts/1",
        data={
            "revision": revision,
            "name": "event_thank_you",
            "language": "en",
            "category": "marketing",
            "category_reason": "",
            "body": "Hi {{1}}, hi!",
            "var_part": ["body"],
            "var_key": ["1"],
            "var_example": ["A"],
            "var_source": ["lead.name"],
        },
    )

    assert r.status_code == 409
    assert "with WhatsApp" in unescape(r.text)


def edit_form(w: World, **overrides) -> dict:
    edit = page(w, "/setup/drafts/1")
    data = {
        "revision": edit.split('name="revision" value="')[1].split('"')[0],
        "name": "event_thank_you",
        "language": "en",
        "category": "marketing",
        "category_reason": "r",
        "header": "",
        "body": "Hi {{1}}, thanks for coming!",
        "footer": "",
        "button_type": ["quick_reply"],
        "button_text": [""],
        "button_value": [""],
        "var_part": ["body"],
        "var_key": ["1"],
        "var_example": ["Asha"],
        "var_source": ["lead.name"],
    }
    data.update(overrides)
    return data


def test_a_paused_template_can_be_changed_and_resubmitted_under_its_own_name(tmp_path, folder):
    w, graph = submitted(tmp_path, folder)
    webhook(w, "message_template_status_update", status("APPROVED"))
    webhook(w, "message_template_status_update", status("PAUSED"))
    assert ("event_thank_you", "en") in templates(folder)

    r = w.client.post("/setup/drafts/1", data=edit_form(w))

    assert r.status_code == 303, unescape(r.text)
    assert row(w).problems == []
    assert w.client.post("/setup/drafts/1/approve").status_code == 303
    graph.answers.append(httpx.Response(200, json={"success": True}))
    assert w.client.post("/setup/drafts/1/submit").status_code == 303
    assert graph.requests[-1].url.path == f"/v23.0/{META_ID}"


def test_a_submitted_templates_name_and_language_cant_change(tmp_path, folder):
    w, _ = submitted(tmp_path, folder)
    webhook(w, "message_template_status_update", status("REJECTED"))

    r = w.client.post("/setup/drafts/1", data=edit_form(w, name="event_thanks"))

    assert r.status_code == 409
    assert "keeps its name and language" in unescape(r.text)
    assert row(w).draft["name"] == "event_thank_you"
    assert 'name="name" value="event_thank_you" readonly' in page(w, "/setup/drafts/1")


def test_regenerating_a_submitted_template_keeps_its_name(tmp_path, folder):
    w, _ = submitted(tmp_path, folder)
    webhook(w, "message_template_status_update", status("REJECTED"))
    renamed = {**GOOD, "name": "event_thanks_again"}
    w.client.app.state.deps.claude.replies[:] = [response(tool_use("record_draft", renamed, "r"))]

    assert w.client.post("/setup/drafts/1/regenerate", data={"note": "x"}).status_code == 303

    assert row(w).draft["name"] == "event_thank_you"


def test_a_templates_yaml_conflict_is_retried(tmp_path, folder, monkeypatch):
    w, _ = submitted(tmp_path, folder)
    from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, ReloadResult

    real = w.holder.save
    calls = []

    def once_stale(name, content, opened):
        calls.append(name)
        if len(calls) == 1:
            return ReloadResult(False, w.holder.current.version, [CHANGED_SINCE_OPENED])
        return real(name, content, opened)

    monkeypatch.setattr(w.holder, "save", once_stale)
    webhook(w, "message_template_status_update", status("APPROVED"))

    assert len(calls) == 2
    assert ("event_thank_you", "en") in templates(folder)


def test_a_templates_yaml_that_keeps_conflicting_makes_meta_retry(tmp_path, folder, monkeypatch):
    w, _ = submitted(tmp_path, folder)
    from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, ReloadResult

    monkeypatch.setattr(
        w.holder,
        "save",
        lambda *a: ReloadResult(False, w.holder.current.version, [CHANGED_SINCE_OPENED]),
    )
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "102290129340398",
                    "changes": [
                        {"field": "message_template_status_update", "value": status("APPROVED")}
                    ],
                }
            ],
        }
    ).encode()
    sig = "sha256=" + hmac.new(WHATSAPP_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()

    r = w.client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})

    assert r.status_code == 500


def test_an_approved_resubmission_replaces_the_old_template(tmp_path, folder):
    w, graph = submitted(tmp_path, folder)
    webhook(w, "message_template_status_update", status("APPROVED"))
    webhook(w, "message_template_status_update", status("PAUSED"))
    assert w.client.post("/setup/drafts/1", data=edit_form(w)).status_code == 303
    assert w.client.post("/setup/drafts/1/approve").status_code == 303
    graph.answers.append(httpx.Response(200, json={"success": True}))
    assert w.client.post("/setup/drafts/1/submit").status_code == 303

    webhook(w, "message_template_status_update", status("APPROVED"))

    t = templates(folder)[("event_thank_you", "en")]
    assert (t.status, t.body) == ("approved", "Hi {{1}}, thanks for coming!")
    assert [(v.key, v.source) for v in t.variables] == [("1", "lead.name")]


def test_a_decision_is_still_told_when_meta_retries_after_a_busy_file(
    tmp_path, folder, monkeypatch
):
    from wingman_leads.knowledge.holder import CHANGED_SINCE_OPENED, ReloadResult

    w, _ = submitted(tmp_path, folder)
    real = w.holder.save
    busy = lambda *a: ReloadResult(False, w.holder.current.version, [CHANGED_SINCE_OPENED])  # noqa: E731
    monkeypatch.setattr(w.holder, "save", busy)
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "102290129340398",
                    "changes": [
                        {"field": "message_template_status_update", "value": status("APPROVED")}
                    ],
                }
            ],
        }
    ).encode()
    sig = "sha256=" + hmac.new(WHATSAPP_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-Hub-Signature-256": sig}

    assert w.client.post("/webhooks/whatsapp", content=body, headers=headers).status_code == 500
    assert row(w).meta_status == "pending"
    assert w.notifier.sent == []

    monkeypatch.setattr(w.holder, "save", real)
    assert w.client.post("/webhooks/whatsapp", content=body, headers=headers).status_code == 200
    assert row(w).meta_status == "approved"
    assert "approved event_thank_you" in w.notifier.sent[-1][1]
    assert ("event_thank_you", "en") in templates(folder)


def test_checking_again_keeps_owner_edits_to_an_approved_template(tmp_path, folder):
    w, graph = submitted(tmp_path, folder)
    webhook(w, "message_template_status_update", status("APPROVED"))
    content, version = w.holder.read_file("templates.yaml")
    edited = content.decode().replace("purpose: thank_you", "purpose: reminder")
    assert edited != content.decode()
    assert w.holder.save("templates.yaml", edited.encode(), version).ok

    webhook(w, "message_template_status_update", status("APPROVED"))
    graph.listed = [
        {
            "id": META_ID,
            "name": "event_thank_you",
            "language": "en",
            "status": "APPROVED",
            "category": "MARKETING",
            "components": [{"type": "BODY", "text": GOOD["body"]}],
        }
    ]
    assert w.client.post("/setup/check-templates").status_code == 303

    assert templates(folder)[("event_thank_you", "en")].purpose == "reminder"


def signed(value_list: list[tuple[str, dict]]) -> tuple[bytes, dict]:
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "102290129340398",
                    "changes": [{"field": f, "value": v} for f, v in value_list],
                }
            ],
        }
    ).encode()
    sig = "sha256=" + hmac.new(WHATSAPP_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, {"X-Hub-Signature-256": sig}


def test_any_failed_save_makes_meta_retry_and_says_why(tmp_path, folder, monkeypatch):
    from wingman_leads.knowledge.holder import ReloadResult

    w, _ = submitted(tmp_path, folder)
    monkeypatch.setattr(
        w.holder,
        "save",
        lambda *a: ReloadResult(False, w.holder.current.version, ["offerings_url didn't answer"]),
    )
    body, headers = signed([("message_template_status_update", status("APPROVED"))])

    r = w.client.post("/webhooks/whatsapp", content=body, headers=headers)

    assert r.status_code == 500
    saved = row(w)
    assert saved.meta_status == "pending"
    assert "offerings_url didn't answer" in saved.error


def test_earlier_decisions_in_a_failed_batch_are_still_told(tmp_path, folder, monkeypatch):
    from wingman_leads.knowledge.holder import ReloadResult

    w, _ = submitted(tmp_path, folder)
    real = w.holder.save
    calls = []

    def second_fails(name, content, opened):
        calls.append(name)
        if len(calls) > 1:
            return ReloadResult(False, w.holder.current.version, ["disk full"])
        return real(name, content, opened)

    monkeypatch.setattr(w.holder, "save", second_fails)
    body, headers = signed(
        [
            ("message_template_status_update", status("APPROVED")),
            ("message_template_status_update", status("PAUSED")),
        ]
    )

    r = w.client.post("/webhooks/whatsapp", content=body, headers=headers)

    assert r.status_code == 500
    assert row(w).meta_status == "approved"
    assert "approved event_thank_you" in w.notifier.sent[-1][1]
