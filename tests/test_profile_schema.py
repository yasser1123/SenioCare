"""Profile push (app/schemas/profile.py), audit P5: missing caregiver fields keep the stored lists."""

import pytest

pytest.importorskip("pydantic")

from app.schemas.profile import UserProfileRequest, profile_state  # noqa: E402


def test_a_push_without_caregiver_fields_does_not_touch_the_caregiver_lists():
    state = profile_state("elder_1", UserProfileRequest(user_name="Ahmed", age=72))
    assert "user:caregiver_ids" not in state and "user:caregivers" not in state
    assert state["user:user_id"] == "elder_1" and state["user:user_name"] == "Ahmed"


def test_caregiver_fields_are_written_when_sent():
    profile = UserProfileRequest(user_name="Ahmed", caregiver_ids=["son_1"],
                                 caregivers=[{"caregiver_id": "son_1", "name": "Son", "fcm_token": "t"}])
    state = profile_state("elder_1", profile)
    assert state["user:caregiver_ids"] == ["son_1"]
    assert state["user:caregivers"][0]["caregiver_id"] == "son_1"


def test_an_explicit_empty_list_still_clears():
    state = profile_state("elder_1", UserProfileRequest(caregiver_ids=[], caregivers=[]))
    assert state["user:caregiver_ids"] == [] and state["user:caregivers"] == []
