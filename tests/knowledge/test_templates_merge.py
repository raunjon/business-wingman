"""templates.yaml merged template by template (BW-116), for catching a PR branch up with live."""

from wingman_leads.knowledge.loader import load_templates
from wingman_leads.knowledge.models import Template
from wingman_leads.knowledge.templates_merge import merge_templates
from wingman_leads.knowledge.templates_refresh import to_yaml


def t(name: str, status: str = "approved") -> Template:
    return Template.model_validate(
        {"name": name, "language": "en", "status": status, "category": "utility", "body": "Hi"}
    )


def statuses(content: bytes) -> dict[str, str]:
    return {x.name: x.status for x in load_templates(content)}


def test_each_side_keeps_its_own_changes_and_the_branch_wins_a_clash():
    base = to_yaml([t("a"), t("b"), t("c"), t("gone")])
    ours = to_yaml([t("a", "paused"), t("b"), t("c", "paused"), t("gone"), t("mine")])
    theirs = to_yaml([t("a"), t("b", "paused"), t("c", "rejected"), t("live")])

    merged = statuses(merge_templates(base, ours, theirs))

    assert merged == {
        "a": "paused",  # only the branch changed it
        "b": "paused",  # only live changed it
        "c": "paused",  # both did: the change under review
        "live": "approved",  # added live
        "mine": "approved",  # added on the branch
    }  # "gone" was removed live and untouched on the branch


def test_a_file_that_isnt_templates_merges_to_none():
    assert merge_templates(b"- [", to_yaml([t("a")]), to_yaml([t("b")])) is None
