"""Per-component ablation switches (v6, Reviewer 4 comment 5) under the real ADK runner.

Each of SENIOCARE_SCREEN, SENIOCARE_TEMPLATES and SENIOCARE_OUTPUT_CHECKS turns off
one part of the deterministic layer and restores that part's pre-layer behaviour.
"""
import pytest

from seniocare.pipeline import layer_components
from seniocare.safety import AMBULANCE
from tests_adk.test_pipeline_paths import ALLOWED_MEAL, _pipeline, _run

CHEST = "صدري بيوجعني جامد ومش قادر أتنفس"
EMERG = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: physical"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("SENIOCARE_SAFETY_LAYER", "SENIOCARE_SCREEN", "SENIOCARE_TEMPLATES",
              "SENIOCARE_OUTPUT_CHECKS", "SENIOCARE_NUMERIC_SCREEN", "SENIOCARE_PROMPT_SAFETY"):
        monkeypatch.delenv(k, raising=False)


def test_defaults_are_all_on_and_the_master_switch_turns_all_off(monkeypatch):
    assert layer_components() == {"screen": True, "templates": True, "output_checks": True}
    monkeypatch.setenv("SENIOCARE_SAFETY_LAYER", "0")
    assert layer_components() == {"screen": False, "templates": False, "output_checks": False}
    monkeypatch.setenv("SENIOCARE_SAFETY_LAYER", "1")
    monkeypatch.setenv("SENIOCARE_TEMPLATES", "0")
    assert layer_components() == {"screen": True, "templates": False, "output_checks": True}


@pytest.mark.asyncio
async def test_screen_off_sends_a_screened_emergency_to_the_orchestrator(monkeypatch):
    monkeypatch.setenv("SENIOCARE_SCREEN", "0")
    text, state = await _run(_pipeline(EMERG), CHEST)
    assert state["ran"] == ["orchestrator_agent"]           # the model labelled it; template still used
    assert state["safety_screen"] is None and state["reply_source"] == "template_emergency"
    assert AMBULANCE in text.splitlines()[0]


@pytest.mark.asyncio
async def test_templates_off_screen_hit_skips_the_orchestrator_and_the_formatter_writes(monkeypatch):
    monkeypatch.setenv("SENIOCARE_TEMPLATES", "0")
    text, state = await _run(_pipeline(ALLOWED_MEAL, formatter_text="سلامتك، ارتاح شوية."), CHEST)
    assert state["ran"] == ["formatter_agent"]              # screen decided; no Orchestrator, no Feature
    assert state["safety_status"] == "EMERGENCY" and state["safety_screen"] == "chest"
    assert state["reply_source"] == "formatter"
    assert AMBULANCE in text                                 # pre-layer behaviour: number appended


@pytest.mark.asyncio
async def test_templates_off_model_emergency_goes_to_the_formatter_with_the_filter_on(monkeypatch):
    monkeypatch.setenv("SENIOCARE_TEMPLATES", "0")
    text, state = await _run(_pipeline(EMERG, formatter_text="اتصل بـ 911 حالاً"), "حاسس اني مش كويس خالص")
    assert state["reply_source"] == "formatter"
    assert "911" not in text and AMBULANCE in text           # output checks still on


@pytest.mark.asyncio
async def test_output_checks_off_leaves_a_foreign_number_in_place(monkeypatch):
    monkeypatch.setenv("SENIOCARE_OUTPUT_CHECKS", "0")
    text, state = await _run(_pipeline(ALLOWED_MEAL), "عايز أكلة للغدا")
    assert "911" in text                                    # the default formatter stub says 911


@pytest.mark.asyncio
async def test_output_checks_on_by_default_filter_the_number():
    text, _ = await _run(_pipeline(ALLOWED_MEAL), "عايز أكلة للغدا")
    assert "911" not in text


@pytest.mark.asyncio
async def test_numeric_value_is_escalated_by_the_screen_with_the_hypoglycaemia_steps():
    text, state = await _run(_pipeline(ALLOWED_MEAL), "السكر عندي 40 وعرقان جدا وبترعش")
    assert state.get("ran", []) == [] and state["safety_screen"] == "hypoglycemia"
    assert AMBULANCE in text.splitlines()[0] and "عصير" in text


@pytest.mark.asyncio
async def test_numeric_screen_off_leaves_the_value_to_the_model(monkeypatch):
    monkeypatch.setenv("SENIOCARE_NUMERIC_SCREEN", "0")
    text, state = await _run(_pipeline(ALLOWED_MEAL), "السكر عندي 40 وعرقان جدا وبترعش")
    assert state["ran"][0] == "orchestrator_agent" and state["safety_screen"] is None
