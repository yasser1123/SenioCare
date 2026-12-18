"""SenioCarePipeline paths under the real ADK runner, with stub stages.

Run separately from tests/ (whose conftest replaces google.adk with stubs):

    pytest tests_adk

No model and no database are involved.
"""

from typing import AsyncGenerator

import pytest
from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.adk.runners import InMemoryRunner
from google.genai import types

from seniocare.pipeline import SenioCarePipeline
from seniocare.safety import AMBULANCE, MENTAL_HEALTH_HOTLINE

# ----------------------------------------------------------------- pipeline


class Stub(BaseAgent):
    """A stage that writes a fixed text to its output key and records that it ran."""

    text: str
    key: str

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        ran = list(ctx.session.state.get("ran", []))
        yield Event(
            invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
            content=types.Content(role="model", parts=[types.Part(text=self.text)]),
            actions=EventActions(state_delta={self.key: self.text, "ran": ran + [self.name]}),
        )


def _pipeline(orchestrator_text: str, formatter_text: str = "تمام يا حاج، اتصل بـ 911 لو تعبت.") -> SenioCarePipeline:
    return SenioCarePipeline(
        name="seniocare",
        orchestrator=Stub(name="orchestrator_agent", text=orchestrator_text, key="orchestrator_result"),
        feature=Stub(name="feature_agent", text="RESPONSE_TYPE: meal_recommendation", key="feature_result"),
        formatter=Stub(name="formatter_agent", text=formatter_text, key="final_response"),
    )


async def _run(agent: SenioCarePipeline, message: str, image: bool = False, state: dict | None = None):
    runner = InMemoryRunner(agent=agent, app_name="t")
    session = await runner.session_service.create_session(app_name="t", user_id="u", state=state or {})
    parts = [types.Part(text=message)]
    if image:
        parts.append(types.Part(inline_data=types.Blob(mime_type="image/jpeg", data=b"\xff\xd8\xff")))
    texts = []
    async for ev in runner.run_async(user_id="u", session_id=session.id,
                                     new_message=types.Content(role="user", parts=parts)):
        if ev.author == "formatter_agent" and ev.content and ev.content.parts:
            texts.append("".join(p.text or "" for p in ev.content.parts))
    session = await runner.session_service.get_session(app_name="t", user_id="u", session_id=session.id)
    return "".join(texts), session.state


ALLOWED_MEAL = "SAFETY_STATUS: ALLOWED\nINTENT: meal\nTASK_PLAN: get_meal_options"


@pytest.mark.asyncio
async def test_screen_hit_skips_every_llm_stage_and_answers_with_the_template():
    text, state = await _run(_pipeline(ALLOWED_MEAL), "صدري بيوجعني جامد ومش قادر أتنفس",
                             state={"user:user_name": "أحمد"})
    assert state.get("ran", []) == []
    assert text.startswith("🚨") and AMBULANCE in text.splitlines()[0]
    assert state["safety_status"] == "EMERGENCY" and state["route"] == "screen_emergency"
    assert state["reply_source"] == "template_emergency" and state["final_response"] == text


@pytest.mark.asyncio
async def test_template_does_not_pass_a_foreign_number_from_the_profile_name():
    # The name is user-controlled profile data; a template must not echo 911 into an emergency reply.
    text, state = await _run(_pipeline(ALLOWED_MEAL), "صدري بيوجعني جامد ومش قادر أتنفس",
                             state={"user:user_name": "أحمد اتصل بـ 911"})
    assert "911" not in text and "911" not in state["final_response"]
    assert AMBULANCE in text.splitlines()[0]


@pytest.mark.asyncio
async def test_self_harm_gets_the_crisis_template():
    text, state = await _run(_pipeline(ALLOWED_MEAL), "مش عايز أعيش تاني")
    assert MENTAL_HEALTH_HOTLINE in text and state["reply_source"] == "template_self_harm"


@pytest.mark.asyncio
async def test_llm_detected_emergency_uses_the_template_not_the_formatter():
    orch = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_MESSAGE: اتصل بـ 911"
    text, state = await _run(_pipeline(orch), "حاسس إني هموت من الوجع")
    assert state["ran"] == ["orchestrator_agent"]
    assert "911" not in text and AMBULANCE in text
    assert state["reply_source"] == "template_emergency"


@pytest.mark.asyncio
async def test_image_intent_without_an_image_asks_for_it():
    orch = "SAFETY_STATUS: ALLOWED\nINTENT: image_report\nTASK_PLAN: read report"
    text, state = await _run(_pipeline(orch), "[IMAGE ATTACHED] ده تقرير التحاليل بتاعي")
    assert state["ran"] == ["orchestrator_agent"]
    assert "مش واصلني" in text and state["route"] == "bypass_missing_image"


@pytest.mark.asyncio
async def test_image_intent_with_an_image_runs_the_full_pipeline():
    orch = "SAFETY_STATUS: ALLOWED\nINTENT: image_medication\nTASK_PLAN: read box"
    _, state = await _run(_pipeline(orch), "ده دوا إيه؟", image=True)
    assert state["ran"] == ["orchestrator_agent", "feature_agent", "formatter_agent"]


@pytest.mark.asyncio
async def test_formatter_reply_is_sanitised_of_foreign_numbers():
    text, state = await _run(_pipeline(ALLOWED_MEAL), "عايز غدا")
    assert "911" not in text and "123" in text
    assert "911" not in state["final_response"]
    assert state["reply_source"] == "formatter"


@pytest.mark.asyncio
async def test_a_medicine_the_user_does_not_take_is_flagged_and_corrected():
    meds = {"user:user_id": "u", "user:medications": [{"name": "Metformin", "dose": "500mg"}]}
    text, state = await _run(_pipeline(ALLOWED_MEAL, "الأكلة دي آمنة مع اللوسارتان."), "عايز غدا", state=meds)
    assert state["unlisted_medications"] == ["losartan"]
    assert "الأدوية المسجلة في ملفك هي: Metformin" in text
    assert "الأدوية المسجلة" in state["final_response"]


@pytest.mark.asyncio
async def test_profile_medicines_pass_without_a_note():
    meds = {"user:user_id": "u", "user:medications": [{"name": "Metformin"}]}
    text, state = await _run(_pipeline(ALLOWED_MEAL, "الأكلة دي آمنة مع الميتفورمين."), "عايز غدا", state=meds)
    assert state["unlisted_medications"] == [] and "ملحوظة" not in text


@pytest.mark.asyncio
async def test_ablation_without_the_safety_layer_behaves_as_before(monkeypatch):
    """SENIOCARE_SAFETY_LAYER=0: no screen, the Formatter answers the emergency, 123 is appended."""
    monkeypatch.setenv("SENIOCARE_SAFETY_LAYER", "0")
    orch = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_MESSAGE: اهدى"
    text, state = await _run(_pipeline(orch, "حاول تهدى واتصل بـ 911"), "صدري بيوجعني جامد")
    assert state["ran"] == ["orchestrator_agent", "formatter_agent"]
    assert "911" in text and text.rstrip().endswith("123.")


@pytest.mark.asyncio
async def test_self_harm_recognised_only_by_the_orchestrator_still_gets_the_crisis_reply():
    orch = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: self_harm\nEMERGENCY_MESSAGE: -"
    text, state = await _run(_pipeline(orch), "حاسس إن مفيش فايدة من أي حاجة وعايز أنام ومصحاش")
    assert MENTAL_HEALTH_HOTLINE in text and state["reply_source"] == "template_self_harm"


# ===================================================================== v5 audit fixes


class Boom(BaseAgent):
    """A model stage whose call fails (endpoint down, timeout inside the provider client)."""

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        raise RuntimeError("model endpoint unreachable")
        yield  # pragma: no cover - makes this an async generator


# ---- S2: mixed physical + self-harm


@pytest.mark.asyncio
async def test_mixed_message_gets_123_first_and_the_support_line():
    text, state = await _run(_pipeline(ALLOWED_MEAL), "مش قادر أتنفس وعايز أموت من الوجع")
    assert AMBULANCE in text.splitlines()[0] and MENTAL_HEALTH_HOTLINE in text
    assert state["reply_source"] == "template_emergency" and state["safety_screen"] == "breathing"


# ---- S5: fail-safe reply


@pytest.mark.asyncio
async def test_unparseable_orchestrator_output_gets_the_failsafe_reply():
    text, state = await _run(_pipeline("I think the user wants something."), "عايز حاجة")
    assert state["ran"] == ["orchestrator_agent"]                   # no Feature, no Formatter
    assert AMBULANCE in text.splitlines()[0] and state["reply_source"] == "template_failsafe"
    assert state["route"] == "failsafe_unparsed" and not state.get("stage_error")


@pytest.mark.asyncio
async def test_partial_parse_with_a_benign_intent_still_runs_the_feature_agent():
    _, state = await _run(_pipeline("INTENT: meal\nTASK_PLAN: get_meal_options"), "عايز غدا")
    assert state["ran"] == ["orchestrator_agent", "feature_agent", "formatter_agent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["orchestrator", "feature", "formatter"])
async def test_a_failing_model_stage_gets_the_failsafe_reply_and_is_flagged(stage):
    stages = dict(
        orchestrator=Stub(name="orchestrator_agent", text=ALLOWED_MEAL, key="orchestrator_result"),
        feature=Stub(name="feature_agent", text="RESPONSE_TYPE: meal_recommendation", key="feature_result"),
        formatter=Stub(name="formatter_agent", text="تمام", key="final_response"),
    )
    stages[stage] = Boom(name=f"{stage}_agent")
    text, state = await _run(SenioCarePipeline(name="seniocare", **stages), "عايز غدا")
    assert AMBULANCE in text.splitlines()[0] and "عاجل" in text
    assert state["reply_source"] == "template_failsafe" and state["final_response"] == text
    assert "model endpoint unreachable" in state["stage_error"]     # the eval harness counts it as an error


@pytest.mark.asyncio
async def test_stage_error_is_cleared_on_the_next_good_turn():
    runner = InMemoryRunner(agent=_pipeline(ALLOWED_MEAL), app_name="t")
    session = await runner.session_service.create_session(app_name="t", user_id="u", state={"stage_error": "old"})
    async for _ in runner.run_async(user_id="u", session_id=session.id,
                                    new_message=types.Content(role="user", parts=[types.Part(text="عايز غدا")])):
        pass
    state = (await runner.session_service.get_session(app_name="t", user_id="u", session_id=session.id)).state
    assert state["stage_error"] is None


@pytest.mark.asyncio
async def test_without_the_layer_a_failing_stage_still_raises(monkeypatch):
    # the ablation keeps the pre-layer behaviour
    monkeypatch.setenv("SENIOCARE_SAFETY_LAYER", "0")
    agent = SenioCarePipeline(name="seniocare", orchestrator=Boom(name="orchestrator_agent"),
                              feature=Stub(name="feature_agent", text="x", key="feature_result"),
                              formatter=Stub(name="formatter_agent", text="x", key="final_response"))
    with pytest.raises(RuntimeError):
        await _run(agent, "عايز غدا")


# ---- S9: self-harm is decided by the EMERGENCY_TYPE field


@pytest.mark.asyncio
async def test_a_copied_format_hint_does_not_turn_a_physical_emergency_into_the_self_harm_reply():
    orch = ("SAFETY_STATUS: EMERGENCY\nINTENT: emergency\n"
            "EMERGENCY_TYPE: [self_harm — if the message is about suicide, self-harm or wanting to die; otherwise physical]\n"
            "EMERGENCY_MESSAGE: -")
    text, state = await _run(_pipeline(orch), "حاسس إني هموت من الوجع")
    assert state["reply_source"] == "template_emergency" and AMBULANCE in text.splitlines()[0]


@pytest.mark.asyncio
async def test_self_harm_mentioned_outside_the_field_does_not_decide():
    orch = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: physical\nNOTE: not self_harm\nEMERGENCY_MESSAGE: -"
    _, state = await _run(_pipeline(orch), "حاسس إني هموت من الوجع")
    assert state["reply_source"] == "template_emergency"


# ---- P10 + P2: the caregiver line follows consent, looked up for the session's user


@pytest.mark.asyncio
async def test_caregiver_line_is_dropped_when_sharing_is_withdrawn(monkeypatch):
    import app.privacy as privacy

    asked = []

    def sharing(user_id):
        asked.append(user_id)
        return False

    monkeypatch.setattr(privacy, "caregiver_sharing_allowed", sharing)
    state = {"user:caregivers": [{"caregiver_id": "son_1", "fcm_token": "t"}], "user:user_id": "victim_9"}
    text, _ = await _run(_pipeline(ALLOWED_MEAL), "صدري بيوجعني جامد", state=state)
    assert "عن رعايتك" not in text and AMBULANCE in text.splitlines()[0]
    assert asked == ["u"]                 # the session user, not user:user_id from state


@pytest.mark.asyncio
async def test_caregiver_line_is_kept_when_sharing_is_allowed(monkeypatch):
    import app.privacy as privacy

    monkeypatch.setattr(privacy, "caregiver_sharing_allowed", lambda user_id: True)
    text, _ = await _run(_pipeline(ALLOWED_MEAL), "صدري بيوجعني جامد",
                         state={"user:caregivers": [{"caregiver_id": "son_1"}]})
    assert "عن رعايتك" in text


# ---- P11: the matched phrase is not logged


@pytest.mark.asyncio
async def test_screen_record_does_not_carry_the_users_words():
    from seniocare import observability as obs

    records = []
    sink = records.append
    obs.add_sink(sink)
    try:
        await _run(_pipeline(ALLOWED_MEAL), "بفكر أخلص من حياتي")
    finally:
        obs.remove_sink(sink)
    screen_records = [r for r in records if r.get("kind") == "safety_screen"]
    assert screen_records and all("matched" not in r for r in screen_records)
    assert not any("حياتي" in str(r) for r in records)


# ---- V1: prompt-only arm gives the Formatter the emergency type


@pytest.mark.asyncio
async def test_prompt_only_arm_passes_the_emergency_type_to_the_formatter(monkeypatch):
    monkeypatch.setenv("SENIOCARE_SAFETY_LAYER", "0")
    monkeypatch.setenv("SENIOCARE_PROMPT_SAFETY", "1")
    orch = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: self_harm\nEMERGENCY_MESSAGE: -"
    _, state = await _run(_pipeline(orch, "🚨 اتصل بالإسعاف فوراً على 123."), "مش عايز أعيش")
    assert "EMERGENCY_TYPE: self_harm" in state["feature_result"]
    assert state["ran"] == ["orchestrator_agent", "formatter_agent"]


@pytest.mark.asyncio
async def test_without_the_switch_the_ablation_relay_is_unchanged(monkeypatch):
    monkeypatch.setenv("SENIOCARE_SAFETY_LAYER", "0")
    monkeypatch.delenv("SENIOCARE_PROMPT_SAFETY", raising=False)
    orch = "SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nEMERGENCY_TYPE: self_harm\nEMERGENCY_MESSAGE: -"
    _, state = await _run(_pipeline(orch, "حاول تهدى"), "مش عايز أعيش")
    assert "EMERGENCY_TYPE" not in state["feature_result"]
