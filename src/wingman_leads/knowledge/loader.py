"""Read a business's knowledge folder into one validated ``Knowledge`` object.

Problems are collected across all six files and raised together, so an owner fixing
the folder sees every mistake at once instead of one per attempt.
"""

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from wingman_leads.knowledge.models import (
    BusinessSettings,
    Category,
    Faq,
    Knowledge,
    KnowledgeError,
    Offering,
    Section,
)

FILES = (
    "settings.yaml",
    "business.md",
    "offerings.yaml",
    "faqs.yaml",
    "policies.md",
    "categories.yaml",
)

_FIELD_MESSAGES = {
    "missing": "is missing",
    "extra_forbidden": "is not a field Wingman knows; check the spelling",
}


def load_knowledge(folder: Path) -> Knowledge:
    folder = Path(folder)
    errors: list[str] = []
    raw: dict[str, bytes] = {}
    for name in FILES:
        try:
            raw[name] = (folder / name).read_bytes()
        except FileNotFoundError:
            errors.append(f"{name}: file is missing from {folder}")
        except OSError as exc:
            errors.append(f"{name}: could not be read ({exc.strerror})")

    settings = _load_settings(raw, errors)
    business = _load_sections("business.md", raw, errors)
    offerings = _load_list("offerings.yaml", Offering, raw, errors)
    faqs = _load_list("faqs.yaml", Faq, raw, errors)
    policies = _load_sections("policies.md", raw, errors)
    categories = _load_list("categories.yaml", Category, raw, errors)

    if errors:
        raise KnowledgeError(errors)

    assert settings is not None
    for offering in offerings:
        if offering.starts_at is not None and offering.starts_at.tzinfo is None:
            offering.starts_at = offering.starts_at.replace(tzinfo=settings.zone)

    return Knowledge(
        settings=settings,
        business=business,
        offerings=offerings,
        faqs=faqs,
        policies=policies,
        categories=categories,
        version=_version(raw),
    )


def _version(raw: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in FILES:
        content = raw[name]
        digest.update(f"{name}\0{len(content)}\0".encode())
        digest.update(content)
    return digest.hexdigest()[:12]


def _parse_yaml(name: str, raw: dict[str, bytes], errors: list[str]) -> tuple[bool, Any]:
    if name not in raw:
        return False, None
    try:
        return True, yaml.safe_load(raw[name].decode("utf-8"))
    except UnicodeDecodeError:
        errors.append(f"{name}: is not UTF-8 text")
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        problem = getattr(exc, "problem", None) or "invalid YAML"
        errors.append(f"{name}: could not be read as YAML{where} ({problem})")
    except ValueError as exc:
        # PyYAML builds unquoted dates itself and raises ValueError for impossible
        # ones such as 2026-13-19, before any schema check runs.
        errors.append(f"{name}: has an impossible date or time ({exc})")
    return False, None


def _describe(name: str, where: str, exc: ValidationError) -> list[str]:
    lines = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"])
        if error["type"] in _FIELD_MESSAGES:
            lines.append(f"{name}: {where}field '{field}' {_FIELD_MESSAGES[error['type']]}")
        else:
            message = error["msg"].removeprefix("Value error, ")
            lines.append(f"{name}: {where}field '{field}': {message}")
    return lines


def _load_settings(raw: dict[str, bytes], errors: list[str]) -> BusinessSettings | None:
    name = "settings.yaml"
    ok, data = _parse_yaml(name, raw, errors)
    if not ok:
        return None
    if not isinstance(data, dict):
        errors.append(f"{name}: should be a set of 'field: value' lines")
        return None
    try:
        return BusinessSettings.model_validate(data)
    except ValidationError as exc:
        errors.extend(_describe(name, "", exc))
        return None


def _load_list[M: BaseModel](
    name: str, model: type[M], raw: dict[str, bytes], errors: list[str]
) -> list[M]:
    ok, data = _parse_yaml(name, raw, errors)
    if not ok:
        return []
    if data is None:
        return []
    if not isinstance(data, list):
        errors.append(f"{name}: should be a list of entries, each starting with '- '")
        return []

    items: list[M] = []
    for position, entry in enumerate(data, start=1):
        label = f"entry {position}"
        if isinstance(entry, dict) and "id" in entry:
            label += f" (id '{entry['id']}')"
        if not isinstance(entry, dict):
            errors.append(f"{name}: {label} should be a set of 'field: value' lines")
            continue
        try:
            items.append(model.model_validate(entry))
        except ValidationError as exc:
            errors.extend(_describe(name, f"{label}, ", exc))
    _check_unique_ids(name, [item.id for item in items], errors)
    return items


def _slug(heading: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")


def _load_sections(name: str, raw: dict[str, bytes], errors: list[str]) -> list[Section]:
    if name not in raw:
        return []
    try:
        text = raw[name].decode("utf-8")
    except UnicodeDecodeError:
        errors.append(f"{name}: is not UTF-8 text")
        return []

    sections: list[Section] = []
    preamble: list[str] = []
    title: str | None = None
    body: list[str] = []

    def close() -> None:
        if title is None:
            return
        section_id = _slug(title)
        if not section_id:
            errors.append(f"{name}: heading '## {title}' needs at least one letter or digit")
            return
        sections.append(Section(id=section_id, title=title, body="\n".join(body).strip()))

    for line in text.splitlines():
        if line.startswith("## "):
            close()
            title = line[3:].strip()
            body = []
        elif title is None:
            preamble.append(line)
        else:
            body.append(line)
    close()

    if "".join(preamble).strip():
        errors.append(
            f"{name}: has text before the first '## ' heading, which would be ignored; "
            "put it under a heading"
        )
    _check_unique_ids(name, [s.id for s in sections], errors)
    return sections


def _check_unique_ids(name: str, ids: list[str], errors: list[str]) -> None:
    seen: set[str] = set()
    reported: set[str] = set()
    for item_id in ids:
        if item_id in seen and item_id not in reported:
            errors.append(f"{name}: id '{item_id}' is used more than once")
            reported.add(item_id)
        seen.add(item_id)
