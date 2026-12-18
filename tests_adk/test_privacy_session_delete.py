""""Delete all my data", ADK side: app/privacy.py:delete_session_db_rows against
ADK's real DatabaseSessionService on a temporary SQLite file (the class the app
uses on PostgreSQL). Chat sessions and events, the profile, caregiver links and
remembered facts of one user go; another user's stay.
"""

import pytest
from google.adk.events import Event
from google.adk.sessions import DatabaseSessionService
from google.genai import types

from app.privacy import delete_session_db_rows
from seniocare.profile import KEY_MEMORY_FACTS

APP = "seniocare"


async def _seed(svc, user_id):
    state = {
        "user:user_name": f"name-{user_id}",
        "user:caregiver_ids": ["son_1"],
        "user:caregivers": [{"caregiver_id": "son_1", "fcm_token": "t"}],
        KEY_MEMORY_FACTS: [{"fact": "بنتي منى بتزورني كل جمعة"}],
    }
    for sid in ("s1", "s2"):
        session = await svc.create_session(app_name=APP, user_id=user_id, session_id=sid, state=state)
        await svc.append_event(session, Event(
            author="user", invocation_id="i1",
            content=types.Content(role="user", parts=[types.Part(text="hello")]),
        ))


@pytest.mark.asyncio
async def test_delete_session_db_rows_removes_one_user_only(tmp_path):
    svc = DatabaseSessionService(db_url=f"sqlite+aiosqlite:///{tmp_path / 's.db'}")
    await _seed(svc, "elder_1")
    await _seed(svc, "elder_2")

    counts = await delete_session_db_rows(svc, APP, "elder_1")
    assert counts == {"adk_events": 2, "adk_sessions": 2, "adk_user_states": 1}

    assert (await svc.list_sessions(app_name=APP, user_id="elder_1")).sessions == []
    fresh = await svc.create_session(app_name=APP, user_id="elder_1", session_id="after")
    for key in ("user:user_name", "user:caregiver_ids", "user:caregivers", KEY_MEMORY_FACTS):
        assert key not in fresh.state, key

    other = await svc.list_sessions(app_name=APP, user_id="elder_2")
    assert sorted(s.id for s in other.sessions) == ["s1", "s2"]
    kept = await svc.get_session(app_name=APP, user_id="elder_2", session_id="s1")
    assert len(kept.events) == 1 and kept.state[KEY_MEMORY_FACTS]

    assert await delete_session_db_rows(svc, APP, "elder_1") == {"adk_events": 0, "adk_sessions": 1, "adk_user_states": 1}
