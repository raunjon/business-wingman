"""Read a business's knowledge folder into one validated ``Knowledge`` object.

Problems are collected across all the files and raised together, so an owner fixing
the folder sees every mistake at once instead of one per attempt.

When settings.yaml sets ``offerings_url``, the offerings come from that endpoint's JSON
instead of offerings.yaml (fetching is the caller's job; see ``offerings_api``). They are
validated by the same model, and the fetched content is part of the knowledge version.

Offerings the business's own system sent (``PUT /api/offerings``, BW-130) replace both: passed as
``sent``, they are read the same way, offerings.yaml and offerings_url are ignored (having both is
no longer a mistake), and they are part of the version too.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from wingman_leads.knowledge.check import PATH_FILE, RULES_FILE, SIGNALS_FILE, TEMPLATES_FILE
from wingman_leads.knowledge.models import (
    BusinessSettings,
    Category,
    ConversionPath,
    Faq,
    InterestRules,
    Knowledge,
    KnowledgeError,
    Offering,
    Section,
    SignalDef,
    Template,
)

FILES = (
    "settings.yaml",
    "business.md",
    "offerings.yaml",
    "faqs.yaml",
    "policies.md",
    "categories.yaml",
    "templates.yaml",
    "path.yaml",
    "signals.yaml",
    "rules.yaml",
)
# Files a folder may leave out: a business that sends no templates has no templates.yaml, and
# one with no conversion path yet has no path.yaml. Without signals.yaml the drafter reports the
# built-in signals, and without rules.yaml interest comes from the built-in rules.
OPTIONAL_FILES = frozenset({"templates.yaml", "path.yaml", SIGNALS_FILE, RULES_FILE})
OFFERINGS_FILE = "offerings.yaml"
# How problems with offerings fetched from `offerings_url` are labelled.
OFFERINGS_API = "offerings API"
# How problems with offerings sent over the API (BW-130) are labelled.
SENT_OFFERINGS = "sent offerings"
# Reported when offerings_url is set but no body was passed in (the fetch failed).
NOT_FETCHED = f"{OFFERINGS_API}: no offerings were fetched from offerings_url"

_FIELD_MESSAGES = {
    "missing": "is missing",
    "extra_forbidden": "is not a field Wingman knows; check the spelling",
}


@dataclass(frozen=True)
class FolderFiles:
    """The knowledge folder's files as read from disk: their bytes, and why any could not be read.

    Kept by the holder, so a periodic offerings refresh rebuilds the knowledge from the files of
    the live version instead of whatever is on disk mid-edit."""

    folder: Path
    raw: dict[str, bytes]
    missing: tuple[str, ...] = ()
    unreadable: tuple[str, ...] = ()


def read_folder(folder: Path) -> FolderFiles:
    folder = Path(folder)
    raw: dict[str, bytes] = {}
    missing: list[str] = []
    unreadable: list[str] = []
    for name in FILES:
        try:
            raw[name] = (folder / name).read_bytes()
        except FileNotFoundError:
            missing.append(name)
        except OSError as exc:
            unreadable.append(f"{name}: could not be read ({exc.strerror})")
    return FolderFiles(folder, raw, tuple(missing), tuple(unreadable))


def file_version(content: bytes | None) -> str:
    """A short fingerprint of one file's bytes ("" for a missing file).

    The dashboard editor carries it from the file it opened, so a save can tell whether the file
    changed on disk in the meantime."""
    if content is None:
        return ""
    return hashlib.sha256(content).hexdigest()[:12]


def offerings_url(files: FolderFiles) -> str | None:
    """The `offerings_url` in settings.yaml, or None if there is none or the file doesn't load."""
    try:
        data = yaml.safe_load(files.raw["settings.yaml"].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, yaml.YAMLError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("offerings_url"):
        return None
    try:
        return BusinessSettings.model_validate(data).offerings_url
    except ValidationError:
        return None


def load_knowledge(folder: Path, offerings_json: bytes | None = None) -> Knowledge:
    return build_knowledge(read_folder(folder), offerings_json)


def build_knowledge(
    files: FolderFiles, offerings_json: bytes | None = None, *, sent: bytes | None = None
) -> Knowledge:
    """Validate the files, with the offerings taken from `offerings_json` (the body fetched from
    `offerings_url`) when settings.yaml sets one. With `sent` (the JSON list the business's own
    system sent), the offerings are those instead, whatever the folder says."""
    errors: list[str] = list(files.unreadable)
    raw = files.raw
    settings = _load_settings(raw, errors)
    from_api = sent is None and settings is not None and settings.offerings_url is not None

    for name in files.missing:
        if name in OPTIONAL_FILES or (name == OFFERINGS_FILE and (from_api or sent is not None)):
            continue
        errors.append(f"{name}: file is missing from {files.folder}")
    if from_api and OFFERINGS_FILE in raw:
        errors.append(
            f"{OFFERINGS_FILE}: settings.yaml sets offerings_url, which replaces this file; "
            "delete one of them"
        )

    business = _load_sections("business.md", raw, errors)
    offerings_tag = OFFERINGS_API
    if sent is not None:
        offerings, offerings_digest = _load_offerings_json(sent, errors, SENT_OFFERINGS)
        offerings_tag = SENT_OFFERINGS
    elif from_api:
        offerings, offerings_digest = _load_offerings_json(offerings_json, errors)
    else:
        offerings = _load_list(OFFERINGS_FILE, Offering, raw, errors)
        offerings_digest = None
    faqs = _load_list("faqs.yaml", Faq, raw, errors)
    policies = _load_sections("policies.md", raw, errors)
    categories = _load_list("categories.yaml", Category, raw, errors)
    templates = _load_list(TEMPLATES_FILE, Template, raw, errors)
    path = _load_path(raw, errors)
    signals = _load_list(SIGNALS_FILE, SignalDef, raw, errors) if SIGNALS_FILE in raw else None
    rules = _load_rules(raw, errors) if RULES_FILE in raw else None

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
        templates=templates,
        path=path,
        **({"signals": signals} if signals is not None else {}),
        rules=rules,
        version=_version(raw, offerings_digest, offerings_tag),
    )


def load_templates(content: bytes) -> list[Template]:
    """templates.yaml on its own, validated as the loader does. Raises ``KnowledgeError``."""
    errors: list[str] = []
    templates = _load_list(TEMPLATES_FILE, Template, {TEMPLATES_FILE: content}, errors)
    if errors:
        raise KnowledgeError(errors)
    return templates


def _version(
    raw: dict[str, bytes], offerings_digest: bytes | None, tag: str = OFFERINGS_API
) -> str:
    digest = hashlib.sha256()
    for name in FILES:
        if name not in raw:
            continue
        content = raw[name]
        digest.update(f"{name}\0{len(content)}\0".encode())
        digest.update(content)
    if offerings_digest is not None:
        # The fetched offerings are part of the version, so a draft's version names exactly the
        # offerings it was checked against. Hashed in a canonical form: a response that differs
        # only in spacing or key order is the same version.
        digest.update(f"{tag}\0{len(offerings_digest)}\0".encode())
        digest.update(offerings_digest)
    return digest.hexdigest()[:12]


def _load_offerings_json(
    body: bytes | None, errors: list[str], label: str = OFFERINGS_API
) -> tuple[list[Offering], bytes | None]:
    if body is None:
        errors.append(NOT_FETCHED)
        return [], None
    try:
        # Prices stay exact: 1499.99 is read as a Decimal, never a float.
        data = json.loads(body.decode("utf-8"), parse_float=Decimal)
    except UnicodeDecodeError:
        errors.append(f"{label}: the response is not UTF-8 text")
        return [], None
    except json.JSONDecodeError as exc:
        errors.append(
            f"{label}: the response is not valid JSON "
            f"(line {exc.lineno}, column {exc.colno}: {exc.msg})"
        )
        return [], None
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()
    if not isinstance(data, list):
        errors.append(f"{label}: should be a JSON list of offerings, [{{...}}, ...]")
        return [], canonical
    return _validate_entries(label, Offering, data, errors, "a JSON object"), canonical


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


def settings_of(raw: dict[str, bytes]) -> BusinessSettings | None:
    """settings.yaml of a set of files, or None when it doesn't parse."""
    return _load_settings(raw, [])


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


def _load_path(raw: dict[str, bytes], errors: list[str]) -> ConversionPath | None:
    ok, data = _parse_yaml(PATH_FILE, raw, errors)
    if not ok:
        return None
    if not isinstance(data, dict):
        errors.append(
            f"{PATH_FILE}: should be a set of 'field: value' lines "
            "(ending, confirmation_template, stages, ...)"
        )
        return None
    try:
        return ConversionPath.model_validate(data)
    except ValidationError as exc:
        errors.extend(_describe(PATH_FILE, "", exc))
        return None


def _load_rules(raw: dict[str, bytes], errors: list[str]) -> InterestRules | None:
    ok, data = _parse_yaml(RULES_FILE, raw, errors)
    if not ok:
        return None
    if not isinstance(data, dict):
        errors.append(f"{RULES_FILE}: should be a set of 'field: value' lines (rules, otherwise)")
        return None
    try:
        return InterestRules.model_validate(data)
    except ValidationError as exc:
        errors.extend(_describe(RULES_FILE, "", exc))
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

    return _validate_entries(name, model, data, errors, "a set of 'field: value' lines")


def _validate_entries[M: BaseModel](
    name: str, model: type[M], data: list[Any], errors: list[str], shape: str
) -> list[M]:
    items: list[M] = []
    for position, entry in enumerate(data, start=1):
        label = f"entry {position}"
        if isinstance(entry, dict) and "id" in entry:
            label += f" (id '{entry['id']}')"
        elif isinstance(entry, dict) and "name" in entry:
            label += f" (name '{entry['name']}')"
        if not isinstance(entry, dict):
            errors.append(f"{name}: {label} should be {shape}")
            continue
        try:
            items.append(model.model_validate(entry))
        except ValidationError as exc:
            errors.extend(_describe(name, f"{label}, ", exc))
    # Templates have no id: a name may repeat across languages (see check_templates).
    if items and hasattr(items[0], "id"):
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
