"""
Agent lifecycle callbacks for the SenioCare root agent.

before_agent_callback  → populate_user_data   (profile loader + history builder)
after_agent_callback   → auto_save_to_memory  (memory save + headline generator + emergency report trigger)
"""

import asyncio
import os
import re
import time
import uuid
from datetime import datetime
from typing import Optional

from seniocare import observability as obs
from seniocare.identity import acting_user_id
from seniocare.observability import parse_intent, parse_safety_status
from seniocare.profile import KEY_PROFILE_BLOCK, render_profile_block

# =============================================================================
# TEST USER (used when no backend has pushed a profile)
# =============================================================================
# Injected ONLY when DEV_TEST_USER=1. Previously any request without a profile
# silently received this fabricated 72-year-old diabetic (AUDIT C-11), so an
# unregistered user could be served meal and drug advice for someone else's
# conditions. Without the flag a missing profile is passed through as such.

DEV_TEST_USER = os.environ.get("DEV_TEST_USER", "").strip().lower() in ("1", "true", "yes")

# Background emergency tasks are kept here until they finish. asyncio only
# holds a weak reference to tasks created with create_task(), so a
# fire-and-forget task can be garbage-collected mid-flight (AUDIT C-09).
_BACKGROUND_TASKS: set = set()

# At most one emergency alert + report per user in this window (S10, v5).
EMERGENCY_DEDUP_S = 300.0
_LAST_EMERGENCY: dict[str, float] = {}
NOTIFY_RETRY_DELAY_S = 1.0

TEST_USER_PROFILE = {
    "user:user_id":         "test_user_001",
    "user:user_name":       "Ahmed",
    "user:age":             72,
    "user:weight":          78.0,
    "user:height":          170.0,
    "user:gender":          "male",
    "user:chronicDiseases": ["diabetes", "hypertension"],
    "user:allergies":       ["shellfish"],
    "user:medications": [
        {"name": "Metformin",  "dose": "500mg"},
        {"name": "Lisinopril", "dose": "10mg"},
    ],
    "user:mobilityStatus": "limited",
    "user:bloodType":      "A+",
    "user:caregiver_ids":  [],
    "user:caregivers": [
        {
            "caregiver_id": "cg_test_001",
            "name": "محمد (ابن)",
            "relationship": "son",
            "fcm_token": "test_fcm_token_placeholder",
        }
    ],
    "user:preferences": {
        "food_likes":       [],
        "food_dislikes":    [],
        "exercise_likes":   [],
        "exercise_dislikes":[],
        "general_likes":    [],
        "general_dislikes": [],
    },
}

# =============================================================================
# HEADLINE MAPPING
# =============================================================================

INTENT_HEADLINES = {
    "meal":               "🍽️ توصية وجبة",
    "exercise":           "🏃 تمارين رياضية",
    "symptom_assessment": "🩺 تقييم أعراض",
    "medical_qa":         "❓ سؤال طبي",
    "emotional":          "💚 دعم نفسي",
    "routine":            "📋 روتين يومي",
    "preference":         "⚙️ تفضيلات المستخدم",
    "image_medication":   "📸 تحليل صورة دواء",
    "image_report":       "📋 تحليل تقرير طبي",
    "emergency":          "🚨 حالة طوارئ",
    "blocked":            "⛔ طلب محظور",
}

# =============================================================================
# BEFORE-AGENT CALLBACK
# =============================================================================


async def populate_user_data(callback_context):
    """
    Ensure user profile data is available in session state before the pipeline runs.

    Modes:
      - Production: user data is already persisted via /set-user-profile and ADK
        loads it automatically; no action needed.
      - Development (adk web): populates a test user if no profile exists.

    Also builds a compact conversation history from previous turns and injects
    it into state so the Orchestrator has context for follow-up questions.
    """
    state = callback_context.state
    obs.turn_started(callback_context)

    # Load the test profile only when explicitly enabled (AUDIT C-11)
    if not state.get("user:user_id"):
        if DEV_TEST_USER:
            for key, value in TEST_USER_PROFILE.items():
                state[key] = value
            print(
                f"[SenioCare] DEV_TEST_USER=1: test user loaded: {TEST_USER_PROFILE['user:user_name']} "
                f"(diseases: {TEST_USER_PROFILE['user:chronicDiseases']}, "
                f"meds: {[m['name'] for m in TEST_USER_PROFILE['user:medications']]})"
            )
        else:
            state["profile_missing"] = True
            obs.emit("profile_missing", session_id=getattr(getattr(callback_context, "session", None), "id", None))

    # Ensure preferences dict exists
    if not state.get("user:preferences"):
        state["user:preferences"] = {
            "food_likes":       [], "food_dislikes":    [],
            "exercise_likes":   [], "exercise_dislikes":[],
            "general_likes":    [], "general_dislikes": [],
        }

    # Ensure caregivers list exists
    if not state.get("user:caregivers"):
        state["user:caregivers"] = []

    # The profile the prompts see, rendered in code from user:* state
    state[KEY_PROFILE_BLOCK] = render_profile_block(state)

    # Track conversation turns (session-scoped)
    turn_count = state.get("conversation_turn_count", 0)
    state["conversation_turn_count"] = turn_count + 1

    # Build compact conversation history for Orchestrator context
    try:
        session = callback_context._invocation_context.session
        history_lines = []
        for event in session.events[-12:]:  # last ~3-4 turns
            if not hasattr(event, "content") or not event.content:
                continue
            if not event.content.parts:
                continue
            text = event.content.parts[0].text or ""
            if not text.strip():
                continue

            if event.author == "user":
                history_lines.append(f"User: {text[:200]}")
            elif event.author == "formatter_agent":
                history_lines.append(f"Assistant: {text[:200]}")

        state["conversation_history"] = (
            "\n".join(history_lines[-6:]) if history_lines else "No previous conversation."
        )
    except Exception as e:
        state["conversation_history"] = "No previous conversation."
        print(f"[SenioCare] History building notice: {e}")


# =============================================================================
# AFTER-AGENT CALLBACK
# =============================================================================


async def auto_save_to_memory(callback_context):
    """
    After each complete pipeline execution:
      1. Generate a conversation headline (first turn only) from the orchestrator's intent.
      2. Auto-trigger emergency report if EMERGENCY was detected.
      3. Save the session to long-term memory for cross-session recall.
    """
    state = callback_context.state

    # --- Routing decision (written by seniocare/pipeline.py; parsed here as a fallback) ---
    orchestrator_output = state.get("orchestrator_result", "")
    intent = state.get("intent") or _extract_intent(orchestrator_output)
    safety_status = state.get("safety_status") or (parse_safety_status(orchestrator_output) or "unknown")

    if state.get("conversation_turn_count") == 1 and not state.get("session_headline"):
        try:
            headline = INTENT_HEADLINES.get(intent, "💬 محادثة جديدة")

            session = callback_context._invocation_context.session
            first_user_msg = ""
            for event in session.events:
                if hasattr(event, "content") and event.content and event.content.parts:
                    if event.author == "user":
                        first_user_msg = event.content.parts[0].text or ""
                        break

            if first_user_msg:
                snippet = first_user_msg[:40].strip()
                if len(first_user_msg) > 40:
                    snippet += "..."
                headline = f"{headline} — {snippet}"

            state["session_headline"] = headline
            state["session_preview"] = first_user_msg[:100] if first_user_msg else ""
            # the headline carries a snippet of the user's message: not logged (P11)
            print(f"[SenioCare] Headline generated for intent {intent}")

        except Exception as e:
            state["session_headline"] = "💬 محادثة جديدة"
            print(f"[SenioCare] Headline generation notice: {type(e).__name__}")

    # --- Emergency report auto-trigger (either signal is enough, AUDIT C-03) ---
    if intent == "emergency" or safety_status == "EMERGENCY":
        await _trigger_emergency_report(state, orchestrator_output, acting_user_id(callback_context))

    # --- Memory auto-save ---
    try:
        invocation_ctx = callback_context._invocation_context
        memory_service = invocation_ctx.memory_service
        if memory_service:
            session = invocation_ctx.session
            await memory_service.add_session_to_memory(session)
    except Exception as e:
        print(f"[SenioCare] Memory save warning: {e}")

    # --- Turn record (latency, tokens, cost, routing) ---
    try:
        obs.turn_finished(callback_context, emergency_triggered=(intent == "emergency" or safety_status == "EMERGENCY"),
                          route=state.get("route"))
    except Exception as e:
        print(f"[SenioCare] Turn record warning: {e}")


# =============================================================================
# HELPERS
# =============================================================================


def _extract_intent(orchestrator_output: str) -> str:
    """Extract the INTENT value from the orchestrator's structured text output.

    Tolerant of markdown bold, extra spaces and a full-width colon (the strict
    strict ``INTENT`` regex silently returned "unknown" on any of those,
    AUDIT C-03). Same parser as seniocare/observability.py.
    """
    return parse_intent(orchestrator_output) or "unknown"


def _emergency_is_duplicate(user_id: str, now: Optional[float] = None) -> bool:
    """True if this user already had an emergency alert in the last EMERGENCY_DEDUP_S
    seconds (S10, v5). In memory and per process: a restart or a second worker
    can send one more alert, which errs on the side of alerting."""
    now = time.monotonic() if now is None else now
    last = _LAST_EMERGENCY.get(user_id)
    if last is not None and now - last < EMERGENCY_DEDUP_S:
        return True
    _LAST_EMERGENCY[user_id] = now
    if len(_LAST_EMERGENCY) > 10_000:   # bound the map; drop entries past the window
        for uid, ts in list(_LAST_EMERGENCY.items()):
            if now - ts >= EMERGENCY_DEDUP_S:
                _LAST_EMERGENCY.pop(uid, None)
    return False


async def _trigger_emergency_report(state: dict, orchestrator_output: str, user_id: Optional[str] = None) -> None:
    """Auto-trigger the caregiver alert and the emergency report.

    Runs in the background so it doesn't block the user's chat response.
    ``user_id`` is the session's authenticated user (P2), never ``user:user_id``
    from state, which a client can write.
    """
    try:
        user_id = user_id or "unknown"
        if _emergency_is_duplicate(user_id):
            obs.emit("emergency_deduplicated", user_hash=obs.hash_user_id(user_id), window_s=EMERGENCY_DEDUP_S)
            state["emergency_task_started"] = False
            return
        user_name = state.get("user:user_name", "المستخدم")
        caregivers = state.get("user:caregivers", []) or []

        # Extract the user's message that triggered the emergency
        emergency_message = orchestrator_output[:500]

        emergency_context = {
            "emergency_events": [{
                "trigger": "chat_emergency_detected",
                "message": emergency_message,
                "timestamp": datetime.now().isoformat(),
            }],
            "conversation_topics": state.get("conversation_history", "").split("\n"),
        }

        # Background task, kept referenced until done (AUDIT C-09)
        task = asyncio.create_task(
            _generate_and_notify_emergency(
                user_id=user_id,
                user_name=user_name,
                emergency_context=emergency_context,
                caregivers=caregivers,
            )
        )
        _BACKGROUND_TASKS.add(task)
        task.add_done_callback(_on_emergency_task_done)
        state["emergency_task_started"] = True
        print(f"[SenioCare] Emergency notification + report auto-triggered for user {obs.hash_user_id(user_id)}")

    except Exception as e:
        print(f"[SenioCare] Emergency report trigger failed: {type(e).__name__}")


def _on_emergency_task_done(task: "asyncio.Task") -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        obs.emit("emergency_task", ok=False, error="cancelled")
        return
    exc = task.exception()
    if exc is not None:
        obs.emit("emergency_task", ok=False, error=f"{type(exc).__name__}: {exc}"[:200])
        print(f"[SenioCare] Emergency background task failed: {exc}")
    else:
        obs.emit("emergency_task", ok=True)


async def wait_for_background_tasks(timeout: float = 30.0) -> None:
    """Await outstanding emergency tasks (app shutdown, tests)."""
    if _BACKGROUND_TASKS:
        await asyncio.wait(list(_BACKGROUND_TASKS), timeout=timeout)


async def _notify_with_retry(**kwargs) -> dict:
    """notify_caregivers(), retried once if it raised or no push went out because
    every send failed. Not retried when nothing was attempted (consent withdrawn,
    Firebase not configured) or when some pushes succeeded (no double alerts)."""
    from app.notifications import notify_caregivers

    for attempt in (1, 2):
        try:
            result = await notify_caregivers(**kwargs)
        except Exception as e:  # noqa: BLE001
            result = {"sent": 0, "failed": 1, "details": [f"{type(e).__name__}"], "raised": True}
        result["attempts"] = attempt
        if result.get("sent", 0) > 0 or result.get("failed", 0) == 0 or attempt == 2:
            return result
        await asyncio.sleep(NOTIFY_RETRY_DELAY_S)
    return result  # pragma: no cover - the loop always returns


async def _generate_and_notify_emergency(
    user_id: str,
    user_name: str,
    emergency_context: dict,
    caregivers: list[dict],
) -> None:
    """Alert the caregivers, then generate the emergency report (S4, v5).

    The push goes first and does not wait for the model: until v5 it was sent
    only after the model-written report, so a slow or failed model delayed or
    dropped the alert. The report id is chosen up front so the push can deep-link
    to it; the report row appears once the model has written it (or the fallback
    report if the model fails). Runs as a background task via asyncio.create_task().
    """
    report_id = f"HR_{uuid.uuid4().hex[:12]}"
    user_hash = obs.hash_user_id(user_id)

    # Step 1: notify caregivers via FCM, retried once
    if caregivers:
        try:
            notif_result = await _notify_with_retry(
                caregivers=caregivers,
                elder_name=user_name,
                report_type="emergency",
                report_id=report_id,
                report_summary="تم رصد حالة طوارئ أثناء المحادثة. اطلع على التقرير فوراً.",
                elder_user_id=user_id,
            )
            print(f"[SenioCare] Emergency notifications: {notif_result.get('sent', 0)} sent, "
                  f"{notif_result.get('failed', 0)} failed, {notif_result.get('attempts')} attempt(s)")
            obs.emit("emergency_notify", user_hash=user_hash, report_id=report_id,
                     sent=notif_result.get("sent", 0), failed=notif_result.get("failed", 0),
                     attempts=notif_result.get("attempts"), caregivers=len(caregivers),
                     ok=notif_result.get("sent", 0) > 0)
        except Exception as e:  # noqa: BLE001 - the report below must still run
            print(f"[SenioCare] Emergency notification failed: {type(e).__name__}")
            obs.emit("emergency_notify", user_hash=user_hash, ok=False, error=f"{type(e).__name__}: {e}"[:200])
    else:
        print("[SenioCare] No caregivers registered for this user; skipping notification")
        obs.emit("emergency_notify", user_hash=user_hash, report_id=report_id,
                 sent=0, failed=0, caregivers=0, ok=False, reason="no_caregivers")

    # Step 2: the model-written report; its failure never affects the push above
    try:
        from seniocare.tools.reports import generate_report

        result = await generate_report(
            user_id=user_id,
            report_type="emergency",
            emergency_context=emergency_context,
            report_id=report_id,
        )
        print(f"[SenioCare] Emergency report generated: {result.get('report_id', report_id)}")
        obs.emit("emergency_report", user_hash=user_hash, report_id=report_id,
                 ok=result.get("status") != "error")
    except Exception as e:  # noqa: BLE001
        print(f"[SenioCare] Emergency report failed: {type(e).__name__}")
        obs.emit("emergency_report", user_hash=user_hash, report_id=report_id, ok=False,
                 error=f"{type(e).__name__}: {e}"[:200])
