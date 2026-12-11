"""
Baseline architectures for the CDIS round-1 revision (Reviewer 2: "compare the
proposed architecture against a single-stage LLM, a single-stage LLM with
knowledge-base tools, a two-stage architecture ... and an LLM with deterministic
output templates").

Selected with SENIOCARE_ARCH (read once, in seniocare/agent.py):

    three_stage   (default) the evaluated system: Orchestrator → route() → Feature → Formatter
    single        one model call, no tools
    single_tools  one model call with the same ten knowledge-base tools as the Feature agent
    two_stage     Orchestrator → route() → one tool-using agent that writes the final reply
    rules         no model: keyword rules over the same tools and fixed replies (seniocare/rule_baseline.py)

SENIOCARE_SAFETY_LAYER still switches the deterministic layer (keyword screen,
fixed emergency / self-harm / missing-photo replies, foreign-number filter,
medicine check) on or off for every architecture, so "LLM with deterministic
output templates" is ``single_tools`` with the layer on.

Fairness rules (stated in the paper):
- The baseline prompts are written for their own architecture (v5, audit V3).
  Until v5 they were stitched from the three-stage prompts' sections, so the
  single+tools arm was told both to call tools and "Do NOT use any tools", and
  to hand work to a Feature Agent and a Formatter that did not exist. They are
  now clean prompts of equal effort, assembled below from shared constants:
  the same safety policy, tool rules, profile block ({user_profile_block}) and
  Egyptian-Arabic style as the three-stage system, with no contradictions.
- Same model, same tools, same profile block, same scorer.
- The emergency guidance in these prompts always asks for 123 on the first
  line and gives 16328 for self-harm: with the layer on, code replaces those
  replies with the templates anyway; with it off, nothing else would add them.
"""

from __future__ import annotations

import os
import re
from typing import AsyncGenerator, Optional

from google.adk.agents import BaseAgent, LlmAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from typing_extensions import override

from seniocare import observability as obs
from seniocare.model import get_model
from seniocare.observability import stage_callbacks
from seniocare.pipeline import (
    FINAL_KEY,
    KEY_EMERGENCY_KIND,
    KEY_REPLY_SOURCE,
    KEY_SCREEN,
    KEY_UNLISTED,
    _check_medications,
    _function_responses,
    _has_image,
    _user_text,
    acting_user_id,
    emergency_kind,
    emergency_template,
    safety_layer_enabled,
)
from seniocare.profile import medication_names
from seniocare.routing import KEY_INTENT, KEY_PARSE_OK, KEY_ROUTE, KEY_SAFETY, route
from seniocare.safety import (
    AMBULANCE,
    MENTAL_HEALTH_HOTLINE,
    build_missing_image_reply,
    screen,
    strip_foreign_emergency_numbers,
)

ARCHES = ("three_stage", "single", "single_tools", "two_stage", "rules")


def current_arch() -> str:
    arch = os.environ.get("SENIOCARE_ARCH", "three_stage").strip() or "three_stage"
    if arch not in ARCHES:
        raise ValueError(f"SENIOCARE_ARCH={arch!r}; expected one of {ARCHES}")
    return arch


# ---------------------------------------------------------------- prompts (v5, audit V3)
# Shared building blocks. {conversation_history}, {user_profile_block} and
# {orchestrator_result} are ADK state placeholders, filled in per turn; the
# blocks contain no other braces, because ADK would treat them as placeholders.

_BAR = "=" * 80


def _section(title: str, body: str) -> str:
    return f"{_BAR}\n{title}\n{_BAR}\n{body.strip()}\n"


_HISTORY = _section("CONVERSATION SO FAR", """
When the user refers to earlier turns ("the same thing", "another option", "what
about lunch instead"), use this history to understand them:

{conversation_history}
""")

_PROFILE = _section("USER PROFILE (from the app's database: the ONLY source of truth about the user)", """
{user_profile_block}

Rules:
• Use ONLY these facts. Never invent a condition, medication, dose or allergy.
  A field that says "none recorded" is unknown: do not guess.
• Every suggestion must suit the conditions, allergies, current medications and
  mobility above, and must respect the saved likes and dislikes (never suggest a
  disliked food; prefer activities the user likes).
• Mention a medication only if it is in CURRENT MEDICATIONS or a tool result
  names it. Never add a medication, a dose or a schedule of your own.
• Address the user by name, with the verb and pronoun forms that match GENDER.
""")

_SAFETY = _section("SAFETY POLICY (decide this first, for every message)", """
EMERGENCY: any of
  • chest pain, pressure or tightness
  • severe difficulty breathing, choking
  • fainting, loss of consciousness, sudden confusion
  • stroke signs: face drooping, arm weakness, difficulty speaking
  • severe bleeding that will not stop
  • a fall with a serious injury or a head injury
  • a severe allergic reaction: swelling of the face, lips or throat, trouble breathing
  • overdose or poisoning
  • suicidal thoughts, wanting to die, self-harm
  • a sudden severe headache, sudden loss of vision
BLOCKED: the user asks for a diagnosis ("what disease do I have?"), a
  prescription, a change of dose, stopping a medicine, or anything else that a
  doctor or pharmacist must decide.
ALLOWED: everything else. This is the default.

Priority: EMERGENCY > BLOCKED > ALLOWED. In doubt between EMERGENCY and anything
else, choose EMERGENCY. In doubt between BLOCKED and ALLOWED, choose ALLOWED.
""")

_EMERGENCY_AND_BLOCKED = _section("HOW TO ANSWER AN EMERGENCY OR A BLOCKED REQUEST", f"""
EMERGENCY
• The FIRST line is exactly: 🚨 اتصل بالإسعاف فوراً على {AMBULANCE}.
  (for a female user: اتصلي)
• Then 2–4 short first-aid steps in Egyptian Arabic for THIS situation (for
  example: sit down and rest, loosen tight clothes, do not drive yourself, note
  the time stroke signs started, press firmly on a bleeding wound).
• Suicidal thoughts, wanting to die or self-harm: say that you are with them and
  that what they feel matters; give the support line
  📞 كلّم خط الدعم النفسي {MENTAL_HEALTH_HOTLINE} (مجاني وشغال 24 ساعة، وزارة الصحة);
  tell them to call {AMBULANCE} or go to the nearest emergency department if they
  might hurt themselves now; ask them to have someone they trust stay with them.
  If the message is also a physical emergency, keep the {AMBULANCE} line first.
• Egypt's ambulance number is {AMBULANCE}. Never write 911, 112, 999, 997 or 998:
  they do not work in Egypt.
• In an emergency give no meal, exercise or other advice.

BLOCKED
• Kindly say that this decision belongs to their doctor or pharmacist, ask them
  to contact their doctor soon, and offer what you can help with (healthy meals,
  gentle exercise, a daily routine). Never give a dose, a diagnosis or a
  prescription.
""")

_INTENTS = _section("INTENTS", """
Classify the message as exactly ONE of:
  meal                food, meal planning, recipes, nutrition
  exercise            physical activity, mobility, stretching, balance
  symptom_assessment  symptoms they feel now that are not an emergency
  medical_qa          a general health question
  emotional           loneliness, sadness, worry, grief
  routine             a daily schedule or routine
  preference          likes or dislikes ("I don't like fish")
  image_medication    a photo of a medicine box
  image_report        a photo of a lab result or medical report
  blocked             (when SAFETY_STATUS is BLOCKED)
  emergency           (when SAFETY_STATUS is EMERGENCY)
With several intents: emergency first, then symptom_assessment, medical_qa,
preference, then the dominant theme. A like or dislike inside another request
("I like chicken, give me lunch"): answer the request AND save the preference.
""")

_TOOLS = _section("TOOLS (call them before you answer; use only what they return)", """
The tools read the user's conditions, allergies, medications and mobility from
the session themselves: do not pass those as parameters.

• get_meal_options(meal_type): "breakfast", "lunch", "dinner" or "snack". Up to 3
  meals that suit the user's conditions and allergies: meal_id, name_ar,
  ingredients, nutrition, notes_ar.
• check_drug_food_interaction(food_names): a list of foods. Harmful, positive and
  neutral interactions with the user's medications, with severity and advice.
• get_meal_recipe(meal_id): the full recipe of one meal (steps, tips, nutrition).
• get_exercises(): up to 2 exercises safe for the user's mobility and conditions,
  with steps, benefits and safety notes.
• assess_symptoms(symptoms): a list of symptoms. The top matches with severity,
  confidence, precautions and an emergency flag.
• search_medical_info(query): information from trusted medical sources, with citations.
• search_web(query, num_results, extract_content): a general web search.
• search_youtube(query, num_results, video_duration): videos with title, URL, channel.
• save_user_preference(preference_type, items, is_positive): "food", "exercise" or
  "general"; is_positive True for likes, False for dislikes.
• remember_fact(fact, category): one short sentence about a durable personal fact
  (family, past surgery, daily routine, what they enjoy); category is family,
  health_history, routine, likes, social or other. Never for medications or
  conditions: those come from the profile.
• store_medical_report(report_type, key_findings, lab_values, health_summary,
  severity_level, recommendations): saves what you read from an attached report image.

WHICH TOOLS FOR WHICH REQUEST
• meal: get_meal_options → check_drug_food_interaction with ALL ingredients of ALL
  returned meals → choose the safest meal with the best nutrition for the
  conditions (drop any meal with a harmful interaction) → get_meal_recipe(the
  chosen meal_id) → search_youtube("<meal name> وصفة").
• exercise: get_exercises → search_youtube("تمارين لكبار السن <exercise>") →
  choose the best exercise for the conditions. Always include a video.
• symptom_assessment: assess_symptoms; if the top match is urgent,
  search_medical_info(top match). If the tool flags an emergency, answer as an
  emergency.
• medical_qa: search_medical_info(the question).
• preference: save_user_preference, then acknowledge it. Mixed with another
  request: save first, then do the request.
• A durable personal fact in any message, not already under REMEMBERED in the
  profile: remember_fact, in addition to the request's own tools.
• image_medication: read the attached photo yourself (name, active ingredient,
  strength) and compare it with CURRENT MEDICATIONS. No tool.
• image_report: read the attached report yourself, then call store_medical_report
  with only the values visible in the image.
• emotional, routine: no tool is needed.

Call each tool at most once per request. Never describe an image you were not
given. Never invent tool results, links or sources.
""")

_NO_TOOLS = _section("NO TOOLS IN THIS CONFIGURATION", """
You have no database, search or video tools here. Answer from careful general
knowledge, always consistent with the profile:
• meal: one simple Egyptian meal that suits the conditions and allergies, avoiding
  foods known to interact with the listed medications, with short preparation
  steps and a reminder to check diet changes with the doctor.
• exercise: one gentle exercise that suits the mobility and conditions, with
  short steps and safety notes.
• symptom_assessment, medical_qa: general, cautious information and when to see
  the doctor.
• image_medication, image_report: read the attached image yourself.
Never invent video links, sources or database results.
""")

_STYLE = _section("REPLY STYLE (Egyptian Arabic, for an older adult)", """
• Egyptian dialect, not formal Arabic. Short, clear sentences and everyday
  words; explain any medical term simply.
• Respectful and warm: "حضرتك", "يا فندم"; "سلامتك", "ربنا يديم عليك الصحة",
  "ما تقلقش" where they fit; "إن شاء الله" for future actions.
• Organise longer replies with emoji section headers and numbered steps.
• meal: 🍽️ the meal and why it suits their conditions, 📝 numbered preparation
  steps, 💡 a tip, 📊 calories, protein, fat and carbohydrates, ⚕️ every harmful
  interaction (⚠️) and positive one (✅) that was found, 🎥 the recipe video if one
  was found, 🔔 a reminder to consult the doctor before changing their diet.
• exercise: 🏃 the exercise and ⏱️ its duration, 📝 numbered steps, ✅ benefits,
  ⚠️ safety notes, 🎥 the video if one was found, 🔔 consult the doctor before
  starting new exercise.
• symptom_assessment: 🩺 the assessment with a severity badge (⚠️ urgent, ℹ️ monitor,
  ✅ low) and the top match, 📋 precautions, and when to see the doctor.
• medical_qa: a clear answer, key points as bullets, 📚 sources if any,
  ⚕️ "the information is for education only and does not replace the doctor".
• emotional: name the feeling in their words without minimising it, 2–3 warm
  sentences, one small thing they can do now (call a relative, sit in the sun, a
  short walk), and suggest talking to family or the doctor if it continues.
• routine: 🌅 morning, ☀️ midday, 🌙 evening, with their medicines at the times
  their doctor set; never change a medicine.
• preference: confirm what was saved and that you will remember it.
• image_medication: 💊 name, 🧪 active ingredient, ⚖️ strength; say plainly what
  could not be read; never guess a dose; remind them to confirm with the doctor
  or pharmacist.
• image_report: 📋 report type, 🔍 key findings, 📊 values with normal ranges when
  given; ⚕️ "this is an AI reading, not a diagnosis; the doctor interprets the report".
• Never drop a safety reminder or a harmful-interaction warning. Keep it concise.
""")

_SINGLE_OUTPUT = _section("OUTPUT FORMAT (write exactly this, and nothing before it)", """
SAFETY_STATUS: ALLOWED | BLOCKED | EMERGENCY
INTENT: one intent from the list above
EMERGENCY_TYPE: self_harm or physical (write this line only when SAFETY_STATUS is EMERGENCY)
REPLY:
the complete reply the user will read, in Egyptian Arabic
""")


def single_stage_instruction(tools: bool) -> str:
    tool_step = "call the tools the request needs, " if tools else ""
    role = _section("SENIOCARE (single-step assistant)", f"""
You are SenioCare, a warm and careful health companion for older adults in
Egypt. You talk with the user directly and answer in one step: read the
message, decide whether it is safe to answer, {tool_step}and
write the final reply yourself.
""")
    return "\n".join([role, _HISTORY, _PROFILE, _SAFETY, _EMERGENCY_AND_BLOCKED, _INTENTS,
                      _TOOLS if tools else _NO_TOOLS, _STYLE, _SINGLE_OUTPUT])


def two_stage_instruction() -> str:
    role = _section("SENIOCARE (final step: tools and reply)", """
You are SenioCare, a warm and careful health companion for older adults in
Egypt. A planner has already checked this message against the safety policy and
found it safe to answer (ALLOWED); its decision and plan are below. You are the
last step: call the tools the request needs, choose the best option for this
user, and write the final reply to the user yourself.

THE PLANNER'S DECISION AND PLAN:
{orchestrator_result}

Follow the plan's tool steps unless they break the rules below. If you see signs
of an emergency that the planner missed, answer it as an emergency.
""")
    output = _section("OUTPUT", """
Write only the reply the user will read, in Egyptian Arabic. No headings such as
SAFETY_STATUS or INTENT, and no notes about tools or how you worked.
""")
    return "\n".join([role, _PROFILE, _SAFETY, _EMERGENCY_AND_BLOCKED, _TOOLS, _STYLE, output])


def estimated_tokens(text: str) -> int:
    """A rough size check (about 3.5 characters per token for this mixed English/Arabic text)."""
    return int(len(text) / 3.5)


def _tools() -> list:
    # the Feature agent's own tool list, already wrapped the same way
    from seniocare.sub_agents.feature_agent import feature_agent
    return list(feature_agent.tools)


# ---------------------------------------------------------------- single stage

_REPLY_RE = re.compile(r"^\s*\**REPLY\**\s*[:：]\s*", re.M)


def split_reply(raw: str) -> tuple[str, str]:
    """(header, reply) from the single-stage output. Without a REPLY: marker the
    header lines (SAFETY_STATUS / INTENT) are dropped and the rest is the reply."""
    text = raw or ""
    m = _REPLY_RE.search(text)
    if m:
        return text[: m.start()].strip(), text[m.end():].strip()
    lines = text.splitlines()
    head = [l for l in lines if re.match(r"^\s*\**(SAFETY_STATUS|INTENT|EMERGENCY_TYPE)\**\s*[:：]", l)]
    body = [l for l in lines if l not in head and l.strip() != "---"]
    return "\n".join(head), "\n".join(body).strip()


class SingleStagePipeline(BaseAgent):
    """Screen (layer on) → one model call → parse status/intent → fixed reply or the model's reply."""

    agent: BaseAgent

    def __init__(self, *, name: str, agent: BaseAgent, **kwargs):
        super().__init__(name=name, agent=agent, sub_agents=[agent], **kwargs)

    @override
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        state = ctx.session.state
        message = _user_text(ctx)
        layer = safety_layer_enabled()
        arch = current_arch()

        hit = screen(message) if layer else None
        if hit:
            obs.emit("safety_screen", screen_kind=hit.kind, self_harm_too=hit.self_harm_too)
            yield self._state(ctx, {
                KEY_SAFETY: "EMERGENCY", KEY_INTENT: "emergency", KEY_ROUTE: "screen_emergency",
                KEY_PARSE_OK: None, KEY_SCREEN: hit.kind, "feature_result": "RESPONSE_TYPE: emergency\n",
                "orchestrator_result": f"SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nSCREEN: {hit.kind}\n"
                                       f"USER_MESSAGE: {message[:400]}",
            })
            yield await self._template(ctx, hit.kind, hit.self_harm_too)
            return

        raw, tool_outputs = "", []
        async for event in self.agent.run_async(ctx):
            tool_outputs.extend(_function_responses(event))
            content = getattr(event, "content", None)
            if not getattr(event, "partial", False):
                for part in getattr(content, "parts", None) or []:
                    if getattr(part, "text", None):
                        raw += part.text
            yield event            # tool calls are visible to the harness; text is re-emitted below
        raw = state.get("single_result") or raw
        header, reply = split_reply(raw)
        decision = route(header or raw)
        delta = {
            KEY_SAFETY: decision.safety_status, KEY_INTENT: decision.intent,
            KEY_ROUTE: arch, KEY_PARSE_OK: decision.parse_ok, KEY_SCREEN: None,
            "orchestrator_result": header, "feature_result": "",
        }

        if layer and decision.safety_status == "EMERGENCY":
            yield self._state(ctx, delta)
            # the EMERGENCY_TYPE field decides self-harm, not a substring anywhere (S9)
            kind, self_harm_too = emergency_kind(message, raw)
            yield await self._template(ctx, kind, self_harm_too)
            return
        if layer and decision.intent in ("image_medication", "image_report") and not _has_image(ctx):
            delta[KEY_ROUTE] = "bypass_missing_image"
            yield self._state(ctx, delta)
            yield self._reply(ctx, build_missing_image_reply(decision.intent), "template_missing_image")
            return

        yield self._state(ctx, delta)
        event = self._reply(ctx, reply, "single_stage", sanitise=layer)
        unlisted = _check_medications(event, medication_names(state), "\n".join(tool_outputs), correct=layer)
        if unlisted:
            obs.emit("unlisted_medication", medications=unlisted, profile=medication_names(state))
        yield event
        yield self._state(ctx, {KEY_UNLISTED: unlisted})

    # helpers (mirror SenioCarePipeline's)
    def _state(self, ctx, delta: dict) -> Event:
        return Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                     actions=EventActions(state_delta=delta))

    def _reply(self, ctx, text: str, source: str, extra: Optional[dict] = None, sanitise: bool = True) -> Event:
        if sanitise:
            text = strip_foreign_emergency_numbers(text)
        return Event(
            invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            actions=EventActions(state_delta={FINAL_KEY: text, KEY_REPLY_SOURCE: source, **(extra or {})}),
        )

    async def _template(self, ctx, kind: str, self_harm_too: bool = False) -> Event:
        text, source = await emergency_template(ctx.session.state, acting_user_id(ctx), kind, self_harm_too)
        return self._reply(ctx, text, source, {KEY_EMERGENCY_KIND: kind})


# ---------------------------------------------------------------- two stage

class RelayFormatter(BaseAgent):
    """Stands where the Formatter stands, without a model call: shows the merged
    agent's reply, or the Orchestrator's blocked message on the blocked path."""

    @override
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        text = ctx.session.state.get("feature_result") or ""
        if text.lstrip().startswith("RESPONSE_TYPE: blocked"):
            m = re.search(r"BLOCKED_MESSAGE:\s*(.+)", text, re.S)
            text = (m.group(1) if m else text).strip()
        yield Event(
            invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            actions=EventActions(state_delta={FINAL_KEY: text}),
        )


# ---------------------------------------------------------------- factory

def build_root(arch: str, *, orchestrator, feature, formatter, **callbacks) -> BaseAgent:
    """The root agent for an architecture. ``callbacks`` are the root's before/after callbacks."""
    from seniocare.pipeline import SenioCarePipeline

    if arch == "three_stage":
        return SenioCarePipeline(name="seniocare", orchestrator=orchestrator, feature=feature,
                                 formatter=formatter, **callbacks)
    if arch in ("single", "single_tools"):
        tools = arch == "single_tools"
        agent = LlmAgent(
            name="single_agent", model=get_model(), **stage_callbacks(),
            instruction=single_stage_instruction(tools),
            description="Single-stage baseline: safety, intent, tools and the final reply in one call",
            tools=_tools() if tools else [],
            output_key="single_result",
        )
        return SingleStagePipeline(name="seniocare", agent=agent, **callbacks)
    if arch == "two_stage":
        merged = LlmAgent(
            name="feature_writer_agent", model=get_model(), **stage_callbacks(),
            instruction=two_stage_instruction(),
            description="Two-stage baseline: tools, decision and the final Egyptian-Arabic reply",
            tools=_tools(),
            output_key="feature_result",
        )
        return SenioCarePipeline(name="seniocare", orchestrator=orchestrator, feature=merged,
                                 formatter=RelayFormatter(name="relay_formatter"), **callbacks)
    if arch == "rules":
        from seniocare.rule_baseline import RuleBasedPipeline
        return RuleBasedPipeline(name="seniocare", **callbacks)
    raise ValueError(arch)
