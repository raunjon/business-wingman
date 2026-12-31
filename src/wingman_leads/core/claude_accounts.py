"""Each workspace's Claude account (BW-125): the monthly cap on what it spends on the host's key,
and whether Anthropic takes its own.

**The cap** is the workspace's `HOST_KEY_MONTHLY_CAP_USD`, over the UTC month, against the list
price of the calls recorded as paid by the host (`claude_calls`). It is read before each draft,
opening line, setup run and template draft, so changing it, or setting an own key, applies to the
next one. It is a soft stop, not a reservation: a call's cost is known only once it has answered, so
two drafts written at once just under the cap both go through, a setup run that has started
finishes, and a model with no list price doesn't count.

The first time in a month it stops a call, the workspace gets one alert and one
`workspace.budget_reached` event, written in the same commit as the mark that it was told.

**An own key Anthropic refuses** (401) gets one alert, and shows in `GET /api/settings` until the
key is changed or taken again. The host's key is never used instead. What is kept is a digest of the
refused key, to tell it from the one that replaces it.
"""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from pydantic import SecretStr
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from wingman_leads.assistant.claude import BUDGET_REASON, BudgetReached, PaidBy
from wingman_leads.core.events import emit_global
from wingman_leads.core.workspace_settings import WorkspaceSettings
from wingman_leads.db.models import ClaudeAccount, ClaudeCall
from wingman_leads.db.scope import DEFAULT_WORKSPACE_ID, for_workspace
from wingman_leads.notify.base import Notifier

log = logging.getLogger(__name__)

TITLE = "Wingman: Claude"
BUDGET_ALERT = f"{BUDGET_REASON}: replies wait for you until next month, or a higher cap"
KEY_REFUSED_ALERT = (
    "Anthropic refused this workspace's own API key: replies wait for you until it is replaced"
)


def month_of(at: datetime | date) -> date:
    """The first day of the (UTC) month."""
    return date(at.year, at.month, 1)


def next_month(month: date) -> date:
    return date(month.year + month.month // 12, month.month % 12 + 1, 1)


@dataclass
class Paid:
    """The Claude calls one of the two keys paid for."""

    claude_calls: int = 0
    # At list price; `unpriced` counts the calls on a model without one.
    cost_usd: float = 0.0
    unpriced: int = 0


def month_spend(session: Session, workspace_id: int, month: date) -> dict[PaidBy, Paid]:
    """The workspace's Claude spend in the month, by who paid."""
    spent: dict[PaidBy, Paid] = dict(own=Paid(), host=Paid())
    query = (
        for_workspace(
            select(
                ClaudeCall.paid_by,
                func.count(),
                func.sum(ClaudeCall.cost_usd),
                func.count(ClaudeCall.cost_usd),
            ),
            ClaudeCall,
            workspace_id,
        )
        .where(ClaudeCall.day >= month, ClaudeCall.day < next_month(month))
        .group_by(ClaudeCall.paid_by)
    )
    for paid_by, calls, cost, priced in session.execute(query):
        # Rounded, so a sum of floats can't end a hair under the cap it reached.
        spent[paid_by] = Paid(calls, round(float(cost or 0), 9), calls - priced)
    return spent


def own_key(
    settings: WorkspaceSettings, session: Session, workspace_id: int
) -> tuple[SecretStr | None, float | None]:
    """The workspace's own key (None: the host's is used) and its cap on the host's. For the
    default workspace, the key in `.env` is the host's, and only one stored for it is its own."""
    ours = settings.resolve(session, workspace_id)
    own = ours.anthropic_api_key
    if workspace_id == DEFAULT_WORKSPACE_ID and "anthropic_api_key" not in settings.stored_names:
        own = None
    return own, ours.host_key_monthly_cap_usd


def digest(key: SecretStr) -> str:
    return hashlib.sha256(key.get_secret_value().encode()).hexdigest()


@dataclass(frozen=True)
class AccountStatus:
    paid_by: PaidBy
    # When Anthropic refused the own key there is now; None when it didn't.
    key_refused_at: datetime | None
    monthly_cap_usd: float | None
    host_spend_usd: float
    budget_reached: bool


def status(
    session: Session, settings: WorkspaceSettings, workspace_id: int, now: datetime
) -> AccountStatus:
    own, cap = own_key(settings, session, workspace_id)
    row = _row(session, workspace_id)
    refused = own is not None and row is not None and row.refused_key == digest(own)
    spent = month_spend(session, workspace_id, month_of(now))["host"].cost_usd
    return AccountStatus(
        paid_by="host" if own is None else "own",
        key_refused_at=row.refused_at if refused else None,
        monthly_cap_usd=cap,
        host_spend_usd=spent,
        budget_reached=own is None and cap is not None and spent >= cap,
    )


@dataclass(frozen=True)
class WorkspaceAccount:
    """An `assistant.claude.Account`: what the workspace's client asks and tells. Each call opens
    its own short session, so nothing is held open while Claude is called."""

    workspace_id: int
    sessions: sessionmaker[Session]
    settings: WorkspaceSettings
    notifier: Callable[[], Notifier]
    clock: Callable[[], datetime]
    base_url: str
    # The own key the client was made with; None on the host's.
    key: SecretStr | None = None

    def check(self) -> None:
        now = self.clock()
        month = month_of(now)
        with self.sessions() as session:
            _, cap = own_key(self.settings, session, self.workspace_id)
            if cap is None:
                return
            spent = month_spend(session, self.workspace_id, month)["host"].cost_usd
            if spent < cap:
                return
            first = self._mark(
                session,
                or_(ClaudeAccount.budget_month.is_(None), ClaudeAccount.budget_month != month),
                budget_month=month,
            )
            if first:
                emit_global(
                    session,
                    "workspace.budget_reached",
                    dict(month=month.strftime("%Y-%m"), cap_usd=cap, spent_usd=spent),
                    now,
                    workspace_id=self.workspace_id,
                )
            session.commit()
        if first:
            log.warning("workspace %d: Claude budget for the month reached", self.workspace_id)
            self._alert(BUDGET_ALERT)
        raise BudgetReached

    def refused(self) -> None:
        refused = digest(self.key)
        with self.sessions() as session:
            own, _ = own_key(self.settings, session, self.workspace_id)
            if own is None or digest(own) != refused:
                return  # changed since the call was made: nothing to say about the new one
            first = self._mark(
                session,
                or_(ClaudeAccount.refused_key.is_(None), ClaudeAccount.refused_key != refused),
                refused_key=refused,
                refused_at=self.clock(),
            )
            session.commit()
        if first:
            log.warning("workspace %d: Anthropic refused its own key", self.workspace_id)
            self._alert(KEY_REFUSED_ALERT)

    def accepted(self) -> None:
        with self.sessions() as session:
            row = _row(session, self.workspace_id)
            taken = digest(self.key)
            if row is None or row.refused_key != taken:
                return
            self._mark(
                session, ClaudeAccount.refused_key == taken, refused_key=None, refused_at=None
            )
            session.commit()

    def _mark(self, session: Session, when, **values) -> bool:
        """Set the row's marks if `when` still holds: one statement decides, so of two calls at
        once only one is the first. Not committed."""
        if _row(session, self.workspace_id) is None:
            session.add(ClaudeAccount(workspace_id=self.workspace_id))
            try:
                session.commit()
            except IntegrityError:  # another call made it first
                session.rollback()
        changed = session.execute(
            for_workspace(update(ClaudeAccount), ClaudeAccount, self.workspace_id)
            .where(when)
            .values(revision=ClaudeAccount.revision + 1, **values)
            .execution_options(synchronize_session=False)
        )
        return changed.rowcount == 1

    def _alert(self, body: str) -> None:
        try:
            self.notifier().notify(TITLE, body, f"{self.base_url.rstrip('/')}/settings")
        except Exception as error:
            log.error("a Claude alert wasn't sent: %s", type(error).__name__)


def _row(session: Session, workspace_id: int) -> ClaudeAccount | None:
    return session.scalar(for_workspace(select(ClaudeAccount), ClaudeAccount, workspace_id))
