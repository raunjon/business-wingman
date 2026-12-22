"""A setup proposal: what the agent records, the files it would produce, and their checks.

The agent's proposal is turned into the full text of templates.yaml and path.yaml as they would
be, checked together with the other knowledge files exactly as `wingman check` would, and shown
as unified diffs against the files on disk. Nothing here writes a file.
"""

import difflib
from dataclasses import dataclass, field
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from wingman_leads.knowledge.check import PATH_FILE, TEMPLATES_FILE, check_knowledge
from wingman_leads.knowledge.loader import FolderFiles, build_knowledge, load_templates
from wingman_leads.knowledge.models import (
    ConversionPath,
    KnowledgeError,
    RequiredFact,
    Template,
    TemplatePurpose,
    ValueSource,
)
from wingman_leads.knowledge.templates_refresh import to_yaml
from wingman_leads.setup_agent.prompt import STANDARD_PURPOSES


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VariableLabel(_Input):
    part: str
    key: str
    source: ValueSource


class TemplateLabel(_Input):
    name: str
    language: str
    purpose: TemplatePurpose
    reason: str
    variables: list[VariableLabel]


class ProposedStart(_Input):
    event: str | None
    signals: list[str]


class ProposedStage(_Input):
    id: str
    name: str
    kind: Literal["human", "assistant"]
    when: ProposedStart
    template: str | None
    required_facts: list[RequiredFact]
    reason: str


class ProposedPath(_Input):
    ending: Literal["handoff", "close"]
    confirmation_template: str
    stages: list[ProposedStage] = Field(min_length=1)
    events: list[str]
    reason: str


class Proposal(_Input):
    """What record_proposal takes. Every field is required, so the schema can be strict."""

    summary: str
    templates: list[TemplateLabel]
    path: ProposedPath

    @classmethod
    def tool_schema(cls) -> dict:
        """The JSON schema for the tool: closed objects, every property required."""
        schema = cls.model_json_schema()
        for node in [schema, *schema.get("$defs", {}).values()]:
            node["required"] = list(node.get("properties", {}))
            node["additionalProperties"] = False
        return schema


@dataclass
class Built:
    """A proposal turned into files: each changed file's text before and after, the diffs, the
    reasons, the gaps, and the problems `wingman check` finds with them applied."""

    files: dict[str, dict[str, str | None]] = field(default_factory=dict)
    diffs: dict[str, str] = field(default_factory=dict)
    reasons: list[dict[str, str]] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def parse(raw: dict) -> tuple[Proposal | None, list[str]]:
    """The proposal, or the reasons it doesn't fit the schema."""
    try:
        return Proposal.model_validate(raw), []
    except ValidationError as exc:
        return None, [
            f"{'.'.join(str(p) for p in error['loc']) or 'proposal'}: {error['msg']}"
            for error in exc.errors()
        ]


def current_templates(files: FolderFiles) -> list[Template]:
    content = files.raw.get(TEMPLATES_FILE)
    return load_templates(content) if content is not None else []


def build(proposal: Proposal, files: FolderFiles, offerings_json: bytes | None = None) -> Built:
    built = Built()
    templates, problems = _labelled(current_templates(files), proposal.templates)
    built.problems += problems

    new: dict[str, bytes] = {}
    if templates:
        new[TEMPLATES_FILE] = to_yaml(templates)
    new[PATH_FILE] = _path_yaml(proposal.path, files.raw.get(PATH_FILE))

    for name, after in new.items():
        before = files.raw.get(name)
        if before == after:
            continue
        before_text = before.decode("utf-8") if before is not None else None
        after_text = after.decode("utf-8")
        built.files[name] = {"before": before_text, "after": after_text}
        built.diffs[name] = file_diff(name, before_text, after_text)

    built.problems += _check(files, new, offerings_json)
    built.reasons = _reasons(proposal)
    built.gaps = gaps(templates)
    return built


def gaps(templates: list[Template]) -> list[dict]:
    """Each standard purpose with no template (missing), or none approved on WhatsApp."""
    found = []
    for purpose in STANDARD_PURPOSES:
        labelled = [t for t in templates if t.purpose == purpose]
        if not labelled:
            found.append({"purpose": purpose, "state": "missing", "templates": []})
        elif not any(t.status == "approved" for t in labelled):
            found.append(
                {
                    "purpose": purpose,
                    "state": "not_approved",
                    "templates": [f"{t.name} ({t.language}, {t.status})" for t in labelled],
                }
            )
    return found


def _labelled(
    templates: list[Template], labels: list[TemplateLabel]
) -> tuple[list[Template], list[str]]:
    """The templates with the proposed purposes and sources, and labels that don't fit."""
    by_key = {(t.name, t.language): t.model_copy(deep=True) for t in templates}
    problems: list[str] = []
    for label in labels:
        t = by_key.get((label.name, label.language))
        if t is None:
            problems.append(f"{label.name} ({label.language}) is not in templates.yaml")
            continue
        t.purpose = label.purpose
        variables = {(v.part, v.key): v for v in t.variables}
        for v in label.variables:
            target = variables.get((v.part, v.key))
            if target is None:
                problems.append(
                    f"{label.name} ({label.language}) has no variable {{{{{v.key}}}}} in its "
                    f"{v.part}"
                )
                continue
            target.source = v.source
    labelled = {(label.name, label.language) for label in labels}
    problems += [
        f"{name} ({language}) has no proposed purpose; label every template in every language"
        for name, language in by_key
        if (name, language) not in labelled
    ]
    return list(by_key.values()), problems


_PATH_HEADING = """\
# The conversion path proposed by `wingman setup`: the stages a lead moves through, in order,
# from first message to sale. Review it before applying; `wingman check` explains each field.
"""


def _path_yaml(path: ProposedPath, existing: bytes | None) -> bytes:
    data: dict = {
        "ending": path.ending,
        "confirmation_template": path.confirmation_template,
        "stages": [_stage(s) for s in path.stages],
    }
    if path.events:
        data["events"] = list(path.events)
    ads = _existing_ads(existing)
    if ads:
        data["ads"] = ads
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
    return (_PATH_HEADING + body).encode("utf-8")


def _stage(s: ProposedStage) -> dict:
    entry: dict = {"id": s.id, "name": s.name, "kind": s.kind}
    entry["when"] = {"event": s.when.event} if s.when.event else {"signals": list(s.when.signals)}
    if s.template:
        entry["template"] = s.template
    if s.required_facts:
        entry["required_facts"] = list(s.required_facts)
    return entry


def _existing_ads(existing: bytes | None) -> list[dict]:
    """The ad → offering map of the current path.yaml: the agent doesn't propose ads, so they
    are carried over unchanged."""
    if existing is None:
        return []
    try:
        path = ConversionPath.model_validate(yaml.safe_load(existing.decode("utf-8")))
    except (UnicodeDecodeError, yaml.YAMLError, ValidationError, ValueError):
        return []
    return [ad.model_dump() for ad in path.ads]


def _check(files: FolderFiles, new: dict[str, bytes], offerings_json: bytes | None) -> list[str]:
    raw = {**files.raw, **new}
    missing = tuple(name for name in files.missing if name not in new)
    applied = FolderFiles(files.folder, raw, missing, files.unreadable)
    try:
        k = build_knowledge(applied, offerings_json)
    except KnowledgeError as exc:
        return list(exc.errors)
    return check_knowledge(k)


def file_diff(name: str, before: str | None, after: str) -> str:
    lines = difflib.unified_diff(
        (before or "").splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{name}" if before is not None else "/dev/null",
        tofile=f"b/{name}",
    )
    return "".join(lines)


def _reasons(proposal: Proposal) -> list[dict[str, str]]:
    reasons = [
        {"what": f"{t.name} ({t.language}): {t.purpose}", "reason": t.reason}
        for t in proposal.templates
    ]
    reasons.append({"what": "path.yaml", "reason": proposal.path.reason})
    reasons += [
        {"what": f"stage {s.id} ({s.kind})", "reason": s.reason} for s in proposal.path.stages
    ]
    return reasons
