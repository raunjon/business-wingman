"""Refreshing templates.yaml from the WhatsApp account (BW-65).

Meta owns each template's text, status, category, buttons and variables; the owner (or the setup
agent) owns its purpose and where each variable's value comes from. A refresh takes Meta's side
fresh and carries the owner's side over, matching templates by name and language and variables
by part and key:

- a template new on Meta is added, with no purpose;
- one no longer on the account stays in the file with status `missing`, and is reported, so a
  purpose someone filled in isn't lost to a template paused for review or deleted by mistake;
- a new variable in a template that has a purpose gets the source `given` (supplied when sending)
  and is reported, so the file still passes its checks and the owner knows to look.

The file is rewritten from scratch (comments other than its heading are not kept). From the
dashboard it is saved through `KnowledgeHolder.save`, so it is checked with the other files,
kept as a version and goes live; from the CLI it is written to the folder, for the next Reload.
"""

import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import yaml
from pydantic import ValidationError

from wingman_leads.channels.whatsapp_templates import FetchedTemplates, TemplatesFetchError
from wingman_leads.knowledge.check import PATH_FILE, TEMPLATES_FILE, check_templates
from wingman_leads.knowledge.github import GitHubConflict, GitHubError
from wingman_leads.knowledge.holder import KnowledgeHolder
from wingman_leads.knowledge.loader import load_templates
from wingman_leads.knowledge.models import ConversionPath, KnowledgeError, Template

HEADING = """\
# Your WhatsApp templates, as Wingman last read them from Meta. A refresh rewrites this file:
# Meta's side (text, status, category, buttons, variables) is replaced, and each template's
# purpose and each variable's source are kept.
# purpose: welcome, payment_link, confirmation, reminder, follow_up, thank_you or other.
# header_media: for an image, video or document header, the https link to the file to send.
# source: lead.name, lead.phone, business.name, offering.name, offering.date, offering.time,
#   offering.location, offering.price, offering.payment_link, or given (supplied when sending).
"""


class TemplateSource(Protocol):
    """Where the account's templates come from (`MetaTemplates`; a fake in tests)."""

    def fetch(self) -> FetchedTemplates: ...


@dataclass
class RefreshReport:
    total: int = 0
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    # In the file but no longer on the account (now status `missing`).
    gone: list[str] = field(default_factory=list)
    # New variables of templates with a purpose, given the source `given`: "name (en): {{2}} in
    # the body".
    given: list[str] = field(default_factory=list)
    # On the account, but Wingman couldn't read them.
    skipped: list[str] = field(default_factory=list)
    # WhatsApp's list stopped before the end, so nothing was marked missing.
    incomplete: bool = False

    def summary(self) -> list[str]:
        """What the refresh did, a line per kind of change, for the CLI and the dashboard."""
        noun = "template" if self.total == 1 else "templates"
        lines = [f"{self.total} {noun} in templates.yaml."]
        for label, names in (
            ("Added", self.added),
            ("Changed on WhatsApp", self.changed),
            ("No longer on the account (kept, marked missing)", self.gone),
            ("New variables set to 'given'; check where their values come from", self.given),
            ("Couldn't read", self.skipped),
        ):
            if names:
                lines.append(f"{label}: {', '.join(names)}")
        if self.incomplete:
            lines.append(
                "WhatsApp's list was cut short, so not every template was read; "
                "none were marked missing. Refresh again later."
            )
        if len(lines) == 1:
            lines.append("Nothing changed on WhatsApp.")
        return lines


@dataclass(frozen=True)
class RefreshOutcome:
    ok: bool
    report: RefreshReport | None = None
    errors: list[str] = field(default_factory=list)
    version: str | None = None
    # In repo mode, the pull request the refresh opened or updated (BW-116); not live yet.
    pull: object | None = None
    # Why it was refused when not the checks: "github", "pending", "from_repo".
    code: str | None = None


REFRESH_KIND = "templates_refresh"


def merge(
    existing: list[Template],
    fetched: list[Template],
    *,
    unread: Iterable[str] = (),
    complete: bool = True,
    in_use: Iterable[str] = (),
) -> tuple[list[Template], RefreshReport]:
    """Meta's side from `fetched`, the owner's from `existing`. A template is only marked missing
    when the list is `complete` and it isn't among the `unread` ones ("name (language)") that
    Meta returned but Wingman couldn't read: those keep their last entry as it was.

    A template in use (it has a purpose, or its name is in `in_use`: the path sends it) needs a
    source for every variable, so a variable Meta adds to it gets `given`, and is reported."""
    report = RefreshReport(incomplete=not complete)
    fresh = {(t.name, t.language): t for t in fetched}
    unread = set(unread)
    in_use = set(in_use)
    merged: list[Template] = []
    for old in existing:
        new = fresh.pop((old.name, old.language), None)
        if new is None:
            if not complete or old.label in unread:
                merged.append(old)
                continue
            if old.status != "missing":
                report.gone.append(old.label)
            merged.append(old.model_copy(update={"status": "missing"}))
            continue
        kept = _carry_over(old, new, report, in_use)
        if _meta_side(kept) != _meta_side(old):
            report.changed.append(kept.label)
        merged.append(kept)
    for new in fetched:
        if (new.name, new.language) in fresh:
            report.added.append(new.label)
            sibling = next((t for t in existing if t.name == new.name and _in_use(t, in_use)), None)
            # A new language of a template in use is for the same thing: it takes the purpose,
            # and the sources of matching variables.
            merged.append(_carry_over(sibling, new, report, in_use) if sibling else new)
    report.total = len(merged)
    return merged, report


def _in_use(t: Template, in_use: set[str]) -> bool:
    return t.purpose is not None or t.name in in_use


def _carry_over(old: Template, new: Template, report: RefreshReport, in_use: set[str]) -> Template:
    sources = {(v.part, v.key): v.source for v in old.variables}
    needs_sources = _in_use(old, in_use)
    variables = []
    for v in new.variables:
        source = sources.get((v.part, v.key))
        if source is None and needs_sources:
            source = "given"
            where = v.part if v.part.startswith("button") else f"the {v.part}"
            report.given.append(f"{new.label}: {{{{{v.key}}}}} in {where}")
        variables.append(v.model_copy(update={"source": source}))
    # The media link only means something while the header is still media (BW-109).
    media = old.header_media if new.media_header else None
    return new.model_copy(
        update={"purpose": old.purpose, "header_media": media, "variables": variables}
    )


def _meta_side(t: Template) -> dict:
    data = t.model_dump(exclude={"purpose", "header_media"})
    for v in data["variables"]:
        v.pop("source")
    return data


def to_yaml(templates: list[Template]) -> bytes:
    entries = [_entry(t) for t in templates]
    body = (
        yaml.safe_dump(entries, sort_keys=False, allow_unicode=True, width=100) if entries else ""
    )
    return (HEADING + body).encode("utf-8")


def _entry(t: Template) -> dict:
    """One template as the file shows it: empty fields left out, except the two to fill in."""
    entry: dict = {
        "name": t.name,
        "language": t.language,
        "status": t.status,
        "category": t.category,
    }
    if t.meta_id is not None:
        entry["meta_id"] = t.meta_id
    entry["purpose"] = t.purpose
    if t.header_format is not None:
        entry["header_format"] = t.header_format
    if t.header_media is not None:
        entry["header_media"] = t.header_media
    if t.header:
        entry["header"] = t.header
    entry["body"] = t.body
    if t.footer:
        entry["footer"] = t.footer
    if t.buttons:
        entry["buttons"] = [b.model_dump(exclude_none=True) for b in t.buttons]
    if t.variables:
        entry["variables"] = [v.model_dump() for v in t.variables]
    return entry


def refresh_holder(holder: KnowledgeHolder, source: TemplateSource) -> RefreshOutcome:
    """Read the templates and save the merged file through the holder: checked with the other
    files, kept as a version, and live at once. Nothing changes if any step fails."""
    try:
        fetched = source.fetch()
    except TemplatesFetchError as exc:
        return RefreshOutcome(ok=False, errors=[str(exc)])
    try:
        content, opened = holder.read_change_file(REFRESH_KIND, TEMPLATES_FILE)
    except GitHubError as exc:
        code = "conflict" if isinstance(exc, GitHubConflict) else "github"
        return RefreshOutcome(ok=False, errors=[str(exc)], code=code)
    try:
        existing = load_templates(content) if content is not None else []
    except KnowledgeError as exc:
        return RefreshOutcome(ok=False, errors=exc.errors)
    path = holder.current.path
    merged, report = merge(
        existing,
        fetched.templates,
        unread=fetched.skipped,
        complete=fetched.complete,
        in_use=path.template_names if path is not None else (),
    )
    report.skipped = list(fetched.skipped)
    result = holder.write_change(
        REFRESH_KIND,
        TEMPLATES_FILE,
        to_yaml(merged),
        opened,
        "templates refreshed from WhatsApp",
        "Wingman read every message template on the WhatsApp account into templates.yaml "
        "(the Knowledge page's Refresh, the API or `wingman templates refresh`). Each "
        "template's purpose and variable sources are kept; templates gone from the account "
        "are marked missing.",
    )
    if not result.ok:
        return RefreshOutcome(ok=False, errors=result.errors, code=result.code)
    return RefreshOutcome(ok=True, report=report, version=result.version, pull=result.pull)


def refresh_folder(folder: Path, source: TemplateSource) -> RefreshReport:
    """Read the templates and write the merged templates.yaml into `folder` (for the CLI; a
    running Wingman uses it after Reload). Raises `TemplatesFetchError`, or `KnowledgeError` if
    the file there doesn't load or the merged one wouldn't pass its checks."""
    fetched = source.fetch()
    path = Path(folder) / TEMPLATES_FILE
    try:
        content: bytes | None = path.read_bytes()
    except FileNotFoundError:
        content = None
    existing = load_templates(content) if content is not None else []
    merged, report = merge(
        existing,
        fetched.templates,
        unread=fetched.skipped,
        complete=fetched.complete,
        in_use=_path_template_names(Path(folder)),
    )
    report.skipped = list(fetched.skipped)
    problems = check_templates(merged)
    if problems:
        raise KnowledgeError(problems)
    _write(path, to_yaml(merged))
    return report


def _path_template_names(folder: Path) -> list[str]:
    """The templates path.yaml in `folder` sends, or none when it is missing or doesn't load
    (`wingman check` reports that; the refresh still runs)."""
    try:
        data = yaml.safe_load((folder / PATH_FILE).read_text(encoding="utf-8"))
        return ConversionPath.model_validate(data).template_names
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, ValidationError):
        return []


def _write(path: Path, content: bytes) -> None:
    """Through a temp file renamed over the old one, so a reader never sees half a file."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(temp, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
