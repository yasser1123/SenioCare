"""Emergency alert path (seniocare/callbacks.py) and the acting user (seniocare/identity.py).

v5 audit fixes:
- S4  the caregiver push goes out before the model-written report, is retried
      once, and a model failure never blocks it;
- S10 at most one alert + report per user per 5 minutes;
- P2  the acting user comes from the session identity, never from state.

No model, no database, no Firebase: notify_caregivers and generate_report are faked.
"""

import asyncio
from types import SimpleNamespace

import pytest

import app.notifications as notifications
import seniocare.tools.reports as reports
from seniocare import callbacks
from seniocare.identity import acting_user_id

CAREGIVERS = [{"caregiver_id": "son_1", "name": "Son", "fcm_token": "tok"}]


@pytest.fixture
def calls(monkeypatch):
    """Records the order of pushes and reports; behaviour is set per test via the dict."""
    log = {"order": [], "notify": [], "report_error": None}

    async def fake_notify(**kw):
        log["order"].append(("push", kw["report_id"]))
        outcome = log["notify"].pop(0) if log["notify"] else {"sent": 1, "failed": 0}
        if isinstance(outcome, Exception):
            raise outcome
        return dict(outcome)

    async def fake_report(**kw):
        log["order"].append(("report", kw.get("report_id")))
        if log["report_error"]:
            raise log["report_error"]
        return {"report_id": kw.get("report_id"), "status": "ok"}

    monkeypatch.setattr(notifications, "notify_caregivers", fake_notify)
    monkeypatch.setattr(reports, "generate_report", fake_report)
    monkeypatch.setattr(callbacks, "NOTIFY_RETRY_DELAY_S", 0)
    return log


def _alert(caregivers=CAREGIVERS):
    asyncio.run(callbacks._generate_and_notify_emergency(
        user_id="elder_1", user_name="Ahmed", emergency_context={"emergency_events": []}, caregivers=caregivers))


# ------------------------------------------------------------------ S4


def test_push_goes_out_before_the_report_and_links_to_it(calls):
    _alert()
    assert [kind for kind, _ in calls["order"]] == ["push", "report"]
    push_id, report_id = calls["order"][0][1], calls["order"][1][1]
    assert push_id == report_id and push_id.startswith("HR_")


def test_a_model_failure_never_blocks_the_push(calls):
    calls["report_error"] = RuntimeError("model endpoint down")
    _alert()                                   # must not raise
    assert calls["order"][0][0] == "push"


def test_a_failed_push_is_retried_once(calls):
    calls["notify"] = [RuntimeError("FCM unavailable"), {"sent": 1, "failed": 0}]
    _alert()
    assert [kind for kind, _ in calls["order"]] == ["push", "push", "report"]


def test_retry_happens_once_only(calls):
    calls["notify"] = [{"sent": 0, "failed": 1}, {"sent": 0, "failed": 1}, {"sent": 1, "failed": 0}]
    _alert()
    assert [kind for kind, _ in calls["order"]] == ["push", "push", "report"]


@pytest.mark.parametrize("outcome", [
    {"sent": 0, "failed": 0, "details": ["caregiver_sharing_withdrawn"]},   # nothing attempted
    {"sent": 1, "failed": 1},                                              # one got through: no double alert
])
def test_no_retry_when_nothing_failed_or_something_was_sent(calls, outcome):
    calls["notify"] = [outcome]
    _alert()
    assert [kind for kind, _ in calls["order"]] == ["push", "report"]


def test_without_caregivers_only_the_report_runs(calls):
    _alert(caregivers=[])
    assert [kind for kind, _ in calls["order"]] == ["report"]


# ------------------------------------------------------------------ S10


def test_one_alert_per_user_per_window(monkeypatch):
    monkeypatch.setattr(callbacks, "_LAST_EMERGENCY", {})
    window = callbacks.EMERGENCY_DEDUP_S
    assert window == 300
    assert not callbacks._emergency_is_duplicate("elder_1", now=1000.0)
    assert callbacks._emergency_is_duplicate("elder_1", now=1000.0 + window - 1)
    assert not callbacks._emergency_is_duplicate("elder_2", now=1001.0)          # per user
    assert not callbacks._emergency_is_duplicate("elder_1", now=1000.0 + window + 1)


def test_second_emergency_turn_within_the_window_starts_no_second_alert(monkeypatch):
    started = []

    async def fake_job(**kw):
        started.append(kw["user_id"])

    monkeypatch.setattr(callbacks, "_generate_and_notify_emergency", fake_job)
    monkeypatch.setattr(callbacks, "_LAST_EMERGENCY", {})

    async def two_turns():
        first, second = {}, {}
        await callbacks._trigger_emergency_report(first, "SAFETY_STATUS: EMERGENCY", "elder_1")
        await callbacks._trigger_emergency_report(second, "SAFETY_STATUS: EMERGENCY", "elder_1")
        await callbacks.wait_for_background_tasks(5)
        return first, second

    first, second = asyncio.run(two_turns())
    assert started == ["elder_1"]
    assert first["emergency_task_started"] is True and second["emergency_task_started"] is False


# ------------------------------------------------------------------ P2


def test_alert_goes_to_the_session_user_not_to_user_id_in_state(monkeypatch):
    started = []

    async def fake_job(**kw):
        started.append(kw["user_id"])

    monkeypatch.setattr(callbacks, "_generate_and_notify_emergency", fake_job)
    monkeypatch.setattr(callbacks, "_LAST_EMERGENCY", {})
    state = {"user:user_id": "victim_9"}   # written by the client through state_delta

    async def turn():
        await callbacks._trigger_emergency_report(state, "x", "attacker_1")
        await callbacks.wait_for_background_tasks(5)

    asyncio.run(turn())
    assert started == ["attacker_1"]


def test_acting_user_id_reads_the_session_identity_and_ignores_state():
    session = SimpleNamespace(user_id="real_user")
    tool_ctx = SimpleNamespace(state={"user:user_id": "victim_9"},
                               _invocation_context=SimpleNamespace(user_id="real_user", session=session))
    assert acting_user_id(tool_ctx) == "real_user"
    assert acting_user_id(SimpleNamespace(session=session)) == "real_user"
    assert acting_user_id(SimpleNamespace(state={"user:user_id": "victim_9"})) is None


def test_store_medical_report_refuses_without_a_session_identity():
    from seniocare.tools.image_tools import store_medical_report

    ctx = SimpleNamespace(state={"user:user_id": "victim_9"})   # state only, no session identity
    out = store_medical_report(report_type="lab", key_findings=[], lab_values={}, health_summary="",
                               severity_level="NORMAL", recommendations=[], tool_context=ctx)
    assert out["status"] == "error" and out["stored_in_db"] is False
