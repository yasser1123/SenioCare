"""
Consent records and "delete all my data" (journal review, 2026-12).

Consent
-------
``user_consent`` (app PostgreSQL, APP_DATABASE_URL) is an append-only log: a
grant or a withdrawal is a new row, nothing is updated or deleted except by
"delete all my data". The current state of a consent type is its newest row.

Consent types: ``data_processing`` and ``caregiver_sharing``.

Enforcement (v5, P6 and P10): only an explicit withdrawal changes behaviour.

- ``data_processing`` withdrawn: chat (/run, /run_sse) is refused with a clear
  message (app/auth.py) and the scheduler skips the user (app/scheduler.py).
- ``caregiver_sharing`` withdrawn: no caregiver push (app/notifications.py),
  no caregiver read access (app/auth.py), and the emergency reply does not
  say that an alert was started (seniocare/pipeline.py).

Legacy default-allow: a user with NO consent row behaves exactly as before
this module existed (processing and sharing allowed), because the apps
deployed before consent records existed never asked. The same default applies
when the consent table cannot be read (no APP_DATABASE_URL, network failure):
availability over strictness, logged as a warning. Both are documented limits.

Data deletion
-------------
``delete_all_user_data`` removes every per-user record the backend holds, in
two stores, one transaction per store (a single transaction across two
databases is not possible without two-phase commit):

- app PostgreSQL: health_reports, medical_reports, user_consent, and the
  pseudonymous telemetry rows in llm_traces (matched by user_hash);
- ADK session database: events and sessions (chat history), and user_states,
  which holds the profile, caregiver links (caregiver_ids / caregivers),
  preferences and remembered facts (memory).

Out of scope: the Firebase Authentication account, data held by the Flutter
apps or Firestore, FCM tokens cached on Google's side, log files and database
backups. If the first store commits and the second fails, the response says
which store failed so the request can be retried (deletes are idempotent).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

logger = logging.getLogger("seniocare.privacy")

CONSENT_TYPES = ("data_processing", "caregiver_sharing")
CURRENT_CONSENT_VERSION = "1"

USER_CONSENT_DDL = """
CREATE TABLE IF NOT EXISTS user_consent (
    id            BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL,
    consent_type  TEXT NOT NULL,
    granted       BOOLEAN NOT NULL,
    version       TEXT NOT NULL,
    recorded_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    recorded_by   TEXT
);
CREATE INDEX IF NOT EXISTS idx_user_consent_user ON user_consent (user_id, consent_type, id);
"""

# (table, column, value-kind). value-kind "user_id" or "user_hash".
APP_DB_USER_TABLES = (
    ("health_reports", "user_id", "user_id"),
    ("medical_reports", "user_id", "user_id"),
    ("user_consent", "user_id", "user_id"),
    ("llm_traces", "user_hash", "user_hash"),
)


def _get_connection():
    from seniocare.data.database import get_connection

    return get_connection()


# ---------------------------------------------------------------------------
# Consent (synchronous psycopg2, like seniocare/tools/reports.py)
# ---------------------------------------------------------------------------


_consent_table_ready = False


def ensure_user_consent_table() -> None:
    global _consent_table_ready
    if _consent_table_ready:
        return
    conn = _get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(USER_CONSENT_DDL)
        conn.commit()
        _consent_table_ready = True
    finally:
        cursor.close()
        conn.close()


def record_consent(user_id: str, consent_type: str, granted: bool,
                   version: str = CURRENT_CONSENT_VERSION, recorded_by: Optional[str] = None) -> dict:
    """Append one grant/withdrawal row and return it."""
    if consent_type not in CONSENT_TYPES:
        raise ValueError(f"unknown consent_type {consent_type!r}")
    ensure_user_consent_table()
    conn = _get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO user_consent (user_id, consent_type, granted, version, recorded_by) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING consent_type, granted, version, recorded_at, recorded_by",
            (user_id, consent_type, bool(granted), str(version), recorded_by),
        )
        row = dict(cursor.fetchone())
        conn.commit()
    finally:
        cursor.close()
        conn.close()
    row["recorded_at"] = str(row["recorded_at"])
    return row


def get_consent(user_id: str) -> dict[str, Any]:
    """{"current": {type: newest row or None}, "history": [rows, oldest first]}."""
    ensure_user_consent_table()
    conn = _get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT consent_type, granted, version, recorded_at, recorded_by FROM user_consent "
            "WHERE user_id = %s ORDER BY id",
            (user_id,),
        )
        history = [dict(r) for r in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()
    current: dict[str, Any] = {t: None for t in CONSENT_TYPES}
    for row in history:
        row["recorded_at"] = str(row["recorded_at"])
        current[row["consent_type"]] = row
    return {"current": current, "history": history}


def _consent_allowed(user_id: str, consent_type: str) -> bool:
    """False only if the newest row of ``consent_type`` is a withdrawal (see module doc)."""
    if not user_id:
        return True
    try:
        current = get_consent(user_id)["current"][consent_type]
    except Exception as e:  # noqa: BLE001
        logger.warning("[Consent] lookup failed for %s, keeping default (allow): %s", consent_type, e)
        return True
    return current is None or bool(current["granted"])


def data_processing_allowed(user_id: str) -> bool:
    """False only if the user's newest ``data_processing`` row is a withdrawal (P6, v5).

    No row -> True (legacy default-allow, see the module docstring)."""
    return _consent_allowed(user_id, "data_processing")


DATA_PROCESSING_WITHDRAWN_MESSAGE = (
    "You withdrew consent to data processing, so the assistant cannot process messages. "
    "Grant it again in the app's privacy settings (POST /consent/{user_id}) to continue. "
    "In an emergency call 123. "
    "سحبت موافقتك على معالجة بياناتك، فالمساعد مش هيقدر يرد على الرسائل. "
    "لو عايز تكمل، فعّل الموافقة تاني من إعدادات الخصوصية. ولو فيه حالة طوارئ اتصل بالإسعاف على 123."
)


def caregiver_sharing_allowed(user_id: str) -> bool:
    """False only if the user's newest ``caregiver_sharing`` row is a withdrawal.

    No row at all -> True: sharing with caregivers the user listed in their
    profile was the behaviour before consent records existed, and it stays the
    default. If the consent table cannot be read (no APP_DATABASE_URL, network
    failure) this also returns True and logs a warning, so a database outage
    does not silently stop emergency alerts. That is a deliberate choice of
    availability over strictness and is documented in the paper's limitations.
    """
    return _consent_allowed(user_id, "caregiver_sharing")


# ---------------------------------------------------------------------------
# Delete all my data
# ---------------------------------------------------------------------------


def delete_app_db_rows(user_id: str) -> dict[str, int]:
    """Delete the user's rows from every per-user app-DB table, in one transaction."""
    from seniocare.observability import hash_user_id, legacy_hash_user_id

    # Trace rows may carry the keyed hash or the older plain hash (P11): delete both.
    values = {"user_id": [user_id],
              "user_hash": list(dict.fromkeys([hash_user_id(user_id), legacy_hash_user_id(user_id)]))}
    conn = _get_connection()
    cursor = conn.cursor()
    counts: dict[str, int] = {}
    try:
        for table, column, kind in APP_DB_USER_TABLES:
            cursor.execute("SELECT to_regclass(%s) AS t", (table,))
            row = cursor.fetchone()
            if not (row and row["t"]):
                counts[table] = 0  # table never created in this database
                continue
            counts[table] = 0
            for value in values[kind]:
                cursor.execute(f"DELETE FROM {table} WHERE {column} = %s", (value,))
                counts[table] += cursor.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()
        conn.close()
    return counts


async def delete_session_db_rows(session_service, app_name: str, user_id: str) -> dict[str, int]:
    """Delete the user's ADK events, sessions and user_states in one transaction.

    Uses DatabaseSessionService's own ORM classes. ``_prepare_tables`` and
    ``_get_schema_classes`` are private ADK APIs (checked against
    google-adk 1.22); ADK has no public call that deletes user-scoped state.
    """
    from sqlalchemy import delete

    await session_service._prepare_tables()
    schema = session_service._get_schema_classes()
    targets = (
        ("adk_events", schema.StorageEvent),
        ("adk_sessions", schema.StorageSession),
        ("adk_user_states", schema.StorageUserState),
    )
    counts: dict[str, int] = {}
    async with session_service.database_session_factory() as sql:
        try:
            for label, model in targets:
                res = await sql.execute(delete(model).where(model.app_name == app_name, model.user_id == user_id))
                counts[label] = res.rowcount
            await sql.commit()
        except Exception:
            await sql.rollback()
            raise
    return counts


async def delete_all_user_data(user_id: str, session_service, app_name: str) -> dict[str, Any]:
    """Run both deletions; report counts per table and any store that failed."""
    result: dict[str, Any] = {"deleted": {}, "errors": {}}
    try:
        result["deleted"].update(await asyncio.to_thread(delete_app_db_rows, user_id))
    except Exception as e:  # noqa: BLE001
        result["errors"]["app_database"] = f"{type(e).__name__}: {e}"[:200]
    try:
        result["deleted"].update(await delete_session_db_rows(session_service, app_name, user_id))
    except Exception as e:  # noqa: BLE001
        result["errors"]["session_database"] = f"{type(e).__name__}: {e}"[:200]
    return result
