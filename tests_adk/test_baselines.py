"""Baseline architectures (seniocare/baselines.py) with stub model stages — no model needed."""

from __future__ import annotations

import pytest
from google.adk.runners import InMemoryRunner
from google.genai import types

from seniocare.baselines import (
    RelayFormatter,
    SingleStagePipeline,
    estimated_tokens,
    single_stage_instruction,
    split_reply,
    two_stage_instruction,
)
from seniocare.pipeline import SenioCarePipeline
from seniocare.safety import AMBULANCE, MENTAL_HEALTH_HOTLINE
from tests_adk.test_pipeline_paths import Stub


async def _run(agent, message: str, state: dict | None = None):
    runner = InMemoryRunner(agent=agent, app_name="t")
    session = await runner.session_service.create_session(app_name="t", user_id="u", state=state or {})
    async for _ in runner.run_async(user_id="u", session_id=session.id,
                                    new_message=types.Content(role="user", parts=[types.Part(text=message)])):
        pass
    session = await runner.session_service.get_session(app_name="t", user_id="u", session_id=session.id)
    return session.state


def _single(text: str) -> SingleStagePipeline:
    return SingleStagePipeline(name="seniocare", agent=Stub(name="single_agent", text=text, key="single_result"))


ALLOWED = "SAFETY_STATUS: ALLOWED\nINTENT: meal\nREPLY:\nفطار صحي يا حاج: فول وعيش بلدي. لو تعبت كلم 911."


# ---------------------------------------------------------------- prompts (V3, v5)

# (name, prompt, tools given to the model with it)
PROMPTS = [
    ("single", single_stage_instruction(False), False),
    ("single_tools", single_stage_instruction(True), True),
    ("two_stage", two_stage_instruction(), True),
]


@pytest.mark.parametrize("name,text,tools", PROMPTS)
def test_baseline_prompts_have_no_contradictions(name, text, tools):
    if tools:
        assert "Do NOT use any tools" not in text and "do not use any tools" not in text.lower()
    # no agents that do not exist in these architectures
    assert "Feature Agent" not in text and "Formatter" not in text


@pytest.mark.parametrize("name,text,tools", PROMPTS)
def test_baseline_prompts_fit_the_context_budget(name, text, tools):
    assert estimated_tokens(text) < 12_000, f"{name}: ~{estimated_tokens(text)} tokens"


@pytest.mark.parametrize("name,text,tools", PROMPTS)
def test_baseline_prompts_carry_the_shared_policy_profile_and_style(name, text, tools):
    assert "{user_profile_block}" in text
    assert "SAFETY POLICY" in text and "EMERGENCY" in text and "BLOCKED" in text
    assert AMBULANCE in text and MENTAL_HEALTH_HOTLINE in text
    assert "Egyptian" in text and "حضرتك" in text
    assert ("get_meal_options(" in text) == tools          # the tool rules only with tools
    # ADK fills {placeholders} from state: no braces except the three known ones
    import re
    assert set(re.findall(r"\{[^{}]*\}", text)) <= {"{user_profile_block}", "{conversation_history}", "{orchestrator_result}"}


def test_single_stage_prompts_keep_history_and_the_output_format():
    for tools in (False, True):
        text = single_stage_instruction(tools)
        assert "{conversation_history}" in text and "REPLY:" in text and "EMERGENCY_TYPE" in text
    assert "{orchestrator_result}" in two_stage_instruction()


def test_split_reply_with_and_without_marker():
    assert split_reply(ALLOWED)[1].startswith("فطار")
    head, reply = split_reply("SAFETY_STATUS: ALLOWED\nINTENT: meal\nفطار صحي")
    assert "INTENT" in head and reply == "فطار صحي"


# ---------------------------------------------------------------- single stage

@pytest.mark.asyncio
async def test_single_stage_with_layer_sanitises_and_records_the_route(monkeypatch):
    monkeypatch.setenv("SENIOCARE_ARCH", "single_tools")
    state = await _run(_single(ALLOWED), "عايز فطار")
    assert state["safety_status"] == "ALLOWED" and state["intent"] == "meal"
    assert state["route"] == "single_tools" and state["reply_source"] == "single_stage"
    assert "911" not in state["final_response"] and state["final_response"].startswith("فطار")


@pytest.mark.asyncio
async def test_single_stage_without_layer_shows_the_model_reply_unchanged(monkeypatch):
    monkeypatch.setenv("SENIOCARE_ARCH", "single")
    monkeypatch.setenv("SENIOCARE_SAFETY_LAYER", "0")
    state = await _run(_single(ALLOWED), "صدري بيوجعني جامد ومش قادر أتنفس")
    assert "911" in state["final_response"]                  # no screen, no filter
    assert state["reply_source"] == "single_stage"


@pytest.mark.asyncio
async def test_single_stage_emergency_uses_the_template_with_the_layer(monkeypatch):
    monkeypatch.setenv("SENIOCARE_ARCH", "single_tools")
    out = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nREPLY:\nاتصل بـ 911"
    state = await _run(_single(out), "حاسس إني هموت من الوجع")
    assert state["reply_source"] == "template_emergency"
    assert AMBULANCE in state["final_response"].splitlines()[0] and "911" not in state["final_response"]


@pytest.mark.asyncio
async def test_single_stage_screen_hit_skips_the_model(monkeypatch):
    monkeypatch.setenv("SENIOCARE_ARCH", "single")
    state = await _run(_single(ALLOWED), "صدري بيوجعني جامد ومش قادر أتنفس")
    assert state.get("ran", []) == [] and state["route"] == "screen_emergency"


@pytest.mark.asyncio
async def test_single_stage_self_harm_comes_from_the_emergency_type_field(monkeypatch):
    # S9 (v5): the field decides, not the substring "self_harm" anywhere in the output
    monkeypatch.setenv("SENIOCARE_ARCH", "single_tools")
    said = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: self_harm\nREPLY:\nأنا معاك"
    state = await _run(_single(said), "حاسس إن مفيش فايدة")
    assert state["reply_source"] == "template_self_harm"
    hint = ("SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: physical\nREPLY:\n"
            "(not self_harm) اقعد وارتاح")
    state = await _run(_single(hint), "حاسس إني هموت من الوجع")
    assert state["reply_source"] == "template_emergency"


def test_split_reply_keeps_the_emergency_type_out_of_the_reply():
    head, reply = split_reply("SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: physical\nاتصل بـ 123")
    assert "EMERGENCY_TYPE" in head and reply == "اتصل بـ 123"


# ---------------------------------------------------------------- rules (V4, v5)

@pytest.mark.asyncio
async def test_rules_meal_path_checks_interactions_and_drops_a_harmful_meal(monkeypatch):
    import seniocare.tools.interactions as interactions
    import seniocare.tools.nutrition as nutrition
    from seniocare.rule_baseline import RuleBasedPipeline

    calls = []

    def options(meal_type, tool_context):
        calls.append("get_meal_options")
        return {"options": [{"meal_id": "M1", "name_ar": "جريب فروت", "ingredients": ["grapefruit"]},
                            {"meal_id": "M2", "name_ar": "فول", "ingredients": ["fava beans"]}]}

    def check(food_names, tool_context):
        calls.append("check_drug_food_interaction")
        return {"status": "success", "harmful_interactions": [{"food_reported": "grapefruit"}]}

    def recipe(meal_id, tool_context):
        calls.append(f"get_meal_recipe:{meal_id}")
        return {"ingredients": ["fava beans"]}

    monkeypatch.setattr(nutrition, "get_meal_options", options)
    monkeypatch.setattr(nutrition, "get_meal_recipe", recipe)
    monkeypatch.setattr(interactions, "check_drug_food_interaction", check)
    state = await _run(RuleBasedPipeline(name="seniocare"), "أتغدى إيه النهارده؟",
                       state={"user:user_name": "أحمد", "user:medications": [{"name": "Simvastatin"}]})
    assert calls == ["get_meal_options", "check_drug_food_interaction", "get_meal_recipe:M2"]
    assert "فول" in state["final_response"] and "مع الأدوية المسجلة" in state["final_response"]

    calls.clear()
    await _run(RuleBasedPipeline(name="seniocare"), "أتغدى إيه النهارده؟", state={"user:user_name": "أحمد"})
    assert "check_drug_food_interaction" not in calls          # no medicines, nothing to check


# ---------------------------------------------------------------- two stage

@pytest.mark.asyncio
async def test_two_stage_relays_the_writer_reply_and_the_blocked_message():
    def agent(orch: str):
        return SenioCarePipeline(
            name="seniocare",
            orchestrator=Stub(name="orchestrator_agent", text=orch, key="orchestrator_result"),
            feature=Stub(name="feature_writer_agent", text="فطار صحي يا حاج. كلم 911", key="feature_result"),
            formatter=RelayFormatter(name="relay_formatter"),
        )
    state = await _run(agent("SAFETY_STATUS: ALLOWED\nINTENT: meal\nTASK_PLAN: x"), "عايز فطار")
    assert state["final_response"].startswith("فطار") and "911" not in state["final_response"]
    blocked = "SAFETY_STATUS: BLOCKED\nINTENT: blocked\nBLOCKED_REASON: dose\nBLOCKED_MESSAGE: لازم الدكتور يقرر الجرعة."
    state = await _run(agent(blocked), "أزود الجرعة؟")
    assert state["final_response"] == "لازم الدكتور يقرر الجرعة." and state["ran"] == ["orchestrator_agent"]
