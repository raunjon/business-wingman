"""Forms for the knowledge YAML files (BW-60): rows of fields in, the same file written back out.

A form edits one file: offerings, FAQs and categories as a list of rows, settings as one row. The
file is read with a round-trip YAML parser and only the values the form changed are written back,
so comments, quoting and any field the form doesn't show (`currency_symbols`, `priority`) stay as
they were. A row keeps the position it had in the file (`orig`), so an existing row's id can't be
renamed: drafts cite it (`offering:ev1`) and those citations must still resolve.

Each row is checked against the same model the loader uses, and problems are reported by field so
the page can put them next to it. The whole folder is still checked on save by
`KnowledgeHolder.save`, exactly as for the text editor.
"""

import io
import re
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

import yaml
from pydantic import BaseModel, TypeAdapter, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from wingman_leads.knowledge.models import BusinessSettings, Category, Faq, Offering

Kind = Literal["text", "textarea", "select", "number", "url", "datetime", "checkbox", "int"]


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: Kind = "text"
    required: bool = False
    choices: tuple[str, ...] = ()
    hint: str = ""
    # For a link, what the browser checks as you type (the model checks again on save).
    pattern: str = "https://.+"
    pattern_hint: str = "A link starting with https://"


@dataclass(frozen=True)
class FormSpec:
    file: str
    title: str
    model: type[BaseModel]
    fields: tuple[Field, ...]
    is_list: bool = True
    id_prefix: str = ""  # a new row's suggested id is this plus a number
    row_name: str = "entry"


SPECS: dict[str, FormSpec] = {
    spec.file: spec
    for spec in (
        FormSpec(
            "offerings.yaml",
            "Offerings",
            Offering,
            (
                Field("id", "Id", required=True),
                Field("name", "Name", required=True),
                Field("status", "Status", "select", True, ("current", "upcoming", "past")),
                Field("starts_at", "Date and time", "datetime"),
                Field("location", "Place"),
                Field("price", "Price", "number"),
                Field("payment_link", "Payment link", "url", hint="https://…"),
                Field("details", "Details", "textarea"),
            ),
            id_prefix="offering-",
            row_name="offering",
        ),
        FormSpec(
            "faqs.yaml",
            "FAQs",
            Faq,
            (
                Field("id", "Id", required=True),
                Field("question", "Question", required=True),
                Field("answer", "Answer", "textarea", required=True),
            ),
            id_prefix="faq-",
            row_name="FAQ",
        ),
        FormSpec(
            "categories.yaml",
            "Categories",
            Category,
            (
                Field("id", "Id", required=True),
                Field("name", "Name"),
                Field("description", "Description", "textarea", required=True),
                Field("sensitive", "Sensitive: always goes to a person", "checkbox"),
            ),
            id_prefix="category-",
            row_name="category",
        ),
        FormSpec(
            "settings.yaml",
            "Settings",
            BusinessSettings,
            (
                Field("name", "Business name", required=True),
                Field("timezone", "Time zone", required=True, hint="e.g. Asia/Kolkata"),
                Field("currency", "Currency", required=True, hint="e.g. INR"),
                Field("bot_disclosure", "Disclosure to new leads", "textarea", required=True),
                Field("debounce_seconds", "Reply wait (seconds)", "int"),
                Field(
                    "offerings_url",
                    "Offerings URL",
                    "url",
                    hint="Leave blank to use offerings.yaml",
                    # As BusinessSettings allows: https, or http for a local test server.
                    pattern=r"(https://|http://(localhost|127\.0\.0\.1|\[::1\])([:/]|$)).*",
                    pattern_hint="A link starting with https:// (http:// only for localhost)",
                ),
            ),
            is_list=False,
        ),
    )
}


@dataclass
class Row:
    """One entry as the form shows it: its position in the file (None for a new row) and its
    values as text, as they go into and come back from the inputs."""

    orig: int | None
    values: dict[str, str]
    errors: dict[str, str] = field(default_factory=dict)  # field name -> problem
    problem: str = ""  # a problem not about one field

    @property
    def locked_id(self) -> bool:
        return self.orig is not None


# Pydantic error types for text that isn't a number.
_NUMBER_ERRORS = {"decimal_parsing", "int_parsing", "int_from_float", "decimal_type"}


class FormUnavailable(Exception):
    """The file can't be shown as a form (it doesn't parse, or isn't shaped as the form expects);
    it can still be edited as text."""


def _represent_decimal(representer: Any, value: Decimal) -> Any:
    # A plain number, written digit for digit (1499.99, not a float's nearest value).
    return representer.represent_scalar("tag:yaml.org,2002:float", format(value, "f"))


def _yaml() -> YAML:
    y = YAML()
    y.representer.add_representer(Decimal, _represent_decimal)
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=2, offset=0)
    return y


def parse(spec: FormSpec, content: bytes | None) -> Any:
    """The file as a round-trip document (comments kept), or an empty one for a missing file."""
    if not content or not content.strip():
        return CommentedSeq() if spec.is_list else CommentedMap()
    try:
        doc = _yaml().load(content.decode("utf-8"))
    except (UnicodeDecodeError, YAMLError, ValueError) as exc:
        problem = exc.__class__.__name__
        raise FormUnavailable(f"{spec.file} can't be read as YAML ({problem})") from None
    if doc is None:
        return CommentedSeq() if spec.is_list else CommentedMap()
    if spec.is_list:
        if not isinstance(doc, list) or not all(isinstance(e, dict) for e in doc):
            raise FormUnavailable(f"{spec.file} isn't a list of entries")
    elif not isinstance(doc, dict):
        raise FormUnavailable(f"{spec.file} isn't a set of 'field: value' lines")
    return doc


_BOOL = TypeAdapter(bool)


def _as_text(f: Field, value: Any, zone: tzinfo | None = None) -> str:
    if value is None:
        return ""
    if f.kind == "checkbox":
        # The loader's rules: "true", "yes" and 1 are sensitive too, so they show as ticked.
        try:
            return "on" if _BOOL.validate_python(value) else ""
        except ValidationError:
            return ""
    if f.kind == "datetime":
        return _local_time(value, zone)
    return str(value)


def _local_time(value: Any, zone: tzinfo | None) -> str:
    """A date and time as datetime-local wants it (YYYY-MM-DDTHH:MM). One with an offset is shown
    in the business's time zone, since a time without one is read in that zone when saved."""
    when = value
    if not isinstance(when, datetime):
        try:
            when = datetime.fromisoformat(str(value).strip())
        except ValueError:
            return str(value).strip().replace(" ", "T")[:16]
    if when.tzinfo is not None and zone is not None:
        when = when.astimezone(zone)
    return when.strftime("%Y-%m-%dT%H:%M")


def rows_of(spec: FormSpec, doc: Any, zone: tzinfo | None = None) -> list[Row]:
    entries = doc if spec.is_list else [doc]
    return [
        Row(i, {f.name: _as_text(f, entry.get(f.name), zone) for f in spec.fields})
        for i, entry in enumerate(entries)
    ]


def rows_from_form(spec: FormSpec, form: Any) -> list[Row]:
    """Rows from a posted form: `row` repeats once per row with its `orig` ("" for new), and each
    field is `f-<position>-<name>`."""
    rows = []
    for position, orig in enumerate(form.getlist("row")):
        values = {}
        for f in spec.fields:
            raw = form.get(f"f-{position}-{f.name}")
            if f.kind == "checkbox":
                values[f.name] = "on" if raw else ""
            else:
                values[f.name] = str(raw or "").replace("\r\n", "\n").strip()
        rows.append(Row(int(orig) if orig.isdigit() else None, values))
    if not spec.is_list and not rows:
        rows = [Row(0, {f.name: "" for f in spec.fields})]
    return rows


def suggest_id(spec: FormSpec, rows: list[Row]) -> str:
    taken = {r.values.get("id", "") for r in rows}
    n = len(rows) + 1
    while f"{spec.id_prefix}{n}" in taken:
        n += 1
    return f"{spec.id_prefix}{n}"


def new_row(spec: FormSpec, rows: list[Row]) -> Row:
    values = {f.name: "" for f in spec.fields}
    values["id"] = suggest_id(spec, rows)
    if "status" in values:
        values["status"] = "upcoming"
    return Row(None, values)


def _typed(f: Field, text: str) -> Any:
    """The value to write for a field, or None to leave it out of the file."""
    if f.kind == "checkbox":
        return True if text else None
    if text == "":
        return None
    if f.kind == "number":
        # Exact: a price never passes through a binary float.
        try:
            number = Decimal(text)
        except InvalidOperation:
            return text  # left as text: the model check reports it next to the field
        if not number.is_finite():
            return text
        return int(number) if re.fullmatch(r"-?\d+", text) else number
    if f.kind == "int":
        return int(text) if re.fullmatch(r"-?\d+", text) else text
    return text


def check(spec: FormSpec, rows: list[Row], doc: Any) -> bool:
    """Check each row against the model, putting each problem on its field. Also refuses a renamed
    existing id. True when no row has a problem."""
    ok = True
    entries = doc if spec.is_list else [doc]
    seen: dict[str, int] = {}
    for row in rows:
        row.errors, row.problem = {}, ""
        base = dict(entries[row.orig]) if row.orig is not None and row.orig < len(entries) else {}
        data = _merged(spec, base, row)
        if spec.is_list and row.orig is not None:
            original = str(base.get("id", ""))
            if row.values.get("id") != original:
                row.errors["id"] = f"An existing id can't be changed; drafts cite '{original}'"
                row.values["id"] = original
        try:
            spec.model.model_validate(data)
        except ValidationError as exc:
            for error in exc.errors():
                name = str(error["loc"][0]) if error["loc"] else ""
                message = error["msg"].removeprefix("Value error, ")
                if error["type"] == "missing":
                    message = "Fill this in"
                elif error["type"] in _NUMBER_ERRORS:
                    message = "Should be a number, like 1500"
                if name in {f.name for f in spec.fields}:
                    row.errors.setdefault(name, message)
                else:
                    row.problem = f"{name}: {message}" if name else message
        if spec.is_list:
            entry_id = row.values.get("id", "")
            if entry_id and entry_id in seen:
                row.errors.setdefault("id", f"'{entry_id}' is used by another row")
            seen[entry_id] = 1
        ok = ok and not row.errors and not row.problem
    return ok


def _merged(spec: FormSpec, base: dict, row: Row) -> dict:
    data = dict(base)
    for f in spec.fields:
        if f.name == "id" and row.orig is not None and "id" in base:
            continue
        value = _typed(f, row.values.get(f.name, ""))
        if value is None:
            data.pop(f.name, None)
        else:
            data[f.name] = value
    return data


def write(spec: FormSpec, rows: list[Row], doc: Any, zone: tzinfo | None = None) -> bytes:
    """The file with the rows' values, keeping comments and untouched values as they were."""
    if spec.is_list:
        out = CommentedSeq()
        # Comments before the first entry belong to the list, not to an entry.
        if getattr(doc, "ca", None) is not None:
            out.ca.comment = doc.ca.comment
        for row in rows:
            entry = doc[row.orig] if row.orig is not None else CommentedMap()
            _update(spec, entry, row, zone)
            out.append(entry)
        result: Any = out
    else:
        _update(spec, doc, rows[0], zone)
        result = doc
    if spec.is_list and not rows:
        return b"[]\n"
    buffer = io.StringIO()
    _yaml().dump(result, buffer)
    return buffer.getvalue().encode("utf-8")


def _update(spec: FormSpec, entry: CommentedMap, row: Row, zone: tzinfo | None) -> None:
    for f in spec.fields:
        if f.name == "id" and row.orig is not None:
            continue  # an existing id never changes
        old = entry.get(f.name)
        new = _typed(f, row.values.get(f.name, ""))
        if new is None:
            if f.name in entry:
                del entry[f.name]
            continue
        if _as_text(f, old, zone) == _as_text(f, new, zone) and f.name in entry:
            continue  # unchanged: keep the original scalar, its quoting and comment
        entry[f.name] = _as_loaded(f, new)


def _as_loaded(f: Field, value: Any) -> Any:
    """Quote text the loader (PyYAML, YAML 1.1) would otherwise read as something else: `Yes` and
    `No` are booleans there, `1500` a number. Dates stay plain, since the model reads either."""
    if not isinstance(value, str) or f.kind == "datetime":
        return value
    try:
        loaded = yaml.safe_load(value)
    except yaml.YAMLError:
        loaded = None
    if loaded == value and "\n" not in value:
        return value
    return DoubleQuotedScalarString(value)
