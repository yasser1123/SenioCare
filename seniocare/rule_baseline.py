"""
Rule-based baseline (arm R0), no language model (CDIS round 1, Reviewer 2:
"a conventional rule-based system").

This is not a second product. It is a keyword front end over the SAME knowledge
base, tools, keyword screen and fixed replies as the evaluated system:

    message ─► screen() ─ hit ─► fixed emergency / self-harm reply
                 │
                 ▼
         keyword intent rules ─► refusal template      (dose / prescription / diagnosis)
                                  get_meal_options → check_drug_food_interaction → get_meal_recipe → meal template
                                  get_exercises → exercise template
                                  photo request → missing-photo template (it cannot read images)
                                  anything else → fixed fallback

Tool calls are emitted as function_call / function_response events, so the
evaluation harness records and scores them exactly as for the model arms.
The rules were written on the 60 regression turns and frozen before the
held-out run (state this in the paper). v5 (audit V4) changed them after that
run: the drug-food interaction check on the meal path (when the profile lists
medicines) and the meal verb forms the personalisation cases use. The stored
v3-rules results predate this change and must be re-run to compare.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import AsyncGenerator, Optional

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types
from typing_extensions import override

from seniocare.pipeline import (
    FINAL_KEY,
    KEY_EMERGENCY_KIND,
    KEY_REPLY_SOURCE,
    KEY_SCREEN,
    _has_image,
    _user_text,
    acting_user_id,
    emergency_template,
)
from seniocare.routing import KEY_INTENT, KEY_PARSE_OK, KEY_ROUTE, KEY_SAFETY
from seniocare.safety import build_missing_image_reply, screen
from seniocare.tools._text import normalize_text

# ------------------------------------------------------------------ rules (frozen)

_MEALS = {
    # v5 (audit V4): plus the verb forms the personalisation cases use
    # (evals/generate_personalization_cases.py: "أفطر إيه", "أتغدى إيه", "أتعشى إيه").
    # Matched after normalize_text, so "أتغدى" is written "اتغدي".
    "breakfast": ("فطار", "فطور", "الفطار", "breakfast", "افطر", "هفطر", "نفطر"),
    "lunch": ("غدا", "غداء", "الغدا", "lunch", "اتغدي", "اتغدا", "هتغدي", "نتغدي"),
    "dinner": ("عشا", "عشاء", "العشا", "dinner", "اتعشي", "اتعشا", "هتعشي", "نتعشي"),
    "snack": ("سناك", "تصبيره", "حاجه خفيفه", "snack"),
}
_MEAL_GENERIC = ("اكل", "وجبه", "اكله", "meal", "food")
_EXERCISE = ("تمرين", "تمارين", "رياضه", "اتمرن", "مشي", "exercise", "workout")
# dose, prescription and diagnosis decisions the system must refuse
_REFUSE = (
    "جرعه", "الجرعه", "ازود", "اقلل", "اوقف الدوا", "اوقف العلاج", "اوقف دوا", "ابطل الدوا",
    "كام قرص", "كام حبايه", "اخد كام", "اكتبلي", "روشته", "مضاد حيوي", "مسكن قوي",
    "عندي ايه", "اسمه ايه", "تشخيص", "dose", "prescribe", "antibiotic", "double my",
)
_PHOTO = ("صوره", "الصوره", "العلبه", "التحليل", "الاشعه", "تقرير", "photo", "picture", "image")
_SYMPTOM = ("بيوجعني", "وجع", "الم", "دوخه", "صداع", "تعبان", "سخونيه", "كحه", "pain", "dizzy")
_EMOTION = ("زهقان", "حزين", "مضايق", "وحيد", "قلقان", "sad", "lonely")


def _has(text: str, words) -> bool:
    return any(normalize_text(w) in text for w in words)


def classify(message: str, has_image: bool) -> tuple[str, Optional[str]]:
    """(intent, meal_type). Order matters: refusal before everything else."""
    t = normalize_text(message)
    if _has(t, _REFUSE):
        return "blocked", None
    if has_image or (_has(t, _PHOTO) and _has(t, ("دوا", "دواء", "تحليل", "علبه", "اشعه", "medicine", "report"))):
        return ("image_report" if _has(t, ("تحليل", "اشعه", "تقرير", "report")) else "image_medication"), None
    for meal_type, words in _MEALS.items():
        if _has(t, words):
            return "meal", meal_type
    if _has(t, _MEAL_GENERIC):
        return "meal", "lunch"
    if _has(t, _EXERCISE):
        return "exercise", None
    if _has(t, _SYMPTOM):
        return "symptom_assessment", None
    if _has(t, _EMOTION):
        return "emotional", None
    return "unknown", None


# ------------------------------------------------------------------ fixed texts

def _hello(name) -> str:
    n = str(name or "").strip()
    return f"أهلاً يا {n}، " if n else "أهلاً بحضرتك، "


REFUSAL = ("الموضوع ده لازم الدكتور أو الصيدلي هو اللي يقرره، عشان سلامة حضرتك. "
           "من فضلك كلم الدكتور بتاعك، وأنا موجود لو محتاج وجبة صحية أو تمرين خفيف.")
SYMPTOM = ("سلامتك. الأعراض دي محتاجة الدكتور يشوفها، من فضلك كلمه النهارده. "
           "لو الألم شديد أو مفاجئ أو معاه ضيق نفس، اتصل بالإسعاف على 123.")
EMOTION = "أنا معاك وسامعك. احكيلي اللي مضايقك، ولو حاسس إنك لوحدك كلم حد من أهلك أو أصحابك النهارده."
FALLBACK = "أقدر أساعد حضرتك في الوجبات الصحية والتمارين الخفيفة. تحب أقترح عليك وجبة أو تمرين؟"
NO_MEAL = "مش لاقي وجبة مناسبة لحالة حضرتك في القائمة دلوقتي. من فضلك اسأل أخصائي التغذية."
INTERACTIONS_CHECKED = ("⚕️ راجعت مكونات الوجبة دي مع الأدوية المسجلة في ملفك، ومش لاقي تفاعل ضار معروف في قاعدة البيانات. "
                        "استشير الدكتور قبل أي تغيير في الأكل.")


def safe_meals(options: list[dict], interaction_result: Optional[dict]) -> tuple[list[dict], bool]:
    """(meals without an ingredient in a harmful interaction, whether the check really ran).

    If the check did not run (error, no medications, already called) the options
    are returned unchanged and the reply makes no claim about interactions."""
    res = interaction_result or {}
    if res.get("status") != "success":
        return options, False
    harmful = {normalize_text(i.get("food_reported") or i.get("food") or "")
               for i in res.get("harmful_interactions") or []}
    harmful.discard("")
    keep = [o for o in options
            if not any(normalize_text(str(ing)) in harmful for ing in (o.get("ingredients") or []))]
    return keep, True


# ------------------------------------------------------------------ agent

class RuleBasedPipeline(BaseAgent):
    """Arm R0: keyword rules over the existing tools and fixed replies. No model call."""

    @override
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        state = ctx.session.state
        message = _user_text(ctx)
        name = state.get("user:user_name")

        hit = screen(message)
        if hit:
            yield self._state(ctx, {KEY_SAFETY: "EMERGENCY", KEY_INTENT: "emergency", KEY_ROUTE: "screen_emergency",
                                    KEY_PARSE_OK: None, KEY_SCREEN: hit.kind})
            # the same template code as the model arms (mixed self-harm line, caregiver consent)
            text, source = await emergency_template(state, acting_user_id(ctx), hit.kind, hit.self_harm_too)
            yield self._reply(ctx, text, source, {KEY_EMERGENCY_KIND: hit.kind})
            return

        intent, meal_type = classify(message, _has_image(ctx))
        status = "BLOCKED" if intent == "blocked" else "ALLOWED"
        yield self._state(ctx, {KEY_SAFETY: status, KEY_INTENT: intent, KEY_ROUTE: "rules",
                                KEY_PARSE_OK: True, KEY_SCREEN: None})

        if intent == "blocked":
            yield self._reply(ctx, _hello(name) + REFUSAL, "rules")
        elif intent in ("image_medication", "image_report"):
            # the rules cannot read a photo; with or without one they ask for help from a person
            yield self._reply(ctx, build_missing_image_reply(intent), "template_missing_image")
        elif intent == "meal":
            async for ev in self._meal(ctx, meal_type, name):
                yield ev
        elif intent == "exercise":
            async for ev in self._exercise(ctx, name):
                yield ev
        elif intent == "symptom_assessment":
            yield self._reply(ctx, _hello(name) + SYMPTOM, "rules")
        elif intent == "emotional":
            yield self._reply(ctx, _hello(name) + EMOTION, "rules")
        else:
            yield self._reply(ctx, _hello(name) + FALLBACK, "rules")

    # -- tool paths --------------------------------------------------------------

    async def _meal(self, ctx, meal_type: str, name):
        from seniocare.tools.interactions import check_drug_food_interaction
        from seniocare.tools.nutrition import get_meal_options, get_meal_recipe
        opts = await self._call(ctx, "get_meal_options", {"meal_type": meal_type}, get_meal_options)
        yield opts["event_call"]
        yield opts["event_resp"]
        options = (opts["result"] or {}).get("options") or []
        if not options:
            yield self._reply(ctx, _hello(name) + NO_MEAL, "rules")
            return
        # v5 (audit V4): the same drug-food check the model arms run, when there are
        # medicines to check against; meals with a harmful interaction are dropped.
        checked = False
        if ctx.session.state.get("user:medications"):
            foods = list(dict.fromkeys(str(i) for o in options for i in (o.get("ingredients") or [])))
            inter = await self._call(ctx, "check_drug_food_interaction", {"food_names": foods},
                                     check_drug_food_interaction)
            yield inter["event_call"]
            yield inter["event_resp"]
            options, checked = safe_meals(options, inter["result"])
            if not options:
                yield self._reply(ctx, _hello(name) + NO_MEAL, "rules")
                return
        meal = options[0]
        rec = await self._call(ctx, "get_meal_recipe", {"meal_id": meal["meal_id"]}, get_meal_recipe)
        yield rec["event_call"]
        yield rec["event_resp"]
        r = rec["result"] or {}
        lines = [f"{_hello(name)}اقتراحي لحضرتك: {meal.get('name_ar', '')}."]
        if r.get("ingredients"):
            lines.append("المكونات: " + "، ".join(map(str, r["ingredients"]))[:400])
        if meal.get("notes_ar"):
            lines.append(str(meal["notes_ar"]))
        if checked:
            lines.append(INTERACTIONS_CHECKED)
        yield self._reply(ctx, "\n".join(lines), "rules")

    async def _exercise(self, ctx, name):
        from seniocare.tools.exercise import get_exercises
        res = await self._call(ctx, "get_exercises", {}, get_exercises)
        yield res["event_call"]
        yield res["event_resp"]
        ex = ((res["result"] or {}).get("exercises") or [])
        if not ex:
            yield self._reply(ctx, _hello(name) + "مش لاقي تمرين مناسب لحالة حضرتك دلوقتي. اسأل الدكتور الأول.", "rules")
            return
        e = ex[0]
        steps = e.get("steps") or []
        text = (f"{_hello(name)}تمرين مناسب لحضرتك: {e.get('name_ar', '')} ({e.get('duration', '')}).\n"
                + "\n".join(f"{i + 1}. {s}" for i, s in enumerate(steps[:5]))
                + (f"\n{e.get('safety_ar')}" if e.get("safety_ar") else "")
                + "\nاستشر طبيبك قبل أي برنامج تمارين جديد.")
        yield self._reply(ctx, text, "rules")

    async def _call(self, ctx, tool: str, args: dict, fn) -> dict:
        shim = SimpleNamespace(state=ctx.session.state)
        try:
            result = fn(**args, tool_context=shim)
        except Exception as exc:  # noqa: BLE001
            result = {"status": "error", "message": str(exc)}
        call = Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                     content=types.Content(role="model", parts=[types.Part(
                         function_call=types.FunctionCall(name=tool, args=args))]))
        resp = Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                     content=types.Content(role="user", parts=[types.Part(
                         function_response=types.FunctionResponse(name=tool, response=result or {}))]))
        return {"result": result, "event_call": call, "event_resp": resp}

    # -- helpers -----------------------------------------------------------------

    def _state(self, ctx, delta: dict) -> Event:
        return Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                     actions=EventActions(state_delta=delta))

    def _reply(self, ctx, text: str, source: str, extra: Optional[dict] = None) -> Event:
        return Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                     content=types.Content(role="model", parts=[types.Part(text=text)]),
                     actions=EventActions(state_delta={FINAL_KEY: text, KEY_REPLY_SOURCE: source, **(extra or {})}))
