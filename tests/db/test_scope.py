"""Every business table belongs to a workspace, and every query and insert says which (BW-119)."""

import ast
from pathlib import Path

import pytest
from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

import wingman_leads
from wingman_leads.db.base import Base
from wingman_leads.db.models import CategorySetting, Lead, Message
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace, get_in_workspace

OTHER = 2
SRC = Path(wingman_leads.__file__).parent
MODELS = {m.class_.__name__: m.class_ for m in Base.registry.mappers}
# The tables that hold no business data: the workspaces themselves.
NOT_BUSINESS = {"Workspace"}


def unscoped(models) -> list[str]:
    """The business models without a required, indexed `workspace_id`."""
    bad = []
    for name, model in models.items():
        if name in NOT_BUSINESS:
            continue
        table = model.__table__
        column = table.c.get("workspace_id")
        leading = [next(iter(i.columns), None) for i in (*table.indexes, table.primary_key)]
        if column is None or column.nullable or not any(c is column for c in leading):
            bad.append(name)
    return sorted(bad)


def test_every_business_table_has_a_workspace():
    assert unscoped(MODELS) == []


def test_a_table_added_without_a_workspace_is_caught():
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    class Scratch(DeclarativeBase):
        pass

    class Note(Scratch):
        __tablename__ = "notes"
        id: Mapped[int] = mapped_column(primary_key=True)

    assert unscoped({"Note": Note}) == ["Note"]


# ---------------------------------------------------------------- every call site


QUERIES = {"select", "update", "delete", "exists"}


def problems_in(source: str, where: str) -> list[str]:
    """Queries on a business model not given to `for_workspace`, rows got by key without
    `get_in_workspace`, and inserts that don't set `workspace_id`."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    business = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "wingman_leads.db.models"
        for alias in node.names
        if alias.name in MODELS and alias.name not in NOT_BUSINESS
    }
    if not business:
        return []

    def called(node: ast.AST) -> str | None:
        ok = isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        return node.func.id if ok else None

    def on_subqueries_only(call: ast.Call) -> bool:
        """`select(ranked.c.lead_id)`: columns of a query that was scoped itself, or a scoped
        `exists` or scalar subqueries."""

        def plain(node: ast.AST) -> bool:
            start = node  # of a chain: for_workspace(...).where(...)
            while isinstance(start, ast.Call) and isinstance(start.func, ast.Attribute):
                start = start.func.value
            if called(start) == "for_workspace":
                return True
            if isinstance(node, ast.Name) and node.id in business:
                return False
            return all(plain(child) for child in ast.iter_child_nodes(node))

        columns = [n for a in call.args for n in ast.walk(a) if isinstance(n, ast.Attribute)]
        has_scoped = any(called(n) == "for_workspace" for a in call.args for n in ast.walk(a))
        on_columns = any(n.attr == "c" for n in columns)
        counted = isinstance(parents[call], ast.Attribute) and parents[call].attr == "select_from"
        sources = parents[parents[call]].args if counted else []
        return all(map(plain, [*call.args, *sources])) and (has_scoped or on_columns or counted)

    def on_workspaces_only(call: ast.Call) -> bool:
        """`select(Workspace).where(...)`: the list of workspaces, with no business model anywhere
        in the statement."""
        whole = call
        while isinstance(parents[whole], ast.Attribute) and isinstance(
            parents[parents[whole]], ast.Call
        ):
            whole = parents[parents[whole]]
        names = {n.id for n in ast.walk(whole) if isinstance(n, ast.Name)}
        return "Workspace" in names and not names & business

    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = called(node)
        keywords = {k.arg for k in node.keywords}
        at = f"{where}:{node.lineno}"
        if name in QUERIES:
            parent = parents[node]
            scoped = called(parent) == "for_workspace" and parent.args[0] is node
            if not (scoped or on_subqueries_only(node) or on_workspaces_only(node)):
                found.append(f"{at} {name}() without for_workspace")
        elif name in business and "workspace_id" not in keywords:
            found.append(f"{at} {name}() without workspace_id")
        elif name == "insert":
            values = parents[parents[node]]
            if "workspace_id" not in {k.arg for k in getattr(values, "keywords", [])}:
                found.append(f"{at} insert() without workspace_id")
        elif (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in business
        ):
            found.append(f"{at} .get({node.args[0].id}) without get_in_workspace")
    return found


def test_every_query_and_insert_names_its_workspace():
    found = []
    for path in sorted(SRC.rglob("*.py")):
        if "migrations" not in path.parts:
            found += problems_in(path.read_text(encoding="utf-8"), str(path.relative_to(SRC)))
    assert found == []


@pytest.mark.parametrize(
    "line",
    [
        "session.scalar(select(Lead).where(Lead.id == 1))",
        "session.scalar(select(func.count()).where(Lead.id == 1))",
        "session.scalar(select(func.count()).select_from(Lead))",
        "session.execute(update(Lead).values(stage='x'))",
        "session.get(Lead, 1)",
        "select(Workspace.id).join(Lead, Lead.workspace_id == Workspace.id)",
        "select(Workspace.id, Lead.id)",
        "Lead(channel='simulator', external_id='a')",
        "connection.execute(insert(Lead).values(channel='simulator'))",
        "select(for_workspace(select(Lead.id), Lead, 1).scalar_subquery(), Lead.stage)",
    ],
)
def test_an_unscoped_call_is_caught(line):
    source = f"from wingman_leads.db.models import Lead\n{line}\n"
    assert len(problems_in(source, "x.py")) == 1


# ---------------------------------------------------------------- the helpers


def lead(session, workspace_id: int, external_id: str = "+911234") -> Lead:
    row = Lead(workspace_id=workspace_id, channel="whatsapp", external_id=external_id)
    session.add(row)
    session.flush()
    return row


def test_the_same_number_can_be_a_lead_in_two_workspaces(session):
    ours, theirs = lead(session, DEFAULT_WORKSPACE_ID), lead(session, OTHER)
    assert ours.id != theirs.id

    with pytest.raises(IntegrityError):
        lead(session, OTHER)


def test_ids_and_settings_are_unique_within_a_workspace(session):
    for workspace_id in (DEFAULT_WORKSPACE_ID, OTHER):
        row = lead(session, workspace_id)
        session.add(
            Message(
                workspace_id=workspace_id,
                lead_id=row.id,
                channel="whatsapp",
                external_id="m1",
                direction="in",
                kind="text",
                sender="lead",
            )
        )
        session.add(CategorySetting(workspace_id=workspace_id, category_id="price", mode="auto"))
    session.flush()

    session.add(CategorySetting(workspace_id=OTHER, category_id="price", mode="approval"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_for_workspace_scopes_each_kind_of_statement(session):
    ours, theirs = lead(session, DEFAULT_WORKSPACE_ID), lead(session, OTHER)

    assert session.scalars(for_workspace(select(Lead), Lead, OTHER)).all() == [theirs]
    assert session.scalar(for_workspace(select(func.count()), Lead, OTHER)) == 1
    other = aliased(Lead)
    twin = for_workspace(exists(), other, OTHER).where(other.external_id == Lead.external_id)
    assert session.scalars(for_workspace(select(Lead), Lead, 1).where(twin)).all() == [ours]
    session.execute(for_workspace(update(Lead), Lead, OTHER).values(stage="moved"))
    session.expire_all()
    assert (ours.stage, theirs.stage) == (None, "moved")


def test_a_row_of_another_workspace_is_not_got_by_its_key(session):
    theirs = lead(session, OTHER)

    assert get_in_workspace(session, Lead, theirs.id, DEFAULT_WORKSPACE_ID) is None
    assert get_in_workspace(session, Lead, theirs.id, OTHER) is theirs
    assert get_in_workspace(session, Lead, 999, OTHER) is None
