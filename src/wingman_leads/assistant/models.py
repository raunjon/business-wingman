"""The Claude models Wingman can draft with, and the one it starts on.

Prices are the Claude API's list prices in US dollars per million tokens (prompts up to 100K
tokens, which every draft is). They are shown on the Settings page so the owner can see what a
choice costs, and they pick the default: the cheapest model.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

Effort = Literal["low", "medium", "high"]
EFFORTS: tuple[Effort, ...] = ("low", "medium", "high")


@dataclass(frozen=True)
class ClaudeModel:
    id: str
    name: str
    input_price: Decimal
    output_price: Decimal
    # Whether the API can retry a safety refusal on another model (`fallbacks: "default"`).
    # Claude Haiku 5.5 has none, so its requests don't ask for one.
    server_fallback: bool


@dataclass(frozen=True)
class DraftingChoice:
    """The model and effort one draft is written with."""

    model: str
    effort: Effort


# Cheapest first, the order the Settings page lists them in.
SUPPORTED_MODELS: tuple[ClaudeModel, ...] = (
    ClaudeModel("claude-haiku-5-5", "Claude Haiku 5.5", Decimal("0.10"), Decimal("0.50"), False),
    ClaudeModel("claude-sonnet-5-5", "Claude Sonnet 5.5", Decimal("2"), Decimal("10"), True),
    ClaudeModel("claude-opus-5-5", "Claude Opus 5.5", Decimal("4"), Decimal("20"), True),
)

CHEAPEST: ClaudeModel = min(SUPPORTED_MODELS, key=lambda m: (m.output_price, m.input_price))


def supported_model(model_id: str) -> ClaudeModel | None:
    return next((m for m in SUPPORTED_MODELS if m.id == model_id), None)


def model_label(model_id: str) -> str:
    """The model's name for people, or the id itself for one that isn't listed (`fake`)."""
    model = supported_model(model_id)
    return model.name if model else model_id
