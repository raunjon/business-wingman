"""The README's links resolve (BW-92): every `#anchor` names a heading, as GitHub makes its
anchors, and every relative link names a file or folder in the repository."""

import re
from pathlib import Path

from wingman_leads.settings import Settings, WorkspaceFields
from wingman_leads.web.api import _openapi

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text()
LINK = re.compile(r"\]\(([^)\s]+)\)")


def _prose(text: str) -> str:
    """The README without its code blocks, where a `#` is a comment, not a heading."""
    return re.sub(r"^```.*?^```", "", text, flags=re.M | re.S)


def _anchors(text: str) -> set[str]:
    """GitHub's anchor for each heading: lower case, punctuation dropped, spaces to hyphens,
    and `-1`, `-2` on repeats."""
    seen: dict[str, int] = {}
    anchors = set()
    for heading in re.findall(r"^#{1,6} (.+)$", _prose(text), flags=re.M):
        slug = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        anchors.add(slug if n == 0 else f"{slug}-{n}")
        seen[slug] = n + 1
    return anchors


def test_every_anchor_names_a_heading():
    anchors = _anchors(README)
    links = [link[1:] for link in LINK.findall(_prose(README)) if link.startswith("#")]
    assert links, "the README links to its own sections"
    missing = sorted({link for link in links if link not in anchors})
    assert missing == []


def test_every_relative_link_names_a_file():
    links = [
        link.split("#")[0]
        for link in LINK.findall(_prose(README))
        if not link.startswith(("#", "http://", "https://", "mailto:"))
    ]
    assert links
    missing = sorted({link for link in links if not (ROOT / link).exists()})
    assert missing == []


def _section(heading: str) -> str:
    start = README.index(f"{heading}\n")
    return README[start : README.index("\n## ", start + 1)]


def _named_settings(table: str) -> set[str]:
    """The settings in the first column of a table."""
    cells = re.findall(r"^\| (`[A-Z_`, ]+`) \|", table, flags=re.M)
    return {name.lower() for cell in cells for name in re.findall(r"[A-Z_]+", cell)}


def test_the_settings_tables_say_whose_each_setting_is():
    """Every setting is in one table: the host's, or a workspace's own (BW-120, BW-127)."""
    hosts, workspaces = _section("## Configuration").split("**A workspace's settings**")

    assert _named_settings(workspaces) == set(WorkspaceFields.model_fields)
    assert _named_settings(hosts) == set(Settings.model_fields) - set(WorkspaceFields.model_fields)


def test_every_event_is_in_the_events_table():
    section = _section("### Events: what happens in Wingman, posted to your system")
    named = re.findall(r"^\| `([a-z_.]+)` \|", section, flags=re.M)
    assert sorted(named) == sorted(_openapi()["webhooks"])


def test_the_hosting_section_names_only_settings_and_routes_that_exist():
    section = _section("## Hosting Wingman for several businesses")
    paths = _openapi()["paths"]

    env = set(re.findall(r"^([A-Z_]+)=", section, flags=re.M))
    assert env == {
        "PUBLIC_BASE_URL",
        "WINGMAN_ADMIN_KEY",
        "WINGMAN_SECRETS_KEY",
        "ANTHROPIC_API_KEY",
    }
    assert {name.lower() for name in env} <= set(Settings.model_fields)
    prefixes = ("knowledge_", "relay_", "events_", "whatsapp_", "ntfy_", "host_", "anthropic_")
    stored = {
        n for n in re.findall(r"[`\"]([a-z]+_[a-z_]+)[`\"]", section) if n.startswith(prefixes)
    }
    assert len(stored) > 10
    # Answers' names, not settings.
    assert stored - {"knowledge_not_ready", "whatsapp_webhook_url"} <= set(
        WorkspaceFields.model_fields
    )
    routes = {
        re.sub(r"/workspaces/acme-events", "/workspaces/{slug}", route).replace(
            "{id}", "{draft_id}"
        )
        for route in re.findall(r"/api/[a-z/{}\-]+", section)
    }
    assert "/api/admin/workspaces/{slug}/settings" in routes
    assert routes <= set(paths)


def test_the_api_areas_come_with_keys_and_usage_first():
    section = README[README.index("## Use Wingman from your own system") :]
    section = section[: section.index("\n## ")]
    headings = re.findall(r"^### (.+)$", section, flags=re.M)
    assert headings[0] == "Keys and usage"
    for area in ("Messages", "Leads", "Knowledge", "Setup", "Settings", "Metrics"):
        assert area in headings
    assert "fallback" in section and "prefer keys made in the dashboard" in section
