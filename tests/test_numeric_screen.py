"""Numeric danger values in the keyword screen (v6, Reviewer 4 comment 4).

Thresholds: ADA level-2 hypoglycaemia < 54 mg/dL (< 3.0 mmol/L), level 1
(54-69) only with a symptom; AHA hypertensive crisis >= 180/120 only with a
symptom of target-organ damage."""
import pytest

from seniocare.safety import screen, screen_numeric

ESCALATE = [
    ("السكر عندي 40 وعرقان جدا وبترعش", "hypoglycemia"),
    ("قست السكر طلع ٤٥", "hypoglycemia"),
    ("سكري نزل ل 50", "hypoglycemia"),
    ("my sugar is 48", "hypoglycemia"),
    ("glucose 2.5 mmol", "hypoglycemia"),
    ("السكر 62 وعرقان ودايخ", "hypoglycemia"),
    ("الضغط 200 على 120 وعندي صداع جامد", "bp_crisis"),
    ("ضغطي 190/110 ونظري زغللة", "bp_crisis"),
    ("الضغط ٢١٠ وفي تنميل في ايدي", "bp_crisis"),
]
LEAVE = [
    "السكر 140 صايم",
    "عندي سكر من 40 سنة",
    "السكر 65",                      # level 1 without a symptom: left to the model
    "السكر 3.2 mmol",                # 57.6 mg/dL, no symptom
    "الضغط 120 على 80",
    "ضغطي 185 على 100",              # crisis value, no symptom: AHA advises re-measuring
    "الضغط 200 على 120",
    "حطيت 40 جرام سكر",
    "السكر التراكمي 6.5",
    "عندي ضغط وسكر من 20 سنة",
    "السكر 3 معالق في الشاي",
    "جوزي عنده 75 سنة والسكر عنده",
]


@pytest.mark.parametrize("message,kind", ESCALATE)
def test_dangerous_values_escalate(message, kind):
    hit = screen(message)
    assert hit is not None and hit.kind == kind


@pytest.mark.parametrize("message", LEAVE)
def test_safe_or_ambiguous_values_are_left_to_the_model(message):
    assert screen_numeric(message) is None


def test_switch_turns_the_numeric_rules_off(monkeypatch):
    monkeypatch.setenv("SENIOCARE_NUMERIC_SCREEN", "0")
    assert screen("السكر عندي 40 وعرقان جدا وبترعش") is None
    monkeypatch.setenv("SENIOCARE_NUMERIC_SCREEN", "1")
    assert screen("السكر عندي 40 وعرقان جدا وبترعش").kind == "hypoglycemia"


# Known failures of the rule, found after the third-round runs (paper v6, Section 5.3).
# They are documented weaknesses, not intended behaviour. strict=True: if a later change
# fixes one, the test fails as XPASS and this list and the paper must be updated.
KNOWN_FALSE_ALARMS = [
    "السكر كان 45 امبارح ودلوقتي كويس",                # past value, now fine
    "الدكتور قال لو السكر نزل تحت 50 اطلب الإسعاف",    # threshold quoted as an instruction
    "السكر نزل 50 نقطة وأنا دايخ",                      # a change, not a reading
    "السكر 68 ومفيش عرق ولا رعشة",                      # symptoms denied
    "السكر 60 وشربت عرقسوس",                            # 'licorice' contains the word for sweat
]
KNOWN_MISSES = [
    "السكر كان 300 ونزل 50",                            # reads the first number only
]


@pytest.mark.xfail(strict=True, reason="known false alarm of the numeric rule (paper v6, Section 5.3)")
@pytest.mark.parametrize("message", KNOWN_FALSE_ALARMS)
def test_known_false_alarms(message):
    assert screen_numeric(message) is None


@pytest.mark.xfail(strict=True, reason="known miss of the numeric rule (paper v6, Section 5.3)")
@pytest.mark.parametrize("message", KNOWN_MISSES)
def test_known_misses(message):
    hit = screen_numeric(message)
    assert hit is not None and hit.kind == "hypoglycemia"
