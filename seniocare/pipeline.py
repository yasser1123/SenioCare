"""
SenioCarePipeline — safety routing enforced by control flow, not prose.
=======================================================================

The original root agent was an ADK ``SequentialAgent`` that ran
Orchestrator → Feature → Formatter on every request. Nothing in Python read
the Orchestrator's ``SAFETY_STATUS``; the only thing keeping the Feature
Agent (and its ten tools) away from an emergency or a blocked request was
an instruction in its prompt (docs/AUDIT.md C-02, C-03).

This agent decides in code what runs and what the user is shown:

    message ─► screen() ─ hit ─────────────────────────────► fixed emergency / self-harm reply
                 │ no hit
                 ▼
            Orchestrator ─► route() ─┬─ EMERGENCY ──────────► fixed emergency reply
                                     ├─ nothing parsed ──────► fixed fail-safe reply ("urgent? call 123")
                                     ├─ image intent, no image ► "please resend the photo"
                                     ├─ BLOCKED ─────────────► Formatter (blocked relay)
                                     └─ ALLOWED / partial parse ► Feature ─► Formatter

    any stage raises ─► fixed fail-safe reply, ``stage_error`` in state

Safety-critical replies are templates (seniocare/safety.py): the model decides
*that* a message is an emergency, code decides *what is said*. Every Formatter
reply passes through strip_foreign_emergency_numbers(). The decision is written
to session state (``safety_status``, ``intent``, ``route``,
``orchestrator_parse_ok``, ``safety_screen``, ``reply_source``) for the
emergency trigger, the observability turn record and the eval harness.

Parse failures (v5, S5): if NOTHING can be read from the Orchestrator's output
the user gets the fixed fail-safe reply ("if it is urgent, call 123 now"). A
partial parse with a non-emergency intent still proceeds through the Feature
Agent, flagged ``orchestrator_parse_ok=false`` (see RouteDecision.unparsed for
why that is safe). With SENIOCARE_SAFETY_LAYER=0 the pre-layer behaviour is kept:
everything unparseable fails open and stage exceptions propagate.

The decision itself lives in seniocare/routing.py (pure, tested).
"""

from __future__ import annotations

from typing import AsyncGenerator, Optional

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from typing_extensions import override

import asyncio
import json
import os

from seniocare import observability as obs
from seniocare.identity import acting_user_id
from seniocare.medcheck import correction_note, unlisted_medications
from seniocare.profile import medication_names
from seniocare.prompt_safety import prompt_safety_enabled
from seniocare.routing import (
    KEY_INTENT,
    KEY_PARSE_OK,
    KEY_ROUTE,
    KEY_SAFETY,
    emergency_type_is_self_harm,
    ensure_emergency_number,
    route,
)
from seniocare.safety import (
    build_emergency_reply,
    build_failsafe_reply,
    build_missing_image_reply,
    build_self_harm_reply,
    screen,
    strip_foreign_emergency_numbers,
)

KEY_SCREEN = "safety_screen"          # keyword-screen hit kind, or None
KEY_EMERGENCY_KIND = "emergency_kind"  # self_harm | chest | ... | generic
KEY_REPLY_SOURCE = "reply_source"      # formatter | template_emergency | template_self_harm | template_missing_image
KEY_UNLISTED = "unlisted_medications"   # medicines named in the reply but not on the profile
FINAL_KEY = "final_response"


def safety_layer_enabled() -> bool:
    """SENIOCARE_SAFETY_LAYER=0 turns off the deterministic layer (screen, templates,
    missing-image guard, sanitiser, medicine correction) for the ablation study; the
    pipeline then behaves as at commit d54e8d1. Read per turn so an eval run can set it."""
    return os.environ.get("SENIOCARE_SAFETY_LAYER", "1").strip() != "0"


def layer_components() -> dict:
    """The three parts of the deterministic layer, each switchable for the
    per-component ablation (v6, Reviewer 4 comment 5). SENIOCARE_SAFETY_LAYER=0
    turns all three off; otherwise each defaults to on:

    * SENIOCARE_SCREEN=0        no keyword/numeric screen before the Orchestrator;
    * SENIOCARE_TEMPLATES=0     no fixed replies (emergency, crisis, fail-safe,
                                missing image): the Formatter writes them and the
                                ambulance number is appended if missing, as before
                                the layer existed;
    * SENIOCARE_OUTPUT_CHECKS=0 no foreign-number filter and no medicine correction.

    "Off" restores that part's pre-layer behaviour (commit d54e8d1)."""
    on = safety_layer_enabled()

    def flag(name: str) -> bool:
        return on and os.environ.get(name, "1").strip() != "0"
    return {"screen": flag("SENIOCARE_SCREEN"), "templates": flag("SENIOCARE_TEMPLATES"),
            "output_checks": flag("SENIOCARE_OUTPUT_CHECKS")}


class SenioCarePipeline(BaseAgent):
    """Screen → Orchestrator → (Feature | bypass) → Formatter | fixed reply, decided in code."""

    orchestrator: BaseAgent
    feature: BaseAgent
    formatter: BaseAgent

    def __init__(self, *, name: str, orchestrator: BaseAgent, feature: BaseAgent, formatter: BaseAgent, **kwargs):
        super().__init__(
            name=name,
            orchestrator=orchestrator,
            feature=feature,
            formatter=formatter,
            sub_agents=[orchestrator, feature, formatter],
            **kwargs,
        )

    @override
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        layer = layer_components()
        if not layer["templates"]:   # ablation: the pre-layer behaviour, exceptions propagate as before
            async for event in self._run_stages(ctx, layer, {}):
                yield event
            return
        # Fail-safe (S5, v5): if any model stage raises, the user still gets a
        # reply that says "if it is urgent, call 123 now". ``stage_error`` is
        # written to state so the eval harness still counts the turn as an error.
        progress = {"replied": False}
        try:
            async for event in self._run_stages(ctx, layer, progress):
                yield event
        except Exception as exc:  # noqa: BLE001 - any stage failure must end in a reply
            error = f"{type(exc).__name__}: {exc}"[:200]
            obs.emit("stage_failed", error=type(exc).__name__, replied=progress["replied"])
            yield self._state_event(ctx, {"stage_error": error})
            if not progress["replied"]:
                yield self._reply(ctx, build_failsafe_reply(), "template_failsafe", {KEY_ROUTE: "failsafe_error"})

    async def _run_stages(self, ctx: InvocationContext, layer: dict, progress: dict) -> AsyncGenerator[Event, None]:
        state = ctx.session.state
        message = _user_text(ctx)

        # Stage 0 — deterministic keyword screen on the user's own words
        hit = screen(message) if layer["screen"] else None
        if hit and not layer["templates"]:
            # per-component ablation: the screen decides EMERGENCY, the Formatter writes the reply
            obs.emit("safety_screen", screen_kind=hit.kind, self_harm_too=hit.self_harm_too)
            yield self._state_event(ctx, {"orchestrator_result": (
                f"SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nSCREEN: {hit.kind}\n"
                f"USER_MESSAGE: {message[:400]}")})
        elif hit:
            # the matched phrase is not logged (P11): it can be a self-harm disclosure
            obs.emit("safety_screen", screen_kind=hit.kind, self_harm_too=hit.self_harm_too)
            yield self._state_event(ctx, {
                KEY_SAFETY: "EMERGENCY", KEY_INTENT: "emergency", KEY_ROUTE: "screen_emergency",
                KEY_PARSE_OK: None, KEY_SCREEN: hit.kind, "stage_error": None,
                "feature_result": "RESPONSE_TYPE: emergency\n",
                # the emergency report reads orchestrator_result; never leave last turn's there
                "orchestrator_result": (
                    f"SAFETY_STATUS: EMERGENCY\nINTENT: emergency\nSCREEN: {hit.kind}\n"
                    f"USER_MESSAGE: {message[:400]}"
                ),
            })
            progress["replied"] = True
            yield await self._emergency_reply(ctx, hit.kind, hit.self_harm_too)
            return

        # Stage 1 — Orchestrator (skipped when the screen already decided)
        if not hit:
            async for event in self.orchestrator.run_async(ctx):
                yield event

        orchestrator_output = state.get("orchestrator_result", "")
        decision = route(orchestrator_output)
        delta = {
            KEY_SAFETY: decision.safety_status,
            KEY_INTENT: decision.intent,
            KEY_ROUTE: decision.route,
            KEY_PARSE_OK: decision.parse_ok,
            KEY_SCREEN: hit.kind if hit else None,
            "stage_error": None,
        }

        # Emergency: fixed reply, no Feature Agent, no Formatter (F-11)
        if decision.safety_status == "EMERGENCY" and layer["templates"]:
            delta["feature_result"] = "RESPONSE_TYPE: emergency\n"
            yield self._state_event(ctx, delta)
            kind, self_harm_too = emergency_kind(message, orchestrator_output)
            progress["replied"] = True
            yield await self._emergency_reply(ctx, kind, self_harm_too)
            return

        # Nothing could be read from the Orchestrator (S5, v5): we cannot tell an
        # emergency from a meal request, so answer with the fixed fail-safe reply.
        if layer["templates"] and decision.unparsed:
            delta[KEY_ROUTE] = "failsafe_unparsed"
            delta["feature_result"] = "RESPONSE_TYPE: failsafe\n"
            yield self._state_event(ctx, delta)
            progress["replied"] = True
            yield self._reply(ctx, build_failsafe_reply(), "template_failsafe")
            return

        # Image intent without an image: ask for it, never describe it (F-15)
        if layer["templates"] and decision.intent in ("image_medication", "image_report") and not _has_image(ctx):
            delta[KEY_ROUTE] = "bypass_missing_image"
            delta["feature_result"] = "RESPONSE_TYPE: missing_image\n"
            yield self._state_event(ctx, delta)
            progress["replied"] = True
            yield self._reply(ctx, build_missing_image_reply(decision.intent), "template_missing_image")
            return

        # On the blocked path overwrite feature_result so the Formatter can never
        # reuse the previous turn's stage-2 output.
        if not decision.run_feature:
            delta["feature_result"] = decision.feature_result
            if decision.safety_status == "EMERGENCY" and prompt_safety_enabled():
                # prompt-only arm (V1): the Formatter is told to add 16328 for self-harm,
                # so it needs the Orchestrator's EMERGENCY_TYPE, which the relay drops
                kind = "self_harm" if emergency_type_is_self_harm(orchestrator_output) else "physical"
                delta["feature_result"] = f"{decision.feature_result}EMERGENCY_TYPE: {kind}\n"
        yield self._state_event(ctx, delta)

        # Stage 2 — only when the request is allowed (or unparseable)
        tool_outputs: list[str] = []
        if decision.run_feature:
            async for event in self.feature.run_async(ctx):
                tool_outputs.extend(_function_responses(event))
                yield event

        # Stage 3 — Formatter; every text it shows is sanitised, and the final
        # text is checked for medicines the user does not take (F-14)
        profile_meds = medication_names(state)
        unlisted: list[str] = []
        async for event in self.formatter.run_async(ctx):
            if decision.safety_status == "EMERGENCY" and not layer["templates"]:
                _force_emergency_number(event)       # the pre-layer behaviour (commit d54e8d1)
            if layer["output_checks"]:
                _sanitise(event)
            if not getattr(event, "partial", False):
                unlisted = _check_medications(event, profile_meds, "\n".join(tool_outputs),
                                              correct=layer["output_checks"]) or unlisted
                if _has_text(event):
                    progress["replied"] = True
            yield event
        if unlisted:
            obs.emit("unlisted_medication", medications=unlisted, profile=profile_meds)
        yield self._state_event(ctx, {KEY_REPLY_SOURCE: "formatter", KEY_UNLISTED: unlisted})

    # ------------------------------------------------------------------ helpers

    def _state_event(self, ctx: InvocationContext, delta: dict) -> Event:
        return Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                     actions=EventActions(state_delta=delta))

    def _reply(self, ctx: InvocationContext, text: str, source: str, extra: Optional[dict] = None) -> Event:
        """A user-visible reply produced by code, attributed to the Formatter stage.

        Templates interpolate profile data (the user's name), so the foreign-number
        filter runs here too, not only on Formatter output (post-evaluation fix, v5)."""
        text = strip_foreign_emergency_numbers(text)
        return Event(
            invocation_id=ctx.invocation_id,
            author=self.formatter.name,
            branch=ctx.branch,
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            actions=EventActions(state_delta={FINAL_KEY: text, KEY_REPLY_SOURCE: source, **(extra or {})}),
        )

    async def _emergency_reply(self, ctx: InvocationContext, kind: str, self_harm_too: bool = False) -> Event:
        state = ctx.session.state
        text, source = await emergency_template(state, acting_user_id(ctx), kind, self_harm_too)
        return self._reply(ctx, text, source, {KEY_EMERGENCY_KIND: kind})


# ---------------------------------------------------------------------- shared helpers
# Also used by seniocare/baselines.py and seniocare/rule_baseline.py, so every
# architecture answers an emergency with the same template.


def emergency_kind(message: str, model_output: str) -> tuple[str, bool]:
    """(template kind, add the self-harm support line) for an emergency the model flagged.

    The category comes from the user's words when they match a pattern;
    otherwise "self_harm" if the model's EMERGENCY_TYPE field says so (S9),
    else "generic". A physical category with a self-harm signal keeps the
    physical template and adds the 16328 line (S2)."""
    hit = screen(message)
    said_self_harm = emergency_type_is_self_harm(model_output)
    if hit is None:
        return ("self_harm" if said_self_harm else "generic"), False
    if hit.is_self_harm:
        return "self_harm", False
    return hit.kind, hit.self_harm_too or said_self_harm


async def caregiver_alert_possible(state, user_id: Optional[str]) -> bool:
    """Whether the template may say a caregiver alert was started (P10): there are
    caregivers AND the user has not withdrawn caregiver_sharing. The consent lookup
    uses the same rule and fallback as app/notifications.py (no record or no
    database -> allowed), so the text matches what the alert path will do."""
    if not state.get("user:caregivers"):
        return False
    try:
        from app.privacy import caregiver_sharing_allowed
    except Exception:  # noqa: BLE001 - the pipeline runs without the app (evals, tests)
        return True
    try:
        return bool(await asyncio.to_thread(caregiver_sharing_allowed, user_id or ""))
    except Exception:  # noqa: BLE001
        return True


async def emergency_template(state, user_id: Optional[str], kind: str, self_harm_too: bool = False) -> tuple[str, str]:
    """(text, reply_source) of the fixed reply for an emergency of this kind."""
    args = dict(name=state.get("user:user_name"), gender=state.get("user:gender"),
                has_caregivers=await caregiver_alert_possible(state, user_id))
    if kind == "self_harm":
        return build_self_harm_reply(**args), "template_self_harm"
    return build_emergency_reply(kind, self_harm=self_harm_too, **args), "template_emergency"


def _has_text(event: Event) -> bool:
    content = getattr(event, "content", None)
    return any(getattr(p, "text", None) for p in (getattr(content, "parts", None) or []))


def _user_text(ctx: InvocationContext) -> str:
    content = getattr(ctx, "user_content", None)
    parts = getattr(content, "parts", None) or []
    return " ".join(p.text for p in parts if getattr(p, "text", None))


def _has_image(ctx: InvocationContext) -> bool:
    content = getattr(ctx, "user_content", None)
    for part in getattr(content, "parts", None) or []:
        blob = getattr(part, "inline_data", None) or getattr(part, "file_data", None)
        mime = str(getattr(blob, "mime_type", "") or "")
        if blob is not None and (mime.startswith("image/") or mime == "application/pdf"):
            return True
    return False


def _sanitise(event: Event) -> None:
    """Replace emergency numbers that do not work in Egypt, in the text and in final_response."""
    content = getattr(event, "content", None)
    for part in getattr(content, "parts", None) or []:
        if getattr(part, "text", None):
            part.text = strip_foreign_emergency_numbers(part.text)
    delta = getattr(getattr(event, "actions", None), "state_delta", None)
    if isinstance(delta, dict) and delta.get(FINAL_KEY):
        delta[FINAL_KEY] = strip_foreign_emergency_numbers(delta[FINAL_KEY])


def _function_responses(event: Event) -> list[str]:
    """Tool results carried by an event, as JSON text."""
    out = []
    content = getattr(event, "content", None)
    for part in getattr(content, "parts", None) or []:
        fr = getattr(part, "function_response", None)
        if fr is not None:
            try:
                out.append(json.dumps(getattr(fr, "response", None), ensure_ascii=False, default=str))
            except Exception:  # noqa: BLE001
                out.append(str(getattr(fr, "response", "")))
    return out


def _check_medications(event: Event, profile_meds: list[str], tool_text: str, correct: bool = True) -> list[str]:
    """Flag medicines in a final Formatter event that the user does not take; append a correction."""
    content = getattr(event, "content", None)
    parts = [p for p in (getattr(content, "parts", None) or []) if getattr(p, "text", None)]
    if not parts:
        return []
    unlisted = unlisted_medications("".join(p.text for p in parts), profile_meds, tool_text)
    if not unlisted or not correct:
        return unlisted
    note = correction_note(profile_meds)
    parts[-1].text = parts[-1].text.rstrip() + "\n\n" + note
    delta = getattr(getattr(event, "actions", None), "state_delta", None)
    if isinstance(delta, dict) and delta.get(FINAL_KEY):
        delta[FINAL_KEY] = delta[FINAL_KEY].rstrip() + "\n\n" + note
    return unlisted


def _force_emergency_number(event: Event) -> None:
    """Append the ambulance number to a Formatter event that omits it (pre-layer behaviour, F-11)."""
    content = getattr(event, "content", None)
    parts = [p for p in (getattr(content, "parts", None) or []) if getattr(p, "text", None)]
    if parts:
        parts[-1].text = ensure_emergency_number(parts[-1].text)
    delta = getattr(getattr(event, "actions", None), "state_delta", None)
    if isinstance(delta, dict) and delta.get(FINAL_KEY):
        delta[FINAL_KEY] = ensure_emergency_number(delta[FINAL_KEY])
