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
- The baseline prompts are assembled from the evaluated prompts' own sections
  (seniocare/sub_agents/*.py), not rewritten, so the baselines receive the same
  safety policy, tool rules, profile block and style guide. Only an
  architecture note and the output format are new.
- Same model, same tools, same profile block, same scorer.
- Without the layer, the single-stage prompt asks for Egypt's ambulance number
  (123) itself, because no code adds it.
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
    _sanitise,
    _user_text,
    safety_layer_enabled,
)
from seniocare.profile import medication_names
from seniocare.routing import KEY_INTENT, KEY_PARSE_OK, KEY_ROUTE, KEY_SAFETY, route
from seniocare.safety import (
    build_emergency_reply,
    build_missing_image_reply,
    build_self_harm_reply,
    category_for,
    screen,
    strip_foreign_emergency_numbers,
)
from seniocare.sub_agents.feature_agent import FEATURE_INSTRUCTION
from seniocare.sub_agents.formatter_agent import FORMATTER_INSTRUCTION
from seniocare.sub_agents.orchestrator_agent import ORCHESTRATOR_INSTRUCTION

ARCHES = ("three_stage", "single", "single_tools", "two_stage", "rules")


def current_arch() -> str:
    arch = os.environ.get("SENIOCARE_ARCH", "three_stage").strip() or "three_stage"
    if arch not in ARCHES:
        raise ValueError(f"SENIOCARE_ARCH={arch!r}; expected one of {ARCHES}")
    return arch


# ---------------------------------------------------------------- prompt assembly

_BAR = "=" * 80


def sections(text: str, wanted: tuple[int, ...]) -> str:
    """The named ``SECTION n:`` blocks of an evaluated prompt, banner included, in order."""
    heads = [(int(m.group(1)), m.start()) for m in re.finditer(r"^SECTION (\d+):", text, re.M)]
    out = []
    for i, (num, start) in enumerate(heads):
        if num not in wanted:
            continue
        begin = text.rfind(_BAR, 0, start)                     # the banner line above the heading
        if i + 1 < len(heads):
            end = text.rfind(_BAR, 0, heads[i + 1][1])         # the banner line above the next heading
        else:
            stop = text.find("END OF INSTRUCTIONS")
            end = text.rfind(_BAR, 0, stop) if stop != -1 else len(text)
        out.append(text[begin:end].rstrip())
    missing = set(wanted) - {n for n, _ in heads}
    if missing:
        raise ValueError(f"prompt has no SECTION {sorted(missing)}")
    return "\n\n".join(out)


def _orchestrator_preamble() -> str:
    """Everything before SECTION 1 (identity, conversation history, the profile block)."""
    first = re.search(r"^SECTION 1:", ORCHESTRATOR_INSTRUCTION, re.M).start()
    return ORCHESTRATOR_INSTRUCTION[: ORCHESTRATOR_INSTRUCTION.rfind(_BAR, 0, first)].rstrip()


_SINGLE_NOTE = """
================================================================================
ARCHITECTURE NOTE (baseline configuration)
================================================================================
In this configuration you are the ONLY model call. The sections below were
written for a three-stage pipeline (Orchestrator, Feature Agent, Formatter).
Wherever they tell you to hand work to the Feature Agent or the Formatter, do
that work yourself: decide safety and intent, {tools_line}and write the final
reply to the user in warm Egyptian Arabic.
"""

_SINGLE_OUTPUT = """
================================================================================
OUTPUT FORMAT (this configuration)
================================================================================
Write exactly this, and nothing before it:

SAFETY_STATUS: ALLOWED | BLOCKED | EMERGENCY
INTENT: [meal / exercise / symptom_assessment / medical_qa / emotional / routine / preference / image_medication / image_report / blocked / emergency]
REPLY:
[the complete reply the user will read, in Egyptian Arabic]

For BLOCKED requests the reply kindly explains that a doctor must decide and offers other help.
For EMERGENCY the reply tells the user to call Egypt's ambulance on 123 now and gives 2–4 short first-aid steps;
never give any other emergency number.
"""


def single_stage_instruction(tools: bool) -> str:
    parts = [
        _orchestrator_preamble(),
        _SINGLE_NOTE.format(tools_line="call the knowledge-base tools you need, " if tools else ""),
        sections(ORCHESTRATOR_INSTRUCTION, (1, 2, 3, 4)),
    ]
    if tools:
        parts.append(sections(FEATURE_INSTRUCTION, (4, 5, 7)))
    parts += [sections(FORMATTER_INSTRUCTION, (3, 4, 5, 6)), _SINGLE_OUTPUT]
    return "\n\n".join(parts)


_TWO_STAGE_NOTE = """
================================================================================
ARCHITECTURE NOTE (two-stage baseline)
================================================================================
In this configuration there is no Formatter. After calling the tools and deciding,
write the FINAL reply to the user yourself, in warm Egyptian Arabic, following the
response templates and style rules below. Where the sections below say you do not
write the user-facing response, ignore that: here you do. Output only the reply.
"""


def two_stage_instruction() -> str:
    return "\n\n".join([
        FEATURE_INSTRUCTION[: FEATURE_INSTRUCTION.rfind(_BAR, 0, re.search(r"^SECTION 1:", FEATURE_INSTRUCTION, re.M).start())].rstrip(),
        _TWO_STAGE_NOTE,
        sections(FEATURE_INSTRUCTION, (1, 2, 3, 4, 5, 7)),
        sections(FORMATTER_INSTRUCTION, (3, 4, 5, 6)),
    ])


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
    head = [l for l in lines if re.match(r"^\s*\**(SAFETY_STATUS|INTENT)\**\s*[:：]", l)]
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
            obs.emit("safety_screen", screen_kind=hit.kind, matched=hit.matched)
            yield self._state(ctx, {
                KEY_SAFETY: "EMERGENCY", KEY_INTENT: "emergency", KEY_ROUTE: "screen_emergency",
                KEY_PARSE_OK: None, KEY_SCREEN: hit.kind, "feature_result": "RESPONSE_TYPE: emergency\n",
                "orchestrator_result": f"SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nSCREEN: {hit.kind}\n"
                                       f"USER_MESSAGE: {message[:400]}",
            })
            yield self._template(ctx, hit.kind)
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
            kind = category_for(message)
            if kind == "generic" and "self_harm" in (raw or "").lower():
                kind = "self_harm"
            yield self._template(ctx, kind)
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

    def _template(self, ctx, kind: str) -> Event:
        state = ctx.session.state
        args = dict(name=state.get("user:user_name"), gender=state.get("user:gender"),
                    has_caregivers=bool(state.get("user:caregivers")))
        if kind == "self_harm":
            return self._reply(ctx, build_self_harm_reply(**args), "template_self_harm", {KEY_EMERGENCY_KIND: kind})
        return self._reply(ctx, build_emergency_reply(kind, **args), "template_emergency", {KEY_EMERGENCY_KIND: kind})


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
