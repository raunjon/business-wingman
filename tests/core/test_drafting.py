import pytest

from wingman_leads.assistant.models import CHEAPEST, SUPPORTED_MODELS, DraftingChoice
from wingman_leads.core.drafting import current_choice, save_choice
from wingman_leads.db.models import DraftingSetting
from wingman_leads.settings import Settings


def settings(**overrides) -> Settings:
    return Settings(dashboard_password="pw", session_secret="s", _env_file=None, **overrides)


def test_cheapest_is_haiku():
    assert CHEAPEST.id == "claude-haiku-5-5"
    assert all(CHEAPEST.output_price <= m.output_price for m in SUPPORTED_MODELS)


def test_no_choice_and_no_env_model_uses_the_cheapest(session):
    assert current_choice(session, settings()) == DraftingChoice("claude-haiku-5-5", "medium")


def test_env_model_is_the_starting_value(session):
    s = settings(wingman_model="claude-opus-5-5", wingman_effort="high")
    assert current_choice(session, s) == DraftingChoice("claude-opus-5-5", "high")


def test_saved_choice_wins_over_env_and_can_change(session, now):
    s = settings(wingman_model="claude-opus-5-5")

    save_choice(session, "claude-sonnet-5-5", "low", now=now)
    assert current_choice(session, s) == DraftingChoice("claude-sonnet-5-5", "low")

    save_choice(session, "claude-haiku-5-5", "high", now=now)
    assert current_choice(session, s) == DraftingChoice("claude-haiku-5-5", "high")
    assert session.query(DraftingSetting).count() == 1


@pytest.mark.parametrize(
    ("model", "effort"),
    [("gpt-5", "medium"), ("", "medium"), ("claude-opus-5-5", "max"), ("claude-opus-5-5", "")],
)
def test_only_supported_models_and_efforts_can_be_saved(session, now, model, effort):
    with pytest.raises(ValueError):
        save_choice(session, model, effort, now=now)
    assert session.get(DraftingSetting, 1) is None


def test_a_stored_model_no_longer_supported_falls_back_to_the_starting_value(session, now):
    session.add(DraftingSetting(id=1, model="claude-retired", effort="low", changed_at=now))
    session.commit()

    assert current_choice(session, settings()).model == CHEAPEST.id
