"""The host's Workspaces page (BW-126): what the admin API does, from the dashboard."""

import base64
import re

import pytest
from sqlalchemy import select
from test_workspace_channels import ADMIN_KEY, admin, deps
from test_workspace_knowledge import write_folder
from world import World

from wingman_leads.core import workspaces
from wingman_leads.db.models import ApiKey, Workspace, WorkspaceSetting
from wingman_leads.web.workspaces_page import GROUPS, SET

HOST_SECRETS = {
    "anthropic_api_key": "sk-ant-host-0123456789abcdef",
    "relay_secret": "host-relay-secret-0123456789abcdef0123",
}


def make_world(tmp_path, **settings) -> World:
    w = World(
        tmp_path,
        settings={
            "wingman_admin_key": ADMIN_KEY,
            "wingman_secrets_key": base64.b64encode(b"k" * 32).decode(),
            "public_base_url": "https://wingman.example.com",
            "knowledge_root": tmp_path / "workspaces",
            "offerings_saved_copy": tmp_path / "data" / "offerings.json",
            "relay_send_url": "https://host.example/send",
            **HOST_SECRETS,
            **settings,
        },
    )
    with w.factory() as session:
        session.add(Workspace(id=1, slug="default", name="Default", status="active"))
        session.commit()
    w.root = tmp_path / "workspaces"
    w.client.base_url = "https://testserver"  # the session cookie is Secure on https
    w.login()
    return w


@pytest.fixture
def world(tmp_path):
    w = make_world(tmp_path)
    yield w
    deps(w).holders.stop()
    w.engine.dispose()


def create(world, slug="acme", name="Acme Events"):
    return world.client.post("/workspaces", data={"slug": slug, "name": name})


def stored(world, slug="acme") -> dict:
    return admin(world, "get", f"/{slug}").json()


def secret_in(page: str) -> str:
    return re.search(r'<code class="api-secret">([^<]+)</code>', page).group(1)


def form_of(page: str) -> dict[str, str]:
    """The settings form as a browser would send it back, unchanged."""
    form = page.split('class="workspace-settings"')[1].split("</form>")[0]
    data = {}
    for tag in re.findall(r"<input[^>]*>", form):
        name = re.search(r'name="([^"]+)"', tag).group(1)
        if 'type="checkbox"' not in tag:
            value = re.search(r' value="([^"]*)"', tag)
            data[name] = value.group(1) if value else ""
    for name, options in re.findall(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', form, re.S):
        picked = re.search(r'value="([^"]*)" selected', options)
        data[name] = picked.group(1) if picked else ""
    return data


# ---------------------------------------------------------------- who, and the list


def test_every_route_needs_a_login(world):
    create(world)
    world.client.post("/logout")
    for path in ("/workspaces", "/workspaces/acme"):
        assert world.client.get(path).headers["location"].startswith("/login")
    for path in ("", "/acme/settings", "/acme/keys", "/acme/keys/1/revoke", "/acme/suspend"):
        response = world.client.post(f"/workspaces{path}", data={"slug": "x", "name": "x"})
        assert response.headers["location"].startswith("/login")
    assert stored(world)["status"] == "active"


def test_the_list_shows_each_with_its_state(world):
    write_folder(world.root / "acme", "acme")
    create(world)
    create(world, "bolt", "Bolt Gym")
    admin(world, "put", "/acme/settings", json={"settings": {"host_key_monthly_cap_usd": 5}})
    admin(world, "post", "/bolt/suspend")
    world.client.get("/workspaces/acme")  # loads its knowledge
    world.inbound()

    page = world.client.get("/workspaces").text

    row = {s: page.split(f'id="workspace-{s}"')[1].split("</tr>")[0] for s in ("acme", "bolt")}
    assert "Acme Events" in row["acme"] and "active" in row["acme"]
    assert "$0.00" in row["acme"] and "of $5.00" in row["acme"]
    assert "Ready" in row["acme"] and "None connected" in row["acme"]
    assert "suspended" in row["bolt"] and "no cap" in row["bolt"]
    default = page.split('id="workspace-default"')[1].split("</tr>")[0]
    assert '<td data-label="Leads">1</td>' in default and "Relay" in default


def test_the_default_is_listed_and_opens_without_a_row_of_its_own(tmp_path):
    w = World(tmp_path)
    w.login()
    assert 'id="workspace-default"' in w.client.get("/workspaces").text
    w.engine.dispose()


def test_the_servers_own_settings_are_shown_without_secrets(world):
    page = world.client.get("/workspaces").text
    assert "PUBLIC_BASE_URL" in page and "https://wingman.example.com" in page
    assert ADMIN_KEY not in page
    assert base64.b64encode(b"k" * 32).decode() not in page
    assert "wingman.db" not in page


def test_settings_that_cant_be_read_dont_break_the_list(world):
    create(world)
    with world.factory() as session:
        ws = session.scalars(select(Workspace.id).where(Workspace.slug == "acme")).one()
        session.add(
            WorkspaceSetting(
                workspace_id=ws, name="relay_secret", value="not-encrypted", changed_by="test"
            )
        )
        session.commit()
    page = world.client.get("/workspaces")
    assert page.status_code == 200 and "Settings can" in page.text
    assert world.client.get("/workspaces/acme").status_code == 200


# ---------------------------------------------------------------- making one


def test_making_one_shows_its_key_and_webhook_url_once(world):
    made = create(world)

    assert made.status_code == 200 and made.headers["cache-control"] == "no-store"
    secret = secret_in(made.text)
    url = re.search(r'<code class="webhook-url">([^<]+)</code>', made.text).group(1)
    assert url == stored(world)["whatsapp_webhook_url"]
    ok = world.client.get("/api/integration", headers={"Authorization": f"Bearer {secret}"})
    assert ok.status_code == 200
    for path in ("/workspaces", "/workspaces/acme"):
        page = world.client.get(path).text
        assert secret not in page and url not in page


@pytest.mark.parametrize(
    ("slug", "name", "status"),
    [("Bad Slug", "Acme", 422), ("acme", "", 422), ("taken", "Other", 409)],
)
def test_a_refused_one_keeps_what_was_typed(world, slug, name, status):
    create(world, "taken", "Taken")
    refused = create(world, slug, name)
    assert refused.status_code == status
    assert 'role="alert"' in refused.text and f'value="{slug}"' in refused.text
    assert len(admin(world, "get").json()["workspaces"]) == 2


def test_an_unknown_one_is_404(world):
    assert world.client.get("/workspaces/nope").status_code == 404
    assert world.client.post("/workspaces/nope/suspend").status_code == 404


# ---------------------------------------------------------------- its settings


def test_only_what_the_host_changed_is_saved(world):
    create(world)
    data = form_of(world.client.get("/workspaces/acme").text)
    # Meanwhile its own setting is changed over the API.
    admin(world, "put", "/acme/settings", json={"settings": {"ntfy_topic": "acme-topic"}})
    data[SET + "relay_send_url"] = "https://acme.example/send"
    data[SET + "relay_secret"] = "acme-relay-secret-0123456789abcdef0123"

    saved = world.client.post("/workspaces/acme/settings", data=data)

    assert saved.status_code == 303, saved.text
    now = stored(world)["settings"]
    assert now["relay_send_url"] == "https://acme.example/send"
    assert now["ntfy_topic"] == "set"  # a secret: only its hint
    set_now = {k for k, v in now.items() if v is not None}
    assert set_now == {"relay_send_url", "relay_secret", "ntfy_topic"}


def test_an_unchanged_form_changes_nothing(world):
    create(world)
    for slug in ("acme", "default"):
        before = stored(world, slug)["settings"]
        data = form_of(world.client.get(f"/workspaces/{slug}").text)
        assert world.client.post(f"/workspaces/{slug}/settings", data=data).status_code == 303
        assert stored(world, slug)["settings"] == before


def test_a_blank_secret_is_kept_and_a_ticked_one_removed(world):
    create(world)
    secret = "sk-ant-acme-0123456789abcdef"
    admin(world, "put", "/acme/settings", json={"settings": {"anthropic_api_key": secret}})
    page = world.client.get("/workspaces/acme").text
    assert secret not in page and "clear:anthropic_api_key" in page
    data = form_of(page)
    world.client.post("/workspaces/acme/settings", data=data)
    assert stored(world)["settings"]["anthropic_api_key"]

    data["clear:anthropic_api_key"] = "1"
    world.client.post("/workspaces/acme/settings", data=data)
    assert not stored(world)["settings"].get("anthropic_api_key")


def test_a_refused_change_saves_nothing_and_never_sends_a_secret_back(world):
    create(world)
    data = form_of(world.client.get("/workspaces/acme").text)
    data[SET + "relay_send_url"] = "https://acme.example/typed"
    data[SET + "relay_secret"] = "typed-relay-secret-0123456789abcdef01"
    data[SET + "host_key_monthly_cap_usd"] = "lots"

    refused = world.client.post("/workspaces/acme/settings", data=data)

    assert refused.status_code == 422 and "Not saved" in refused.text
    assert "https://acme.example/typed" in refused.text and 'value="lots"' in refused.text
    assert "typed-relay-secret" not in refused.text and "Type the secrets again" in refused.text
    assert not any(v is not None for v in stored(world)["settings"].values())
    # Sent again as it came back, with the mistake put right, the typed address is still a change.
    again = form_of(refused.text)
    again[SET + "host_key_monthly_cap_usd"] = "10"
    again[SET + "relay_secret"] = data[SET + "relay_secret"]
    assert world.client.post("/workspaces/acme/settings", data=again).status_code == 303
    assert stored(world)["settings"]["relay_send_url"] == "https://acme.example/typed"


def test_the_hosts_own_secrets_are_on_no_page(world):
    create(world)
    pages = ["/workspaces", "/workspaces/acme", "/workspaces/default", "/settings", "/setup", "/"]
    for path in pages:
        page = world.client.get(path).text
        for secret in HOST_SECRETS.values():
            assert secret not in page, path


def test_the_form_has_every_workspace_setting():
    from wingman_leads.core.workspace_settings import NAMES

    assert {b.name for _, _, boxes in GROUPS for b in boxes} == set(NAMES)


# ---------------------------------------------------------------- its keys, suspend and resume


def test_a_key_is_made_shown_once_and_revoked(world):
    create(world)
    made = world.client.post("/workspaces/acme/keys", data={"name": "Its CRM"})
    secret = secret_in(made.text)
    assert made.headers["cache-control"] == "no-store" and "webhook-url" not in made.text
    auth = {"Authorization": f"Bearer {secret}"}
    assert world.client.get("/api/integration", headers=auth).status_code == 200
    page = world.client.get("/workspaces/acme").text
    assert "Its CRM" in page and secret not in page

    with world.factory() as session:
        key_id = session.scalars(select(ApiKey.id).where(ApiKey.name == "Its CRM")).one()
    # Not through another workspace's page.
    assert world.client.post(f"/workspaces/default/keys/{key_id}/revoke").status_code == 404
    assert world.client.get("/api/integration", headers=auth).status_code == 200
    assert world.client.post(f"/workspaces/acme/keys/{key_id}/revoke").status_code == 303
    assert world.client.get("/api/integration", headers=auth).status_code == 401


def test_a_page_with_a_new_key_is_kept_out_of_the_browsers_history(world):
    """htmx copies the page into localStorage on a boosted link, whatever Cache-Control says,
    unless something on it has hx-history="false"."""
    made = [
        create(world),
        world.client.post("/workspaces/acme/keys", data={"name": "Its CRM"}),
        world.client.post("/settings/api-keys", data={"name": "Our CRM"}),
    ]
    for page in made:
        assert secret_in(page.text) and 'hx-history="false"' in page.text
        assert page.headers["cache-control"] == "no-store"
    # So Back asks for the page's address again, which only took a POST.
    again = world.client.get("/workspaces/acme/keys")
    assert again.headers["location"] == "/workspaces/acme#keys"
    assert world.client.get("/settings/api-keys").headers["location"] == "/settings#api-keys"
    for path in ("/workspaces/acme", "/settings"):
        assert "hx-history" not in world.client.get(path).text


def test_a_key_needs_a_name(world):
    create(world)
    refused = world.client.post("/workspaces/acme/keys", data={"name": " "})
    assert refused.status_code == 422 and 'role="alert"' in refused.text


def test_suspend_and_resume(world):
    secret = secret_in(create(world).text)
    auth = {"Authorization": f"Bearer {secret}"}
    assert world.client.post("/workspaces/acme/suspend").status_code == 303
    assert world.client.get("/api/integration", headers=auth).status_code == 403
    assert "/workspaces/acme/resume" in world.client.get("/workspaces/acme").text
    assert world.client.post("/workspaces/acme/resume").status_code == 303
    assert world.client.get("/api/integration", headers=auth).status_code == 200


def test_it_can_be_changed_while_the_dashboard_shows_another(world):
    """Its URL names the workspace, so a page opened before a switch is still about the same."""
    create(world)
    create(world, "bolt", "Bolt")
    world.client.post("/workspace", data={"slug": "bolt"})
    assert world.client.post("/workspaces/acme/suspend").status_code == 303
    with world.factory() as session:
        assert workspaces.get(session, "acme").status == "suspended"
        assert workspaces.get(session, "bolt").status == "active"
