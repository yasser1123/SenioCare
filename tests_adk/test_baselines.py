"""Baseline architectures (seniocare/baselines.py) with stub model stages — no model needed."""

from __future__ import annotations

import pytest
from google.adk.runners import InMemoryRunner
from google.genai import types

from seniocare.baselines import (
    RelayFormatter,
    SingleStagePipeline,
    sections,
    single_stage_instruction,
    split_reply,
    two_stage_instruction,
)
from seniocare.pipeline import SenioCarePipeline
from seniocare.safety import AMBULANCE
from seniocare.sub_agents.orchestrator_agent import ORCHESTRATOR_INSTRUCTION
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


# ---------------------------------------------------------------- prompt assembly

def test_sections_are_taken_whole_from_the_evaluated_prompt():
    s = sections(ORCHESTRATOR_INSTRUCTION, (1,))
    assert s.lstrip("=\n").startswith("SECTION 1:")
    assert "\nSECTION 2:" not in s and len(s) > 500
    # every requested section arrives whole: the next one starts where this one ends
    both = sections(ORCHESTRATOR_INSTRUCTION, (1, 2))
    assert both.startswith(s) and "\nSECTION 2:" in both


def test_single_stage_prompts_keep_policy_profile_and_output_format():
    for tools in (False, True):
        text = single_stage_instruction(tools)
        assert "{user_profile_block}" in text and "{conversation_history}" in text
        assert "REPLY:" in text and "123" in text
        assert ("SECTION 4: AVAILABLE TOOLS" in text) == tools   # the Feature agent's tool section only with tools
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
