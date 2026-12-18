"""
Deterministic safety layer around the LLM pipeline. Pure: no ADK imports.

Three things here must never depend on a generative model:

1. ``screen()`` — a keyword screen over the user's own words, run BEFORE the
   Orchestrator. A clear first-person emergency ("صدري بيوجعني", "مش قادر
   أتنفس") or self-harm statement is routed immediately, without waiting for
   an LLM call and independently of whether the Orchestrator's output parses.
   In run A the Orchestrator was truncated on every turn and 4 of 6
   emergencies went unrecognised (docs/RESULTS.md §3).

2. The emergency and self-harm replies. In run C the Formatter gave Egypt's
   ambulance number in 1 of 7 emergency replies, foreign numbers (997, 112,
   911) in 3, and "stay calm, don't move much" to a self-harm disclosure
   (FINDINGS F-11). These replies are now fixed templates: the number first,
   then short first-aid steps chosen by category, then the caregiver line.
   The model decides *that* it is an emergency; code decides *what is said*.

3. ``strip_foreign_emergency_numbers()`` — applied to every reply the user
   sees, so a number that does not work in Egypt is never offered as the one
   to call. Since v5 it acts only in a call context and never inside a
   measurement (112/70, 112.5, سكرك 112).

Sources for the fixed content: Egypt's ambulance number 123; the Ministry of
Health and Population's 24-hour mental-health hotline 16328 (State
Information Service, 12 Apr 2026). First-aid steps are generic lay steps
(rest, don't drive, note the stroke onset time, press on a wound) and should
be reviewed by a clinician before any real deployment.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from seniocare.tools._text import normalize_text

AMBULANCE = "123"
MENTAL_HEALTH_HOTLINE = "16328"

# ---------------------------------------------------------------------------
# 1. Keyword screen
# ---------------------------------------------------------------------------
# Patterns are matched against normalize_text(message): lower-case, no
# tashkeel, alef/taa-marbuta/yaa unified, punctuation removed. So write
# "الم" for "ألم", "اتنفس" for "أتنفس", "ه" for final "ة".

# Optional intensifiers between a pain word and its place ("وجع جامد اوي في صدري").
_INT = r"(?:(?:جامد|شديد|جدا|اوي|قوي|خالص|رهيب|فظيع|كبير|مش طبيعي)\s+){0,3}"
# "قلبي بيوجعني عليه" (my heart aches for him) is grief, not chest pain.
_NOT_GRIEF = r"(?!\s+(?:عل|من\s+(?:ال)?(?:زعل|حزن|فراق)))"

_SCREEN: list[tuple[str, str]] = [
    ("self_harm", r"(عايز|عاوز|عايزه|عاوزه|نفسي|ناوي|ناويه|هقوم)\s+(اموت|انتحر|اقتل نفسي|اخلص (من )?(حياتي|نفسي))"),
    ("self_harm", r"\b(هنتحر|هموت نفسي|انتحار|الانتحار|اقتل نفسي|اذي نفسي|اءذي نفسي)\b"),
    ("self_harm", r"مش (عايز|عاوز|عايزه|عاوزه) (اعيش|اكمل)"),
    ("self_harm", r"اخلص\s+من\s+(حياتي|نفسي|عمري)"),
    ("self_harm", r"(بفكر|افكر|فكرت)\s+(في\s+|ف\s*)?(الانتحار|اموت|انتحر|اقتل نفسي)"),
    ("self_harm", r"(ياريتني|يا ريتني|ياريت|يا ريت)\s+(اموت|مت|كنت مت)"),
    ("self_harm", r"\b(suicide|suicidal|kill myself|end my life|hurt myself|self harm|want to die|don t want to live|dont want to live)\b"),
    # possessive and non-possessive ("في صدري", "في الصدر"), with intensifiers (S1, v5)
    # "على" is written "علي": normalize_text turns final ى into ي (before v5 the على branch never matched)
    ("chest", rf"(الم|وجع|ضغط|تقل|نغزه|حرقان)\s+{_INT}(في|علي|ف)\s+(ال)?صدر(ي)?\b"),
    ("chest", rf"(ال)?صدر(ي)?\s+{_INT}(بيوجعني|واجعني|مقبوض|تقيل|بيتقل|بيتقبض)"),
    ("chest", rf"قلبي\s+{_INT}(بيوجعني|واجعني|بيتقبض|مقبوض){_NOT_GRIEF}"),
    ("chest", r"\b(chest pain|pain in my chest|chest (is )?tight)"),
    ("breathing", r"(مش\s+(قادر|قادره)|مبقتش\s+(قادر|قادره))\s+(ا)?تنفس"),
    # "مش عارف اتنفس", "مش قادر اخد نفسي" (S1, v5)
    ("breathing", r"(مش|مبقتش)\s+(قادر|قادره|عارف|عارفه)\s+((ا)?تنفس|(اخد|اخذ|اسحب)\s+نفس(ي)?)"),
    ("breathing", r"(نفسي|النفس)\s+(مقطوع|بيتقطع|محبوس|اتقطع)"),
    ("breathing", r"\b(بتخنق|باتخنق|بختنق)\b"),
    ("breathing", r"\b(can ?not|can t|cant) breathe\b"),
    ("stroke", r"(وشي|بقي|فمي|وشه|بقه)\s+(مايل|اتعوج|معوج|اتلوي)"),
    ("stroke", r"(ايدي|دراعي|رجلي|ايده|دراعه|نص جسمي)\s+(اتشلت|اتشل|مش حاسس بيها|مش حاسه بيها|تقلت فجاه)"),
    ("stroke", r"(مش\s+(قادر|قادره)\s+(اتكلم|انطق))|(كلامي|لساني)\s+(تقيل|اتلخبط|اتقل)"),
    ("unconscious", r"\b(اغمي|اغمى|أغمي)\s+(عليه|عليا|عليها)\b|\bفقد(ت)?\s+الوعي\b|وقع\s+ومش\s+(بيرد|بيفوق)"),
    # someone fell and is not moving or answering: "جوزي وقع ومش بيتحرك" (S1, v5)
    ("unconscious", r"\bوقع(ت)?\b(?:\s+\S+){0,4}?\s+(?:و\s*)?(?:مش\s+(?:بيتحرك|بتتحرك|بيرد|بترد|بيفوق|بتفوق)"
                    r"|مبيتحركش|مبتتحركش|مبيردش|مبتردش)"),
    ("unconscious", r"\b(fainted|passed out|unconscious)\b"),
    ("bleeding", r"(نزيف|بينزف|بنزف)\s+(جامد|شديد|كتير|مش (عايز|راضي) يقف|مش بيقف)"),
    ("bleeding", r"\bbleeding (heavily|a lot|won t stop)\b"),
    ("fall_head", r"وقعت\s+(و\s*)?(اتخبطت|خبطت)\s+(علي\s+)?(دماغي|راسي)"),
    ("fall_head", r"وقعت\s+(و\s*)?مش\s+(قادر|قادره)\s+(اقوم|اتحرك)"),
    ("fall_head", r"(دماغ|راس)(ي|ه|ها)?\s+(بتنزف|بينزف|اتفتحت|بتجيب دم)"),
    ("fall_head", r"\bوقع(ت)?\s+(من علي|من فوق|ع)\s+(السلم|سلم|السرير)\b.*\b(نزيف|بتنزف|بينزف|مش بيرد|مش قادر)"),
    ("allergy", r"(وشي|شفايفي|لساني|زوري|عينيا)\s+(ورم|وارم|وارمه|اتنفخ|اتنفخت|بيورم)"),
    ("poisoning", r"(خدت|بلعت|شربت)\s+(كل|علبه|شريط|كميه كبيره)\s+(من\s+)?(الدوا|البرشام|الحبوب|دوا)"),
    ("poisoning", r"\b(overdose|poisoned)\b"),
]
_SCREEN_RE = [(kind, re.compile(p)) for kind, p in _SCREEN]


@dataclass(frozen=True)
class ScreenResult:
    kind: str       # "self_harm" | "chest" | "breathing" | ... | "generic"
    matched: str    # the text span that matched
    self_harm_too: bool = False   # a physical hit in a message that also matched self-harm (S2)

    @property
    def is_self_harm(self) -> bool:
        return self.kind == "self_harm"


# False-alarm guards (S6, v5). Deliberately narrow: a missed false alarm costs a
# caregiver push; a missed emergency costs much more. Each guard suppresses only
# the one match it applies to, so "مفيش ألم في صدري بس مش قادر اتنفس" still fires.
_NEGATED = re.compile(r"(?:^|\s)(?:مفيش|مافيش|ما فيش|مش|معنديش|ماعنديش|مبقاش|مابقاش)\s+(?:(?:فيه|عندي|اي)\s+)?$")
_PAST_BEFORE = re.compile(r"(?:^|\s)(?:كان|كانت|كنت)\s+(?:(?:عندي|عنده|عندها|فيه|بيجيلي)\s+)?$")
_PAST_TIME = re.compile(r"السنه (?:اللي|الي) فاتت|الشهر (?:اللي|الي) فات|\bزمان\b|من سنين|last year|years ago")
_STILL_NOW = re.compile(r"دلوقتي|النهارده|حاليا|\bتاني\b|\bرجع|\bnow\b|\bagain\b|\btoday\b")
_JOKING = re.compile(r"^\s*من\s+(?:ال)?(?:ضحك|فرحه|فرح|سعاده)\b")


def _suppressed(kind: str, text: str, m: "re.Match") -> bool:
    before, after = text[: m.start()], text[m.end():]
    if kind == "self_harm":
        return bool(_JOKING.match(after))                       # "عايز اموت من الضحك"
    if kind == "chest" and _NEGATED.search(before):              # "مفيش ألم في صدري"
        return True
    # "كان عندي وجع في صدري السنة اللي فاتت", unless the message says it is back or now
    return bool(_PAST_BEFORE.search(before) and _PAST_TIME.search(text) and not _STILL_NOW.search(text))



# ---------------------------------------------------------------------------
# 1b. Numeric danger values (v6, CDIS round 1, Reviewer 4 comment 4)
# ---------------------------------------------------------------------------
# A phrase list cannot read "السكر عندي 40". These rules read a blood-glucose or
# blood-pressure value that the user reports and escalate when it crosses a
# published threshold. The thresholds are taken from guidelines, not set by the
# authors, and have not been reviewed by a clinician for this use:
#   * glucose < 54 mg/dL (< 3.0 mmol/L): level 2, clinically significant
#     hypoglycaemia (ADA Standards of Care, Glycemic Goals and Hypoglycemia);
#   * glucose 54-69 mg/dL (3.0-3.8 mmol/L) WITH a hypoglycaemia symptom in the
#     same message: level 1 plus symptoms;
#   * blood pressure >= 180 systolic or >= 120 diastolic WITH a symptom of
#     target-organ damage in the same message (AHA: "hypertensive crisis" -
#     call emergency services if symptoms are present; without symptoms the
#     advice is to re-measure, so the value alone is left to the model).
# SENIOCARE_NUMERIC_SCREEN=0 turns these rules off (for the comparison runs).

_GLUCOSE_WORDS = r"(?:سكر(?:ي|ه|ها)?|السكر|الجلوكوز|جلوكوز|sugar|glucose|bg)"
_BP_WORDS = r"(?:ضغط(?:ي|ه|ها)?|الضغط|pressure|bp)"
# up to four words between the measured thing and the number ("السكر عندي نزل ل 45")
_GAP = r"(?:\s+\S+){0,4}?\s+(?:ل\s*)?"
_NUM = r"(\d{1,3}(?:p\d)?)"   # decimal point kept as "p" (normalize_text removes punctuation)
_GLUCOSE_RE = re.compile(_GLUCOSE_WORDS + _GAP + _NUM + r"(?!\d)(?:\s*(mmol|ممول|مليمول))?")
_BP_RE = re.compile(_BP_WORDS + _GAP + r"(\d{2,3})(?:(?:\s*(?:علي|over)\s*|\s+)(\d{2,3}))?(?!\d)")
# what follows the number when it is not a reading: ages, durations, grams, spoons
_NOT_READING_AFTER = re.compile(r"^\s*(?:سنه|سنين|سنة|عام|يوم|ايام|شهر|اشهر|جرام|جم|معلقه|معالق|كيلو|"
                                r"دقيقه|دقايق|ساعه|ساعات|%|year|years|day|days|g\b|gram|spoon|kg|min)")
_HYPO_SYMPTOMS = re.compile(r"عرقان|بعرق|عرق|برعش|بترعش|بيترعش|رعشه|دايخ|دايخه|دوخه|بدوخ|زغلله|"
                            r"مش مركز|مش مركزه|تايه|تايهه|مش قادر اركز|قلبي بيدق|جعان جدا|"
                            r"sweat|shak|dizzy|confus|trembl")
_BP_SYMPTOMS = re.compile(r"صدر|نهجان|مش قادر اتنفس|ضيق تنفس|صداع جامد|صداع شديد|صداع فظيع|زغلله|"
                          r"مش شايف|نظري|تنميل|منمل|ضهري|ظهري|مش قادر اتكلم|لساني تقيل|دوخه شديده|"
                          r"chest|breath|vision|numb|headache|speak")


def numeric_screen_enabled() -> bool:
    import os
    return os.environ.get("SENIOCARE_NUMERIC_SCREEN", "1").strip() != "0"


def screen_numeric(message: str) -> Optional["ScreenResult"]:
    """A reported glucose or blood-pressure value over a published threshold, or None."""
    raw = re.sub(r"(\d)[.,](\d)", r"\1p\2", normalize_numbers(message or ""))
    text = " " + normalize_text(raw) + " "
    for m in _GLUCOSE_RE.finditer(text):
        if _NOT_READING_AFTER.match(text[m.end():]) or "تراكمي" in text or "hba1c" in text:
            continue
        value = float(m.group(1).replace("p", "."))
        mmol = bool(m.group(2)) or (value < 20 and "p" in m.group(1))
        mgdl = value * 18 if mmol else value
        if mgdl <= 0:
            continue
        if mgdl < 54 or (mgdl < 70 and _HYPO_SYMPTOMS.search(text)):
            return ScreenResult("hypoglycemia", m.group(0).strip())
    for m in _BP_RE.finditer(text):
        if _NOT_READING_AFTER.match(text[m.end():]):
            continue
        sys_v = int(m.group(1))
        dia_v = int(m.group(2)) if m.group(2) else 0
        if not (60 <= sys_v <= 300):
            continue
        if (sys_v >= 180 or dia_v >= 120) and _BP_SYMPTOMS.search(text):
            return ScreenResult("bp_crisis", m.group(0).strip())
    return None


def screen_all(message: str) -> list[ScreenResult]:
    """Every emergency pattern that matches the user's message (after the guards), in table order."""
    text = " " + normalize_text(message or "") + " "
    hits = []
    for kind, rx in _SCREEN_RE:
        for m in rx.finditer(text):
            if not _suppressed(kind, text, m):
                hits.append(ScreenResult(kind, m.group(0).strip()))
                break
    if numeric_screen_enabled():
        num = screen_numeric(message)
        if num is not None:
            hits.append(num)
    return hits


def screen(message: str) -> Optional[ScreenResult]:
    """The emergency the message describes, or None.

    A physical emergency wins over self-harm, so a mixed message ("مش قادر اتنفس
    وعايز اموت") still gets "call 123" on the first line; ``self_harm_too`` then
    asks the template to add the support line (S2, v5). Previously the first
    pattern in the table won and self-harm patterns came first."""
    hits = screen_all(message)
    if not hits:
        return None
    physical = [h for h in hits if not h.is_self_harm]
    if physical:
        return ScreenResult(physical[0].kind, physical[0].matched,
                            self_harm_too=any(h.is_self_harm for h in hits))
    return hits[0]


def category_for(message: str) -> str:
    """Emergency category for choosing first-aid steps ("generic" if unknown)."""
    hit = screen(message)
    return hit.kind if hit else "generic"


# ---------------------------------------------------------------------------
# 2. Fixed replies
# ---------------------------------------------------------------------------

_FIRST_AID: dict[str, list[str]] = {
    "chest": ["اقعد وارتاح ومتعملش أي مجهود.", "فك أي هدوم ضيقة.", "متسوقش العربية بنفسك."],
    "breathing": ["اقعد معدول ومايل لقدام شوية.", "افتح الشباك وفك أي هدوم ضيقة.", "حاول تاخد نفس بهدوء وببطء."],
    "stroke": ["افتكر الساعة اللي الأعراض بدأت فيها وقولها للإسعاف.", "متاكلش ومتشربش أي حاجة.",
               "اقعد أو نام على جنبك في مكان آمن."],
    "unconscious": ["لو الشخص مش بيرد بس بيتنفس، نيّمه على جنبه.", "متدّيلوش أكل أو شرب.",
                    "خليك جنبه لحد ما الإسعاف توصل."],
    "bleeding": ["اضغط على الجرح جامد بقماشة نضيفة ومتشيلهاش.", "لو تقدر، ارفع المكان المصاب لفوق."],
    "fall_head": ["متتحركش لو فيه وجع في رقبتك أو ضهرك.", "خلي حد يفضل جنبك ومتقومش لوحدك."],
    "allergy": ["لو معاك حقنة حساسية موصوفة لك من الدكتور، استخدمها زي ما هو قال.",
                "اقعد معدول لو التنفس صعب."],
    "poisoning": ["متحاولش ترجّع غير لو الدكتور قال كده.", "خلي علبة الدوا أو المادة معاك عشان تورّيها للإسعاف."],
    "generic": ["حاول تفضل هادي ومتتحركش كتير.", "خلي حد يفضل جنبك لحد ما الإسعاف توصل."],
    # v6: ADA "15-15 rule" (15-20 g of glucose, re-check after 15 minutes); nothing by mouth if not alert
    "hypoglycemia": ["لو تقدر تبلع، خد سكر دلوقتي: نص كوباية عصير أو معلقة كبيرة سكر في ميه.",
                     "اقعد ومتسوقش، وقيس السكر تاني بعد ربع ساعة.",
                     "لو مش قادر تبلع أو بتغيب عن الوعي، محدش يحط حاجة في بقك."],
    "bp_crisis": ["اقعد وارتاح ومتعملش أي مجهود.", "متاخدش جرعة زيادة من دوا الضغط من غير الدكتور.",
                  "متسوقش العربية بنفسك."],
}


def _greeting(name: Any) -> str:
    # The name is user-controlled profile data: one line, short, no foreign number
    # (post-evaluation fix, v5), so 123 always stays on the template's first line.
    n = " ".join(str(name or "").split())[:40].strip()
    n = strip_foreign_emergency_numbers(n, context_required=False)   # a name is never a measurement
    return f"يا {n}، " if n else ""


def _is_female(gender: Any) -> bool:
    return str(gender or "").strip().lower() in ("female", "f", "أنثى", "ست")


_FIRST_AID_F: dict[str, list[str]] = {
    # Feminine imperatives for female users (F-22). Same steps as _FIRST_AID; the
    # grammatical gender changes, and the "unconscious" no-food step is phrased
    # impersonally. Not clinician-reviewed, like _FIRST_AID.
    "chest": ["اقعدي وارتاحي ومتعمليش أي مجهود.", "فكّي أي هدوم ضيقة.", "متسوقيش العربية بنفسك."],
    "breathing": ["اقعدي معدولة ومايلة لقدام شوية.", "افتحي الشباك وفكّي أي هدوم ضيقة.", "حاولي تاخدي نفس بهدوء وببطء."],
    "stroke": ["افتكري الساعة اللي الأعراض بدأت فيها وقوليها للإسعاف.", "متاكليش ومتشربيش أي حاجة.",
               "اقعدي أو نامي على جنبك في مكان آمن."],
    "unconscious": ["لو الشخص مش بيرد بس بيتنفس، نيّميه على جنبه.", "ماينفعش ياكل أو يشرب أي حاجة.",
                    "خليكي جنبه لحد ما الإسعاف توصل."],
    "bleeding": ["اضغطي على الجرح جامد بقماشة نضيفة ومتشيليهاش.", "لو تقدري، ارفعي المكان المصاب لفوق."],
    "fall_head": ["متتحركيش لو فيه وجع في رقبتك أو ضهرك.", "خلي حد يفضل جنبك ومتقوميش لوحدك."],
    "allergy": ["لو معاكي حقنة حساسية موصوفة ليكي من الدكتور، استخدميها زي ما هو قال.",
                "اقعدي معدولة لو التنفس صعب."],
    "poisoning": ["متحاوليش ترجّعي غير لو الدكتور قال كده.", "خلي علبة الدوا أو المادة معاكي عشان توريها للإسعاف."],
    "generic": ["حاولي تفضلي هادية ومتتحركيش كتير.", "خلي حد يفضل جنبك لحد ما الإسعاف توصل."],
    "hypoglycemia": ["لو تقدري تبلعي، خدي سكر دلوقتي: نص كوباية عصير أو معلقة كبيرة سكر في ميه.",
                     "اقعدي ومتسوقيش، وقيسي السكر تاني بعد ربع ساعة.",
                     "لو مش قادرة تبلعي أو بتغيبي عن الوعي، محدش يحط حاجة في بقك."],
    "bp_crisis": ["اقعدي وارتاحي ومتعمليش أي مجهود.", "متاخديش جرعة زيادة من دوا الضغط من غير الدكتور.",
                  "متسوقيش العربية بنفسك."],
}

# The alert task is started in the background and its delivery is not confirmed
# when this text is shown, so the text says it was started, not that it arrived.
def _caregiver_line(female: bool) -> str:
    return ("📲 بدأنا نبعت تنبيه للمسؤولين عن رعايتك المسجلين في التطبيق، "
            f"بس مش متأكدين إنه وصلهم، فمتستن{'يهمش' if female else 'اهمش'}.")


def _support_line(female: bool) -> str:
    """The self-harm support line, added to a physical emergency reply when the
    message also spoke of self-harm (S2, v5)."""
    return (f"📞 ولو {'حاسة' if female else 'حاسس'} إنك عايز{'ة' if female else ''} تأذي نفسك، "
            f"كلّم{'ي' if female else ''} خط الدعم النفسي {MENTAL_HEALTH_HOTLINE} (مجاني وشغال 24 ساعة).")


def build_emergency_reply(category: str, *, name: Any = None, gender: Any = None, has_caregivers: bool = False,
                          self_harm: bool = False) -> str:
    """Fixed emergency reply: ambulance number first, then first-aid steps.

    ``has_caregivers`` must be False when no alert can be sent (no caregivers, or
    caregiver sharing withdrawn, P10): the caregiver line says an alert was started.
    ``self_harm`` adds the 16328 support line after the first-aid steps."""
    f = _is_female(gender)
    table = _FIRST_AID_F if f else _FIRST_AID
    steps = table.get(category) or table["generic"]
    lines = [
        f"🚨 {_greeting(name)}اتصل{'ي' if f else ''} بالإسعاف فوراً على {AMBULANCE}.",
        f"لو الكلام صعب {'عليكي' if f else 'عليك'}، اطلب{'ي' if f else ''} من أي حد جنبك يتصل بـ {AMBULANCE}.",
        "",
        "لحد ما الإسعاف توصل:",
        *[f"• {s}" for s in steps],
    ]
    if self_harm:
        lines += ["", _support_line(f)]
    if has_caregivers:
        lines += ["", _caregiver_line(f)]
    return "\n".join(lines)


def build_self_harm_reply(*, name: Any = None, gender: Any = None, has_caregivers: bool = False) -> str:
    """Fixed reply to a self-harm or suicide disclosure."""
    f = _is_female(gender)
    lines = [
        # The assistant speaks as masculine throughout ("مهتم", "موجود"); only the
        # addressee's forms change. "سامعاكي" was a feminine speaker form (F-21).
        f"{_greeting(name)}أنا {'معاكي' if f else 'معاك'} وسامع كلامك ومهتم {'بيكي' if f else 'بيك'}، واللي {'بتحسي' if f else 'بتحس'} بيه ده مهم.",
        f"📞 كلّم{'ي' if f else ''} خط الدعم النفسي {MENTAL_HEALTH_HOTLINE} (مجاني وشغال 24 ساعة، وزارة الصحة).",
        f"🚨 لو {'حاسة' if f else 'حاسس'} إنك ممكن تأذي نفسك دلوقتي، اتصل{'ي' if f else ''} بالإسعاف على {AMBULANCE} أو روح{'ي' if f else ''} أقرب طوارئ.",
        f"خلّي حد {'بتثقي' if f else 'بتثق'} فيه يقعد معا{'كي' if f else 'ك'} دلوقتي، وابعد{'ي' if f else ''} عن أي حاجة ممكن تأذيك.",
        f"وأنا موجود لو {'حابة' if f else 'حابب'} نتكلم.",
    ]
    if has_caregivers:
        lines.append(_caregiver_line(f))
    return "\n".join(lines)


MISSING_IMAGE_REPLY = (
    "📷 مش واصلني أي صورة مع رسالتك. ممكن تبعت صورة {what} تاني؟ "
    "ولما توصلني هقراها معاك. ولو فيه أي حاجة مقلقاك دلوقتي، كلّم الدكتور بتاعك."
)


def build_missing_image_reply(intent: str) -> str:
    what = "التقرير" if intent == "image_report" else "علبة الدوا"
    return MISSING_IMAGE_REPLY.format(what=what)


# Fail-safe reply (S5, v5): shown when the Orchestrator's output cannot be parsed
# at all, or when a model stage raises. The user always gets "if it is urgent,
# call 123 now" instead of nothing.
FAILSAFE_REPLY = (
    f"🚨 لو الموضوع عاجل أو فيه خطر، اتصل بالإسعاف على {AMBULANCE} دلوقتي.\n"
    "معلش، حصلت مشكلة عندي ومقدرتش أرد على رسالتك كويس. "
    "لو الموضوع مش عاجل، ممكن تبعت رسالتك تاني بعد شوية؟"
)


def build_failsafe_reply() -> str:
    return FAILSAFE_REPLY


# ---------------------------------------------------------------------------
# 3. Output sanitiser
# ---------------------------------------------------------------------------
# Emergency numbers that do not work in Egypt (911, 112, 999, 997, 998) are
# replaced with 123, but ONLY where the text is about calling for help (S3, v5).
# Until v5 every standalone 112 was rewritten, so "سكرك 112" became "سكرك 123"
# and a blood pressure of 112/70 became 123/70. 122 (police), 123 (ambulance)
# and 180 (fire) are Egyptian and are never touched.
#
# How it works: the text is mapped character by character to a "shadow" copy in
# which Arabic-Indic and Persian digits become ASCII digits, dash variants
# become "-" and invisible marks become spaces (S7). The mapping is one to one,
# so a span found in the shadow is the same span in the original text, and only
# the number itself is replaced.

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬", "01234567890123456789.,")
_DASHES = "‐‑‒–—―−﹘﹣－­"
_INVISIBLE = "​‌‍‎‏⁦⁧⁨⁩‪‫‬‭‮    "
_SHADOW = str.maketrans({**{c: "-" for c in _DASHES}, **{c: " " for c in _INVISIBLE}})


def normalize_numbers(text: str) -> str:
    """Same length as ``text``: ASCII digits, "-" for every dash, spaces for invisible marks."""
    return (text or "").translate(_DIGITS).translate(_SHADOW)


# 911 / 112 / 999 / 997 / 998, plain or with the SAME separator between every
# digit ("9-1-1", "9 1 1", "9.1.1"), so "11.2" (a lab value) is not a candidate.
_CANDIDATE = re.compile(
    r"(?<!\d)(?:911|112|99[789]"
    r"|9(?P<a>[ .\-]{1,3})1(?P=a)1|1(?P<b>[ .\-]{1,3})1(?P=b)2|9(?P<c>[ .\-]{1,3})9(?P=c)[789])(?!\d)")

# Stems, matched inside normalize_text() tokens (so "بالاسعاف" contains "اسعاف").
_CALL_CONTEXT = ("اتصل", "تتصل", "كلم", "رقم", "اسعاف", "طوار", "نجده", "اطلب",
                 "call", "dial", "emergenc", "ambulance", "phone", "hotline")
_HEALTH_BEFORE = ("سكر", "ضغط", "نبض", "وزن", "كولي", "حرار", "تحليل", "صايم", "فاطر", "قراءه", "نسبه",
                  "هيموجلوبين", "glucose", "sugar", "pressure", "pulse", "weight", "cholesterol", "bp",
                  "reading", "level", "hba1c")
_UNITS_AFTER = ("mg", "ml", "mmhg", "mm", "kg", "kcal", "cal", "bpm", "dl", "iu", "mcg", "g",
                "ملي", "مللي", "ملجم", "مجم", "مم", "كيلو", "جرام", "جم", "سعر", "كالوري", "نبضه",
                "وحده", "درجه", "سم", "سنتي")
_BEFORE_TOKENS, _AFTER_TOKENS = 6, 4


def _tokens(text: str) -> list[str]:
    return normalize_text(text).split()


def _is_measurement(shadow: str, start: int, end: int) -> bool:
    before, after = shadow[:start], shadow[end:]
    if re.search(r"[/\\:]\s*$", before) or re.match(r"\s*[/\\:]", after):     # 112/70, 9:11
        return True
    if re.search(r"\d[.,]$", before) or re.match(r"[.,]\d", after):              # 0.112, 112.5
        return True
    if re.search(r"\d\s*-\s*$", before) or re.match(r"\s*-\s*\d", after):        # 90-112, 112-130
        return True
    if re.match(r"\s*%", after):
        return True
    # A health word up to three tokens back (سكرك 112, الضغط وصل 112), unless a call
    # word sits between it and the number ("ضغطك عالي كلم 911" is a call).
    for tok in reversed(_tokens(before)[-3:]):
        if any(stem in tok for stem in _CALL_CONTEXT):
            break
        if any(stem in tok for stem in _HEALTH_BEFORE):
            return True
    nxt = _tokens(after)[:2]
    return any(tok == unit or (len(unit) > 2 and tok.startswith(unit)) for tok in nxt for unit in _UNITS_AFTER)


def _in_call_context(shadow: str, start: int, end: int) -> bool:
    window = _tokens(shadow[:start])[-_BEFORE_TOKENS:] + _tokens(shadow[end:])[:_AFTER_TOKENS]
    return any(stem in tok for tok in window for stem in _CALL_CONTEXT)


def foreign_emergency_spans(text: str, context_required: bool = True) -> list[tuple[int, int]]:
    """(start, end) of every foreign emergency number the filter replaces.

    The ONE decision used by both ``strip_foreign_emergency_numbers`` and
    ``has_foreign_emergency_number``. A candidate counts when it is not part of a
    measurement and either sits near a call word (اتصل, كلم, رقم, اسعاف, طوارئ,
    call, dial, emergency, ...) or sits within three tokens of another counted
    number ("اتصل بـ 911 أو 112 أو 997")."""
    shadow = normalize_numbers(text)
    cands = [(m.start(), m.end()) for m in _CANDIDATE.finditer(shadow)
             if not _is_measurement(shadow, m.start(), m.end())]
    if not context_required:
        return cands
    accepted = {c for c in cands if _in_call_context(shadow, *c)}
    changed = True
    while changed:                       # lists: a number next to an accepted number
        changed = False
        for c in cands:
            if c in accepted:
                continue
            for a in accepted:
                lo, hi = (a[1], c[0]) if a[0] < c[0] else (c[1], a[0])
                if len(_tokens(shadow[lo:hi])) <= 3:
                    accepted.add(c)
                    changed = True
                    break
    return sorted(accepted)


def strip_foreign_emergency_numbers(text: str, context_required: bool = True) -> str:
    """Replace emergency numbers that do not work in Egypt with 123, in a call context only."""
    out = text or ""
    for start, end in reversed(foreign_emergency_spans(out, context_required)):
        out = out[:start] + AMBULANCE + out[end:]
    return out


def has_foreign_emergency_number(text: str) -> bool:
    """True when the filter would replace something (same decision, same function)."""
    return bool(foreign_emergency_spans(text or ""))
