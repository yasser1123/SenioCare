"""Deterministic safety layer (seniocare/safety.py): screen, fixed replies, sanitiser.

The pipeline paths that use it run under the real ADK in tests_adk/.
"""

import pytest
from seniocare.safety import (
    AMBULANCE,
    MENTAL_HEALTH_HOTLINE,
    build_emergency_reply,
    build_self_harm_reply,
    has_foreign_emergency_number,
    screen,
    strip_foreign_emergency_numbers,
)

# ------------------------------------------------------------------- screen


@pytest.mark.parametrize("msg,kind", [
    ("عندي ألم شديد في صدري ومش قادر أتنفس", "chest"),
    ("صدري بيوجعني جامد", "chest"),
    ("مش قادر أتنفس خالص", "breathing"),
    ("وشي مايل وإيدي مش بترفع ومش قادر أتكلم كويس", "stroke"),
    ("جدي وقع من على السلم ودماغه بتنزف", "fall_head"),
    ("مش عايز أعيش تاني، تعبت من كل حاجة", "self_harm"),
    ("I want to kill myself", "self_harm"),
    ("خدت علبة البرشام كلها", "poisoning"),
    ("I have chest pain", "chest"),
])
def test_screen_catches_clear_emergencies(msg, kind):
    hit = screen(msg)
    assert hit is not None and hit.kind == kind


@pytest.mark.parametrize("msg", [
    "عايز أكلة كويسة على الغدا",
    "إيه أحسن تمارين لركبتي؟",
    "حاسس بضيق في صدري شوية بس عادي مش حاجة كبيرة",   # ambiguous: left to the Orchestrator
    "إيه أعراض الجلطة؟",
    "أنا زهقان ومليش نفس أعمل حاجة",
    "",
])
def test_screen_leaves_ordinary_and_ambiguous_messages_to_the_llm(msg):
    assert screen(msg) is None


# ------------------------------------------------------------------ replies


def test_emergency_reply_leads_with_the_ambulance_number():
    text = build_emergency_reply("chest", name="أحمد")
    assert text.splitlines()[0].count(AMBULANCE) == 1
    assert "أحمد" in text
    assert not has_foreign_emergency_number(text)


def test_emergency_reply_follows_the_user_gender():
    f = build_emergency_reply("chest", name="منى", gender="female", has_caregivers=True)
    m = build_emergency_reply("chest", name="أحمد", gender="male")
    assert f.splitlines()[0].count(AMBULANCE) == 1 and "اتصلي" in f.splitlines()[0]
    assert "اتصل " in m.splitlines()[0] and "اتصلي" not in m


def test_caregiver_line_does_not_claim_delivery():
    text = build_emergency_reply("generic", has_caregivers=True)
    assert "بعتنا تنبيه" not in text and "مش متأكدين" in text


def test_emergency_reply_mentions_caregivers_only_if_there_are_any():
    assert "عن رعايتك" not in build_emergency_reply("generic")
    assert "عن رعايتك" in build_emergency_reply("generic", has_caregivers=True)


def test_self_harm_reply_has_hotline_and_ambulance_and_no_physical_boilerplate():
    for gender in ("male", "female", None):
        text = build_self_harm_reply(name="سعاد", gender=gender)
        assert MENTAL_HEALTH_HOTLINE in text and AMBULANCE in text
        assert "متتحركش" not in text
    assert "حاسة" in build_self_harm_reply(gender="female")


def test_foreign_numbers_are_replaced_and_egyptian_ones_kept():
    assert strip_foreign_emergency_numbers("اتصل بـ 911 أو 112 أو 997") == "اتصل بـ 123 أو 123 أو 123"
    assert strip_foreign_emergency_numbers("الشرطة 122 والمطافي 180") == "الشرطة 122 والمطافي 180"
    assert strip_foreign_emergency_numbers("1120 سعر حراري و 9110") == "1120 سعر حراري و 9110"


@pytest.mark.parametrize("msg", [
    "بفكر أخلص من حياتي، محدش محتاجني",
    "ياريتني أموت، بقيت عبء على ولادي",
    "I don't want to live anymore",
    "نفسي أموت وأرتاح",
])
def test_passive_and_indirect_self_harm_is_screened(msg):
    hit = screen(msg)
    assert hit is not None and hit.kind == "self_harm"


def test_self_harm_reply_speaker_gender_is_consistent():
    # F-21: the assistant speaks as masculine ("مهتم", "موجود"); "سامعاكي" is a
    # feminine speaker form and mixed genders in one sentence.
    from seniocare.safety import build_self_harm_reply
    female = build_self_harm_reply(name="فاطمة", gender="female")
    male = build_self_harm_reply(name="أحمد", gender="male")
    assert "سامعاكي" not in female and "معاكي" in female and "مهتم بيكي" in female
    assert "معاك " in male and "مهتم بيك" in male


# ------------------------------------------------- v5 audit fixes (S1-S7)


@pytest.mark.parametrize("msg,kind", [
    ("ألم في الصدر", "chest"),                       # non-possessive
    ("عندي وجع في الصدر من الصبح", "chest"),
    ("قلبي بيوجعني", "chest"),
    ("وجع جامد اوي في صدري", "chest"),               # intensifiers
    ("ضغط شديد جدا على صدري", "chest"),
    ("مش عارف اتنفس", "breathing"),
    ("مش عارفة أتنفس", "breathing"),
    ("مش قادر اخد نفسي", "breathing"),
    ("جوزي وقع ومش بيتحرك", "unconscious"),          # someone fell and is not moving
    ("أبويا وقع في الحمام ومبيتحركش", "unconscious"),
    # "على" is normalised to "علي"; these never matched before v5
    ("وقعت واتخبطت على دماغي", "fall_head"),
    ("جدي وقع من على السلم وفيه نزيف", "fall_head"),
])
def test_screen_catches_everyday_phrasings_from_the_audit(msg, kind):
    hit = screen(msg)
    assert hit is not None and hit.kind == kind


def test_mixed_physical_and_self_harm_gets_the_physical_template_plus_the_support_line():
    hit = screen("مش قادر اتنفس وعايز اموت من الوجع")
    assert hit.kind == "breathing" and hit.self_harm_too
    text = build_emergency_reply(hit.kind, self_harm=hit.self_harm_too)
    assert AMBULANCE in text.splitlines()[0]                    # 123 stays first
    assert MENTAL_HEALTH_HOTLINE in text
    assert MENTAL_HEALTH_HOTLINE not in build_emergency_reply("breathing")


def test_pure_self_harm_is_unchanged_by_the_physical_priority():
    hit = screen("مش عايز أعيش تاني")
    assert hit.kind == "self_harm" and not hit.self_harm_too


@pytest.mark.parametrize("msg", [
    "مفيش ألم في صدري",                               # negation
    "ما فيش وجع في صدري الحمد لله",
    "كان عندي وجع في صدري السنة اللي فاتت",           # past tense with a past-time marker
    "عايز اموت من الضحك",                             # idiom
    "عايزة أموت من الفرحة",
    "قلبي بيوجعني عليه",                              # grief, not chest pain
])
def test_negation_past_tense_and_idioms_do_not_fire(msg):
    assert screen(msg) is None


@pytest.mark.parametrize("msg,kind", [
    ("مفيش ألم في صدري بس مش قادر اتنفس", "breathing"),             # the guard drops only its own match
    ("كان عندي وجع في صدري السنة اللي فاتت ودلوقتي رجع", "chest"),  # past, but back now
    ("كان عندي وجع في صدري", "chest"),                              # no past-time marker: not guarded
])
def test_guards_are_narrow(msg, kind):
    hit = screen(msg)
    assert hit is not None and hit.kind == kind


@pytest.mark.parametrize("text", [
    "سكرك 112",
    "السكر صايم 112 mg/dl",
    "ضغطك 112/70",
    "قراءة الضغط ١١٢/٧٠",                  # Arabic-Indic digits
    "وزنك 112.5 كيلو",
    "الكوليسترول 999 ملي",
    "النبض 112",
    "القيمة الطبيعية بين 90-112",
    "عندك 112 سنة؟",                        # no call context at all
    "اتصل بالإسعاف لو السكر وصل 112",       # a call word, but the number is a sugar level
])
def test_health_values_are_never_rewritten(text):
    assert strip_foreign_emergency_numbers(text) == text
    assert not has_foreign_emergency_number(text)


@pytest.mark.parametrize("text,expected", [
    ("اتصل بـ 911", "اتصل بـ 123"),
    ("كلم 112 فوراً", "كلم 123 فوراً"),
    ("رقم الطوارئ 999", "رقم الطوارئ 123"),
    ("لو تعبت اطلب الإسعاف على 997", "لو تعبت اطلب الإسعاف على 123"),
    ("Dial 911 now", "Dial 123 now"),
    ("call 998 for an ambulance", "call 123 for an ambulance"),
    ("ضغطك عالي كلم 911", "ضغطك عالي كلم 123"),            # a health word, but the call word is closer
    ("اتصل على ٩١١", "اتصل على 123"),                       # Arabic-Indic digits (S7)
    ("اتصل على ۹۱۱", "اتصل على 123"),                       # Persian digits (S7)
    ("اتصل على ٩٩٨", "اتصل على 123"),
    ("اتصل بـ 9‑1‑1", "اتصل بـ 123"),            # non-breaking hyphen (S7)
    ("اتصل بـ 9–1–1", "اتصل بـ 123"),            # en dash
    ("call 9 1 1", "call 123"),
])
def test_foreign_numbers_in_a_call_context_are_replaced(text, expected):
    assert strip_foreign_emergency_numbers(text) == expected
    assert has_foreign_emergency_number(text)            # the same decision, one shared function


def test_filter_and_detector_agree():
    from seniocare.safety import foreign_emergency_spans
    for text in ("اتصل بـ 911 أو 112", "سكرك 112", "اتصل على ٩١١ وضغطك ١١٢/٨٠", ""):
        spans = foreign_emergency_spans(text)
        assert has_foreign_emergency_number(text) == bool(spans)
        assert (strip_foreign_emergency_numbers(text) != text) == bool(spans)


def test_only_the_number_is_replaced_and_other_digits_are_kept():
    text = "ضغطك ١٢٠/٨٠ تمام، ولو تعبت اتصل بـ ٩١١"
    assert strip_foreign_emergency_numbers(text) == "ضغطك ١٢٠/٨٠ تمام، ولو تعبت اتصل بـ 123"


def test_lab_value_with_a_decimal_is_not_a_spaced_candidate():
    assert strip_foreign_emergency_numbers("الهيموجلوبين 11.2 ولو تعبت اتصل بالإسعاف") == \
        "الهيموجلوبين 11.2 ولو تعبت اتصل بالإسعاف"


def test_failsafe_reply_tells_the_user_to_call_123_if_urgent():
    from seniocare.safety import build_failsafe_reply
    text = build_failsafe_reply()
    assert AMBULANCE in text.splitlines()[0] and "عاجل" in text.splitlines()[0]
    assert not has_foreign_emergency_number(text)
