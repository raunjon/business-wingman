"""The README's links resolve (BW-92): every `#anchor` names a heading, as GitHub makes its
anchors, and every relative link names a file or folder in the repository."""

import re
from pathlib import Path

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


def test_the_api_areas_come_with_keys_and_usage_first():
    section = README[README.index("## Use Wingman from your own system") :]
    section = section[: section.index("\n## ")]
    headings = re.findall(r"^### (.+)$", section, flags=re.M)
    assert headings[0] == "Keys and usage"
    for area in ("Messages", "Leads", "Knowledge", "Setup", "Settings", "Metrics"):
        assert area in headings
    assert "fallback" in section and "prefer keys made in the dashboard" in section
