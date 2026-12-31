"""A workspace's Claude client (BW-125): whose key it calls with, and what happens around a call.

Which key pays is part of the client, so what is recorded about a call is the key it was really made
with, even when the settings change while Claude is answering. The key itself is never recorded,
logged or shown.
"""

import logging
from types import SimpleNamespace
from typing import Any, Literal, Protocol

import anthropic

log = logging.getLogger(__name__)

# The workspace's own key, or the host's (`.env`'s).
PaidBy = Literal["own", "host"]

# `DraftOutcome.error` for a draft not asked for, and the API's error code.
BUDGET_REACHED = "budget_reached"
# Why a person has the draft, and what a refused run or template draft says.
BUDGET_REASON = "Claude budget for this month reached"


class BudgetReached(Exception):
    """The workspace has spent its month's cap on the host's key, so Claude isn't asked."""

    def __init__(self) -> None:
        super().__init__(BUDGET_REASON)


class Account(Protocol):
    """What a client asks and tells about its calls (`core.claude_accounts.WorkspaceAccount`)."""

    def check(self) -> None:
        """Raise `BudgetReached` when the host's key may not be used now."""

    def refused(self) -> None:
        """Anthropic refused the workspace's own key."""

    def accepted(self) -> None:
        """Anthropic took the workspace's own key."""


class ClaudeClient:
    """An `anthropic.Anthropic` with who pays for it. Used like one."""

    def __init__(self, client: Any, paid_by: PaidBy, account: Account | None = None):
        self.inner = client
        self.paid_by: PaidBy = paid_by
        self._account = account
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def __getattr__(self, name: str) -> Any:
        if name == "inner":  # not set yet: nothing to pass on to
            raise AttributeError(name)
        return getattr(self.inner, name)

    def check(self) -> None:
        """To be called before each piece of work for Claude. Raises `BudgetReached`; never for a
        workspace's own key."""
        if self.paid_by == "host" and self._account is not None:
            self._account.check()

    def _create(self, **request: Any) -> Any:
        try:
            response = self.inner.beta.messages.create(**request)
        except anthropic.AuthenticationError:
            self._tell("refused")
            raise
        self._tell("accepted")
        return response

    def _tell(self, what: Literal["refused", "accepted"]) -> None:
        if self.paid_by != "own" or self._account is None:
            return
        try:
            getattr(self._account, what)()
        except Exception as error:
            # Never the reason a call fails, or its answer is lost.
            log.error("a Claude key's status wasn't kept: %s", type(error).__name__)


def check_budget(client: Any) -> None:
    """`client.check()`, for a client that may be a plain one (scripts, tests)."""
    if isinstance(client, ClaudeClient):
        client.check()


def payer(client: Any) -> PaidBy:
    return client.paid_by if isinstance(client, ClaudeClient) else "host"
