"""Consent log and app-database deletion against a real PostgreSQL database.

Writes and deletes rows, so it runs ONLY with TEST_DATABASE_URL (a disposable
database), never against APP_DATABASE_URL from .env.
"""

import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="Writes to the database - set TEST_DATABASE_URL to a disposable PostgreSQL database",
)


@pytest.fixture
def users():
    return f"t_{uuid.uuid4().hex[:8]}", f"t_{uuid.uuid4().hex[:8]}"


def _insert_rows(user_id):
    from seniocare.data.database import get_connection
    from seniocare.observability import TRACES_DDL, hash_user_id
    from seniocare.tools.reports import ensure_health_reports_table

    ensure_health_reports_table()
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(TRACES_DDL)
        cur.execute(
            "INSERT INTO health_reports (report_id, user_id, report_type, title, content, generated_at) "
            "VALUES (%s, %s, 'daily', 't', 'c', '2026-12-11')", (f"HR_{uuid.uuid4().hex}", user_id))
        cur.execute(
            "INSERT INTO medical_reports (report_id, user_id, report_type, key_findings, lab_values, "
            "recommendations, scanned_at) VALUES (%s, %s, 'lab', '[]', '{}', '[]', '2026-12-11')",
            (f"MR_{uuid.uuid4().hex}", user_id))
        cur.execute("INSERT INTO llm_traces (ts, kind, user_hash) VALUES (now(), 'test', %s)", (hash_user_id(user_id),))
        conn.commit()
    finally:
        cur.close()
        conn.close()


def test_consent_log_is_append_only_and_latest_wins(users):
    from app import privacy

    me, other = users
    assert privacy.caregiver_sharing_allowed(me) is True  # no record -> default
    privacy.record_consent(me, "caregiver_sharing", True)
    privacy.record_consent(me, "caregiver_sharing", False)
    privacy.record_consent(other, "caregiver_sharing", True)
    data = privacy.get_consent(me)
    assert [h["granted"] for h in data["history"]] == [True, False]
    assert data["current"]["caregiver_sharing"]["granted"] is False
    assert privacy.caregiver_sharing_allowed(me) is False
    assert privacy.caregiver_sharing_allowed(other) is True


def test_delete_app_db_rows_removes_only_that_user(users):
    from app import privacy

    me, other = users
    for uid in users:
        _insert_rows(uid)
        privacy.record_consent(uid, "data_processing", True)

    assert privacy.delete_app_db_rows(me) == {
        "health_reports": 1, "medical_reports": 1, "user_consent": 1, "llm_traces": 1,
    }
    assert privacy.delete_app_db_rows(me) == {
        "health_reports": 0, "medical_reports": 0, "user_consent": 0, "llm_traces": 0,
    }
    assert privacy.delete_app_db_rows(other) == {
        "health_reports": 1, "medical_reports": 1, "user_consent": 1, "llm_traces": 1,
    }
