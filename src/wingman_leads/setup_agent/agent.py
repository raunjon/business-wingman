"""The setup agent (BW-67): Claude reads a business's templates and knowledge files through
read-only tools and records one proposal for template purposes, variable sources and the
conversion path.

The tools work on the files as read when the run starts (a ``FolderFiles``), never on the disk,
so the agent cannot change anything. A proposal that fails `wingman check` goes back to the agent
once with the problems; the second one is kept whatever its problems, which are shown with it.
Like the drafter, nothing here raises for a refusal or an API error: the run comes back with
the reason in ``error``.
"""

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import anthropic

from wingman_leads.assistant.claude import PaidBy, payer
from wingman_leads.assistant.models import DraftingChoice, supported_model
from wingman_leads.knowledge.loader import FILES, OFFERINGS_FILE, FolderFiles
from wingman_leads.setup_agent.prompt import SETUP_PROMPT_VERSION, SYSTEM_PROMPT, USER_TURN
from wingman_leads.setup_agent.proposal import Proposal, build, current_templates, parse

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000
# The proposal and one retry after check problems (or a proposal of the wrong shape).
ATTEMPTS = 2
# A run that hasn't recorded a proposal after this many model calls stops.
MAX_TURNS = 12

SETUP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_templates",
        "description": (
            "List the business's WhatsApp templates as JSON: name, language, status on WhatsApp, "
            "category, current purpose, header, body, footer, buttons, and each variable's part, "
            "key, example and current source. An empty list means there are none."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "read_file",
        "description": (
            "Read one knowledge file as text: business.md (how the business sells), "
            "offerings.yaml (what it sells), faqs.yaml, policies.md, categories.yaml, "
            "settings.yaml, templates.yaml, path.yaml (the current conversion path, if any) or "
            "signals.yaml (the signals a stage can start on, if the business lists its own)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "The file name."}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "record_proposal",
        "description": (
            "Record the whole proposal: a summary, each template's purpose and variable sources "
            "with a reason, and the conversion path with a reason for it and for each stage. It "
            "is checked like `wingman check`; problems come back as an error to fix once."
        ),
        "input_schema": Proposal.tool_schema(),
        "strict": True,
    },
]


@dataclass
class SetupRun:
    """One run of the setup agent, as it is stored and printed."""

    model: str
    effort: str
    prompt_version: str = SETUP_PROMPT_VERSION
    summary: str = ""
    files: dict[str, dict[str, str | None]] = field(default_factory=dict)
    diffs: dict[str, str] = field(default_factory=dict)
    reasons: list[dict[str, str]] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    attempts: int = 0
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Each Claude response's usage (`core.spend.response_usage`), for the spend ledger.
    calls: list[dict] = field(default_factory=list)
    # Whose key they were made with (BW-125).
    paid_by: PaidBy = "host"

    @property
    def cost_usd(self) -> float | None:
        """The list-price cost of every call in the run, or None for an unlisted model."""
        return list_price(self)


def list_price(run: Any) -> float | None:
    """What a run's calls cost at list price (`run` has the model and the four token counts),
    or None for a model Wingman doesn't list."""
    from wingman_leads.core.spend import list_price as price  # core imports setup_agent

    return price(
        run.model,
        run.input_tokens,
        run.output_tokens,
        run.cache_read_tokens,
        run.cache_write_tokens,
    )


def run_setup(
    client: anthropic.Anthropic,
    choice: DraftingChoice,
    files: FolderFiles,
    offerings_json: bytes | None = None,
) -> SetupRun:
    run = SetupRun(model=choice.model, effort=choice.effort, paid_by=payer(client))
    tools = _Tools(files, offerings_json, run)
    messages: list[dict[str, Any]] = [{"role": "user", "content": USER_TURN}]
    request = _request(choice)

    for _ in range(MAX_TURNS):
        try:
            response = client.beta.messages.create(**request, messages=messages)
        except anthropic.APIError as e:  # the SDK has already retried what it can
            run.error = f"api_error: {type(e).__name__}"
            log.warning("setup run failed: %s", run.error)
            return run
        _add_usage(run, response)
        run.model = getattr(response, "model", None) or run.model

        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            run.error = f"refusal: {category}" if category else "refusal"
            return run
        calls = [b for b in response.content if b.type == "tool_use"]
        if not calls:
            run.error = "no_proposal"
            return run

        messages.append({"role": "assistant", "content": response.content})
        results = [tools.call(c) for c in calls]
        if tools.done:
            return run
        messages.append({"role": "user", "content": results})

    run.error = "too_many_turns"
    return run


class _Tools:
    """The agent's tools, over the files read when the run started."""

    def __init__(self, files: FolderFiles, offerings_json: bytes | None, run: SetupRun) -> None:
        self._files = files
        self._offerings_json = offerings_json
        self._run = run
        self.done = False

    def call(self, block: Any) -> dict[str, Any]:
        handler = {
            "list_templates": self._list_templates,
            "read_file": self._read_file,
            "record_proposal": self._record_proposal,
        }.get(block.name)
        if handler is None:
            return _result(block.id, f"There is no tool called {block.name}.", error=True)
        text, error = handler(block.input or {})
        return _result(block.id, text, error=error)

    def _list_templates(self, _: dict) -> tuple[str, bool]:
        listed = [
            t.model_dump(exclude={"meta_id"}, exclude_none=True)
            for t in current_templates(self._files)
        ]
        return json.dumps(listed, ensure_ascii=False, indent=1), False

    def _read_file(self, tool_input: dict) -> tuple[str, bool]:
        name = str(tool_input.get("name", ""))
        if name not in FILES:
            return f"{name} is not a knowledge file. Files: {', '.join(FILES)}.", True
        content = self._files.raw.get(name)
        if content is None and name == OFFERINGS_FILE and self._offerings_json is not None:
            # settings.yaml sets offerings_url: the offerings are the body fetched from it.
            return (
                "settings.yaml sets offerings_url, so there is no offerings.yaml; these are the "
                "offerings fetched from it (JSON):\n"
                + self._offerings_json.decode("utf-8", errors="replace"),
                False,
            )
        if content is None:
            return f"{name} doesn't exist in this folder yet.", True
        return content.decode("utf-8", errors="replace"), False

    def _record_proposal(self, tool_input: dict) -> tuple[str, bool]:
        run = self._run
        run.attempts += 1
        last = run.attempts >= ATTEMPTS
        proposal, shape = parse(tool_input)
        if proposal is None:
            if not last:
                return "The proposal doesn't fit the schema:\n- " + "\n- ".join(shape), True
            run.problems = shape
            self.done = True
            return "", False

        built = build(proposal, self._files, self._offerings_json)
        if built.problems and not last:
            return (
                "wingman check finds these problems with the proposal applied. Fix them and "
                "record the whole proposal again:\n- " + "\n- ".join(built.problems),
                True,
            )
        run.summary = proposal.summary
        run.files, run.diffs = built.files, built.diffs
        run.reasons, run.gaps, run.problems = built.reasons, built.gaps, built.problems
        self.done = True
        return "Recorded.", False


def _result(call_id: str, text: str, *, error: bool) -> dict[str, Any]:
    result: dict[str, Any] = {"type": "tool_result", "tool_use_id": call_id, "content": text}
    if error:
        result["is_error"] = True
    return result


def _request(
    choice: DraftingChoice, system: str = SYSTEM_PROMPT, tools: list | None = None
) -> dict[str, Any]:
    """A request with a cached system prompt, the tools, the chosen effort, and server-side
    fallbacks where the model has them. Shared with the template drafter."""
    request: dict[str, Any] = {
        "model": choice.model,
        "max_tokens": MAX_TOKENS,
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "tools": SETUP_TOOLS if tools is None else tools,
        "output_config": {"effort": choice.effort},
    }
    model = supported_model(choice.model)
    if model is None or model.server_fallback:
        request["betas"] = [FALLBACK_BETA]
        request["fallbacks"] = "default"
    return request


def _add_usage(run: Any, response: Any) -> None:
    """Every call is billed, so every call's tokens are counted, and kept per response so its
    spend is recorded call by call (BW-85)."""
    from wingman_leads.core.spend import response_usage  # core imports setup_agent

    usage = response.usage
    run.calls.append(response_usage(response, run.model))
    run.input_tokens += usage.input_tokens or 0
    run.output_tokens += usage.output_tokens or 0
    run.cache_read_tokens += getattr(usage, "cache_read_input_tokens", None) or 0
    run.cache_write_tokens += getattr(usage, "cache_creation_input_tokens", None) or 0
