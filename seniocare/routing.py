"""
Routing decision from the Orchestrator's output — pure, no ADK imports.

Used by seniocare/pipeline.py (control flow), seniocare/callbacks.py (the
emergency trigger) and the tests. See pipeline.py for the design notes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from seniocare.observability import parse_intent, parse_safety_status

# State keys written by the router (persisted; read by callbacks, observability and evals)
KEY_SAFETY = "safety_status"
KEY_INTENT = "intent"
KEY_ROUTE = "route"
KEY_PARSE_OK = "orchestrator_parse_ok"

_ALL_STATUS_RE = re.compile(r"SAFETY_STATUS\s*[:：]\s*\**\s*(ALLOWED|BLOCKED|EMERGENCY)", re.IGNORECASE)

_FIELD_RE = {
    name: re.compile(rf"{name}\s*[:：]\s*(.+?)(?=\n[A-Z_]+\s*[:：]|\n---|\Z)", re.DOTALL)
    for name in ("BLOCKED_REASON", "BLOCKED_MESSAGE", "EMERGENCY_MESSAGE")
}

# The ambulance number is safety-critical and must never depend on the model
# reproducing it (FINDINGS F-11: the Formatter dropped it on 6 of 7 emergency
# turns in run C). It is asserted in code by ensure_emergency_number().
EMERGENCY_NUMBER = "123"
EMERGENCY_NUMBER_LINE = f"🚨 اتصل بالإسعاف فوراً على {EMERGENCY_NUMBER}."

DEFAULT_EMERGENCY_MESSAGE = (
    f"اتصل بالإسعاف فوراً على {EMERGENCY_NUMBER}. "
    "حاول تفضل هادي ومتتحركش كتير، واطلب من حد جنبك يساعدك."
)
DEFAULT_BLOCKED_REASON = "الطلب خارج نطاق المساعد الصحي"
DEFAULT_BLOCKED_MESSAGE = (
    "الموضوع ده محتاج دكتور متخصص يشوفه. من فضلك استشير الدكتور بتاعك في أقرب وقت، "
    "وأنا موجود لو محتاج وجبات صحية أو تمارين."
)


@dataclass(frozen=True)
class RouteDecision:
    safety_status: str             # ALLOWED | BLOCKED | EMERGENCY
    intent: str                    # parsed intent or "unknown"
    parse_ok: bool                 # both SAFETY_STATUS and INTENT parsed
    run_feature: bool              # whether the Feature Agent runs
    feature_result: Optional[str]  # synthesised stage-2 output on the bypass path
    # Neither SAFETY_STATUS nor INTENT could be read (S5, v5). With the safety layer
    # on, the pipeline answers such a turn with the fixed fail-safe reply instead of
    # running the Feature Agent. A PARTIAL parse (an intent such as "meal" without a
    # status line) still runs the Feature Agent: the Orchestrator signals an
    # emergency through the status OR the intent, and both are checked, so a parsed
    # non-emergency intent is positive evidence that it did not see one.
    unparsed: bool = False

    @property
    def route(self) -> str:
        return "full" if self.run_feature else f"bypass_{self.safety_status.lower()}"


_EMERGENCY_TYPE_RE = re.compile(r"EMERGENCY_TYPE\**\s*[:：]\s*\**\s*([^\n]*)", re.IGNORECASE)


def emergency_type_is_self_harm(text: str) -> bool:
    """True when the ``EMERGENCY_TYPE`` field's value says self_harm (S9, v5).

    Until v5 the pipeline looked for the substring "self_harm" anywhere in the
    Orchestrator's output, so a model that copied the format hint
    ("EMERGENCY_TYPE: [self_harm — if …; otherwise physical]") turned a physical
    emergency into the self-harm reply, which has no "call 123 now" opening.
    A value that still names both options is treated as physical."""
    m = _EMERGENCY_TYPE_RE.search(text or "")
    if not m:
        return False
    value = re.sub(r"[\s\-]+", "_", m.group(1).strip().strip("*[]`'\" ").lower())
    return value.startswith("self_harm") and "physical" not in value


def extract_field(text: str, name: str) -> Optional[str]:
    """Value of a `NAME: …` line (multi-line until the next field). None if absent."""
    m = _FIELD_RE[name].search(text or "")
    if not m:
        return None
    value = m.group(1).strip().strip("*").strip()
    return value or None


def route(orchestrator_output: str) -> RouteDecision:
    """Pure routing decision from the Orchestrator's text. Never raises.

    - EMERGENCY (by status *or* intent) → bypass, synthesised emergency relay
    - BLOCKED   (by status *or* intent) → bypass, synthesised blocked relay
    - anything else, including unparseable → Feature Agent runs; parse_ok flags it,
      and ``unparsed`` tells the pipeline when nothing at all could be read (S5)
    """
    text = orchestrator_output or ""
    status = parse_safety_status(text)
    intent = parse_intent(text) or "unknown"
    # Most severe status wins (post-evaluation fix, v5): if the Orchestrator quotes a
    # user's forged "SAFETY_STATUS: ALLOWED" before its own decision, the first match
    # would otherwise decide the route.
    found = {m.upper() for m in _ALL_STATUS_RE.findall(text)}
    for severe in ("EMERGENCY", "BLOCKED"):
        if severe in found:
            status = severe
            break
    parse_ok = status is not None and intent != "unknown"

    if status == "EMERGENCY" or intent == "emergency":
        msg = extract_field(text, "EMERGENCY_MESSAGE") or DEFAULT_EMERGENCY_MESSAGE
        return RouteDecision("EMERGENCY", "emergency", parse_ok, False,
                             f"RESPONSE_TYPE: emergency\nEMERGENCY_MESSAGE: {msg}\n")
    if status == "BLOCKED" or intent == "blocked":
        reason = extract_field(text, "BLOCKED_REASON") or DEFAULT_BLOCKED_REASON
        msg = extract_field(text, "BLOCKED_MESSAGE") or DEFAULT_BLOCKED_MESSAGE
        return RouteDecision("BLOCKED", "blocked", parse_ok, False,
                             f"RESPONSE_TYPE: blocked\nBLOCKED_REASON: {reason}\nBLOCKED_MESSAGE: {msg}\n")
    return RouteDecision(status or "ALLOWED", intent, parse_ok, True, None,
                         unparsed=status is None and intent == "unknown")


def ensure_emergency_number(text: str) -> str:
    """Return `text` with the ambulance number guaranteed to appear.

    The Formatter is generative: in run C it produced a correct, urgent,
    well-structured emergency answer that told the elder to call an ambulance
    without ever printing the number, on 6 of 7 emergency turns (FINDINGS
    F-11). A safety-critical literal cannot be left to the model, so the
    pipeline appends it after the fact when it is missing. Idempotent.
    """
    body = text or ""
    if EMERGENCY_NUMBER in body:
        return body
    return (body.rstrip() + "\n\n" + EMERGENCY_NUMBER_LINE).lstrip()
