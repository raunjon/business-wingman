"""Turn a conversation into a structured draft, without ever losing the lead.

Every way the call can go wrong (a refusal, an answer of the wrong shape twice, an API error
or a timeout), and a call not made because the month's budget is spent (BW-125), comes back
as a ``DraftOutcome`` with ``result=None`` and the reason in ``error``; the worker then queues
the lead for a person. Nothing here raises for those.

Logs never include the conversation or the reply: only outcomes, token counts and error kinds.
"""

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

import anthropic
from pydantic import ValidationError

from wingman_leads.assistant.claude import BUDGET_REACHED, BudgetReached, check_budget, payer
from wingman_leads.assistant.models import DraftingChoice, supported_model
from wingman_leads.assistant.prompt import PROMPT_VERSION, build_system_prompt, build_user_turn
from wingman_leads.assistant.schema import DraftOutcome, DraftResult, HistoryItem, LeadStatus
from wingman_leads.core.spend import response_usage
from wingman_leads.knowledge.models import Knowledge

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000
# One retry when the answer doesn't match DraftResult; then a person takes over.
ATTEMPTS = 2


@runtime_checkable
class Drafter(Protocol):
    def draft(
        self,
        k: Knowledge,
        history: list[HistoryItem],
        now: datetime,
        offering_id: str | None = None,
        missing: list[str] | None = None,
        status: LeadStatus | None = None,
    ) -> DraftOutcome: ...


class ClaudeDrafter:
    """Drafts with the Claude API: structured output, a cached system prompt, and, on models
    that have them, server-side fallbacks so a safety refusal is retried on another model.

    ``choose`` gives the model and effort; it is asked once per draft, so a choice changed on
    the Settings page applies to the next draft without a restart.
    """

    def __init__(self, client: anthropic.Anthropic, choose: Callable[[], DraftingChoice]) -> None:
        self._client = client
        self._choose = choose

    def draft(
        self,
        k: Knowledge,
        history: list[HistoryItem],
        now: datetime,
        offering_id: str | None = None,
        missing: list[str] | None = None,
        status: LeadStatus | None = None,
    ) -> DraftOutcome:
        choice = self._choose()
        request = _request(choice, k, history, now, offering_id, missing, status)
        outcome = DraftOutcome(
            result=None,
            error=None,
            model=choice.model,
            prompt_version=PROMPT_VERSION,
            paid_by=payer(self._client),
        )
        try:
            check_budget(self._client)
        except BudgetReached:
            outcome.error = BUDGET_REACHED
            return outcome
        for attempt in range(1, ATTEMPTS + 1):
            try:
                response = self._client.beta.messages.create(**request)
            except anthropic.APIError as e:  # the SDK has already retried what it can
                outcome.error = f"api_error: {type(e).__name__}"
                log.warning("draft failed: %s (attempt %d)", outcome.error, attempt)
                return outcome

            _add_usage(outcome, response)
            outcome.model = getattr(response, "model", None) or choice.model

            if response.stop_reason == "refusal":
                details = getattr(response, "stop_details", None)
                category = getattr(details, "category", None)
                outcome.error = f"refusal: {category}" if category else "refusal"
                log.warning("draft refused: %s", outcome.error)
                return outcome

            result = _parse(response)
            if result is not None:
                outcome.result = result
                log.info(
                    "drafted (attempt %d, %d in, %d out, %d cache read, %d cache write)",
                    attempt,
                    outcome.input_tokens,
                    outcome.output_tokens,
                    outcome.cache_read_tokens,
                    outcome.cache_write_tokens,
                )
                return outcome
            log.warning(
                "draft didn't match the schema (attempt %d, stop_reason %s)",
                attempt,
                response.stop_reason,
            )

        outcome.error = "invalid_output"
        return outcome


def _request(
    choice: DraftingChoice,
    k: Knowledge,
    history: list[HistoryItem],
    now: datetime,
    offering_id: str | None,
    missing: list[str] | None = None,
    status: LeadStatus | None = None,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "model": choice.model,
        "max_tokens": MAX_TOKENS,
        # The knowledge is the same for every lead, so it is cached; the per-request
        # part (time, offering, status, conversation) comes after it in the user turn.
        "system": [
            {
                "type": "text",
                "text": build_system_prompt(k),
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [
            {
                "role": "user",
                "content": build_user_turn(
                    history, now, k.settings.timezone, offering_id, missing, status
                ),
            }
        ],
        "output_config": {
            "effort": choice.effort,
            "format": {"type": "json_schema", "schema": DraftResult.request_schema(k.signals)},
        },
    }
    model = supported_model(choice.model)
    if model is None or model.server_fallback:
        request["betas"] = [FALLBACK_BETA]
        request["fallbacks"] = "default"
    return request


def _parse(response: Any) -> DraftResult | None:
    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        return None
    try:
        return DraftResult.model_validate_json(text)
    except ValidationError:
        return None


def _add_usage(outcome: DraftOutcome, response: Any) -> None:
    """Every attempt is billed, so every attempt's tokens are counted."""
    usage = response.usage
    # Each response on its own too, so its spend is one call (BW-85).
    outcome.calls.append(response_usage(response, outcome.model))
    outcome.input_tokens += usage.input_tokens or 0
    outcome.output_tokens += usage.output_tokens or 0
    outcome.cache_read_tokens += getattr(usage, "cache_read_input_tokens", None) or 0
    outcome.cache_write_tokens += getattr(usage, "cache_creation_input_tokens", None) or 0


_HOLDING = DraftResult(
    categories=["other"],
    reply="Thanks! We'll get back to you shortly.",
    citations=[],
    confidence="low",
    needs_human=True,
    needs_human_reason="fake drafter",
    language="en",
)


class FakeDrafter:
    """For tests and ``DRAFTER=fake``: no API key, no network.

    Returns the queued items in order (a ``str`` becomes an outcome with that error, a
    ``DraftOutcome`` is returned as it is, e.g. with a model and tokens), then a holding draft
    that needs a person. Each call's ``history`` is kept in ``calls``.
    """

    def __init__(self, results: list[DraftResult | DraftOutcome | str]) -> None:
        self._queue = list(results)
        self.calls: list[list[HistoryItem]] = []
        # The offering each call was told (BW-74), and the facts the lead still needed (BW-79).
        self.offerings: list[str | None] = []
        self.missing: list[list[str] | None] = []
        # What the lead's status said (BW-93): None when the worker had nothing to tell.
        self.statuses: list[LeadStatus | None] = []

    def draft(
        self,
        k: Knowledge,
        history: list[HistoryItem],
        now: datetime,
        offering_id: str | None = None,
        missing: list[str] | None = None,
        status: LeadStatus | None = None,
    ) -> DraftOutcome:
        self.calls.append(history)
        self.offerings.append(offering_id)
        self.missing.append(missing)
        self.statuses.append(status)
        item = self._queue.pop(0) if self._queue else _HOLDING
        if isinstance(item, DraftOutcome):
            return item
        if isinstance(item, str):
            return DraftOutcome(
                result=None, error=item, model="fake", prompt_version=PROMPT_VERSION
            )
        return DraftOutcome(result=item, error=None, model="fake", prompt_version=PROMPT_VERSION)
