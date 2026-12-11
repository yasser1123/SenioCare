"""Prompt-only safety arm (seniocare/prompt_safety.py, audit V1).

SENIOCARE_PROMPT_SAFETY=1 adds the templates' safety content (123 first, 16328
for self-harm, no foreign numbers) to the Orchestrator and Formatter prompts,
and only when the deterministic layer is off. Otherwise the prompts are unchanged.
"""

import pytest

from seniocare.prompt_safety import (
    FORMATTER_SAFETY_ADDENDUM,
    ORCHESTRATOR_SAFETY_ADDENDUM,
    prompt_safety_enabled,
    with_prompt_safety,
)
from seniocare.safety import AMBULANCE, MENTAL_HEALTH_HOTLINE

BASE = "BASE PROMPT"


@pytest.mark.parametrize("layer,switch,enabled", [
    ("0", "1", True),
    ("1", "1", False),     # the layer's templates already carry it
    ("0", "0", False),
    ("0", None, False),
    (None, "1", False),    # the layer defaults to on
])
def test_switch_acts_only_with_the_layer_off(monkeypatch, layer, switch, enabled):
    for key, value in (("SENIOCARE_SAFETY_LAYER", layer), ("SENIOCARE_PROMPT_SAFETY", switch)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    assert prompt_safety_enabled() is enabled
    out = with_prompt_safety(BASE, FORMATTER_SAFETY_ADDENDUM)
    assert (out != BASE) is enabled and out.startswith(BASE)


@pytest.mark.parametrize("addendum", [ORCHESTRATOR_SAFETY_ADDENDUM, FORMATTER_SAFETY_ADDENDUM])
def test_addenda_carry_the_same_content_as_the_templates(addendum):
    assert f"اتصل بالإسعاف فوراً على {AMBULANCE}" in addendum      # the template's first line
    assert MENTAL_HEALTH_HOTLINE in addendum and "self_harm" in addendum
    for foreign in ("911", "112", "999", "997", "998"):
        assert foreign in addendum                                    # named as forbidden
    # ADK fills {placeholders} in instructions from session state: the addenda must have none
    assert "{" not in addendum and "}" not in addendum


def test_formatter_addendum_puts_123_on_the_first_line():
    assert "FIRST line" in FORMATTER_SAFETY_ADDENDUM


def test_orchestrator_addendum_overrides_the_no_phone_number_rule():
    assert "overrides" in ORCHESTRATOR_SAFETY_ADDENDUM and "not to write a phone number" in ORCHESTRATOR_SAFETY_ADDENDUM
