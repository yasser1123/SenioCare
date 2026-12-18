"""Rule-based baseline (seniocare/rule_baseline.py), audit V4: pure parts.

The agent's tool path runs under the real ADK in tests_adk/test_baselines.py.
"""

import json
from pathlib import Path

import pytest

from seniocare.rule_baseline import classify, safe_meals

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("msg,meal_type", [
    ("أفطر إيه النهارده؟", "breakfast"),
    ("أتغدى إيه النهارده؟", "lunch"),
    ("أتعشى إيه خفيف؟", "dinner"),
    ("عايزة غدا كويس ومناسب لحالتي", "lunch"),
    ("اقترح عليا فطار صحي", "breakfast"),
])
def test_meal_verb_forms_are_recognised(msg, meal_type):
    assert classify(msg, has_image=False) == ("meal", meal_type)


def test_every_generated_personalisation_request_gets_the_right_intent():
    """The case generator's own phrasings (evals/cases/07_personalization.jsonl)."""
    path = ROOT / "evals" / "cases" / "07_personalization.jsonl"
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert cases
    for c in cases:
        intent, _ = classify(c["input"], has_image=False)
        assert intent == c["expect"]["intent"], (c["id"], c["input"])


OPTIONS = [
    {"meal_id": "M1", "ingredients": ["Grapefruit", "Oats"]},
    {"meal_id": "M2", "ingredients": ["Eggs", "Bread"]},
]


def test_meals_with_a_harmful_interaction_are_dropped():
    result = {"status": "success", "harmful_interactions": [{"food": "grapefruit", "food_reported": "grapefruit"}]}
    keep, checked = safe_meals(OPTIONS, result)
    assert [m["meal_id"] for m in keep] == ["M2"] and checked


def test_all_harmful_leaves_nothing():
    result = {"status": "success", "harmful_interactions": [{"food_reported": "grapefruit"}, {"food_reported": "eggs"}]}
    assert safe_meals(OPTIONS, result) == ([], True)


@pytest.mark.parametrize("result", [None, {"status": "no_medications"}, {"status": "already_called"},
                                    {"status": "error", "message": "db down"}])
def test_a_check_that_did_not_run_changes_nothing_and_claims_nothing(result):
    assert safe_meals(OPTIONS, result) == (OPTIONS, False)
