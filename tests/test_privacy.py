"""Consent management and "delete all my data" (app/privacy.py, app/routers/privacy.py).

Unit tests: the real auth middleware and the real privacy router on a small
FastAPI app, with a fake token verifier and caregiver allow-list (as in
test_auth.py) and an in-memory fake of the app database connection. The ADK
session-store deletion is faked here; it is exercised for real (SQLite) in
tests_adk/test_privacy_session_delete.py, and the SQL against PostgreSQL in
tests/integration/test_privacy_db.py (needs TEST_DATABASE_URL).
"""

import asyncio
import copy
import re
from datetime import datetime, timezone

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth, notifications, privacy  # noqa: E402
from app.routers import privacy as privacy_router  # noqa: E402
from seniocare.observability import hash_user_id  # noqa: E402

TOKENS = {"tok-elder": "elder_1", "tok-son": "son_1", "tok-stranger": "stranger_1", "tok-elder2": "elder_2"}
ALLOWLIST = {"elder_1": {"user:caregiver_ids": ["son_1"]}}


# ---------------------------------------------------------------------------
# Fake app database (just enough SQL for app/privacy.py)
# ---------------------------------------------------------------------------


class FakeDB:
    def __init__(self, tables=None, fail_on_delete_of=None):
        self.tables = tables if tables is not None else {"user_consent": []}
        self.fail_on_delete_of = fail_on_delete_of
        self._snapshot = None
        self._next_id = 1

    def connect(self):
        return _FakeConn(self)


class _FakeConn:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return _FakeCursor(self.db)

    def commit(self):
        self.db._snapshot = None

    def rollback(self):
        if self.db._snapshot is not None:
            self.db.tables = self.db._snapshot
            self.db._snapshot = None

    def close(self):
        self.rollback()  # like the pooled connection: an uncommitted transaction is discarded


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self._result = []
        self.rowcount = -1

    def execute(self, sql, params=()):
        db = self.db
        if db._snapshot is None:
            db._snapshot = copy.deepcopy(db.tables)
        s = " ".join(sql.split())
        if s.startswith("CREATE TABLE IF NOT EXISTS user_consent"):
            db.tables.setdefault("user_consent", [])
        elif s.startswith("INSERT INTO user_consent"):
            user_id, ctype, granted, version, by = params
            row = {"id": db._next_id, "user_id": user_id, "consent_type": ctype, "granted": granted,
                   "version": version, "recorded_at": datetime.now(timezone.utc), "recorded_by": by}
            db._next_id += 1
            db.tables["user_consent"].append(row)
            self._result = [{k: row[k] for k in ("consent_type", "granted", "version", "recorded_at", "recorded_by")}]
        elif s.startswith("SELECT consent_type"):
            rows = sorted((r for r in db.tables.get("user_consent", []) if r["user_id"] == params[0]),
                          key=lambda r: r["id"])
            self._result = [{k: r[k] for k in ("consent_type", "granted", "version", "recorded_at", "recorded_by")}
                            for r in rows]
        elif s.startswith("SELECT to_regclass"):
            self._result = [{"t": params[0] if params[0] in db.tables else None}]
        elif s.startswith("DELETE FROM"):
            table, column = re.match(r"DELETE FROM (\w+) WHERE (\w+) = %s", s).groups()
            if table == db.fail_on_delete_of:
                raise RuntimeError("simulated failure")
            before = db.tables[table]
            db.tables[table] = [r for r in before if r.get(column) != params[0]]
            self.rowcount = len(before) - len(db.tables[table])
        else:
            raise AssertionError(f"unexpected SQL: {s}")

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)

    def close(self):
        pass


class FakeSessionStore:
    """Stands in for the ADK session DB: rows keyed by user_id."""

    def __init__(self):
        self.rows = {"adk_events": [], "adk_sessions": [], "adk_user_states": []}

    async def delete(self, session_service, app_name, user_id):
        counts = {}
        for label, rows in self.rows.items():
            keep = [r for r in rows if r["user_id"] != user_id]
            counts[label] = len(rows) - len(keep)
            self.rows[label] = keep
        return counts


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(privacy, "_get_connection", fake.connect)
    return fake


@pytest.fixture
def client(db, monkeypatch):
    async def fake_verifier(token):
        if token not in TOKENS:
            raise auth.AuthError(401, "invalid token: Fake")
        return {"uid": TOKENS[token]}

    async def fake_state(user_id):
        return ALLOWLIST.get(user_id, {})

    auth.set_verifier(fake_verifier)
    auth.set_state_loader(fake_state)
    monkeypatch.setattr(privacy_router, "_adk", lambda: (object(), "seniocare"))

    app = FastAPI()
    app.include_router(privacy_router.router)

    @app.get("/chat-history/{user_id}")  # a normal per-user route, for contrast
    async def hist(user_id: str):
        return {"user_id": user_id}

    app.add_middleware(auth.AuthMiddleware, mode="firebase")
    yield TestClient(app)
    auth.set_verifier(None)
    auth.set_state_loader(None)


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


# ---------------------------------------------------------------------------
# Consent: authentication and authorisation
# ---------------------------------------------------------------------------


def test_unauthenticated_requests_are_401(client):
    assert client.get("/consent/elder_1").status_code == 401
    assert client.post("/consent/elder_1", json={"consent_type": "caregiver_sharing", "granted": False}).status_code == 401
    assert client.delete("/user-data/elder_1").status_code == 401
    assert client.get("/consent/elder_1", headers=H("bad-token")).status_code == 401


def test_owner_can_read_grant_and_withdraw_consent(client):
    r = client.get("/consent/elder_1", headers=H("tok-elder"))
    assert r.status_code == 200
    assert r.json()["current"] == {"data_processing": None, "caregiver_sharing": None}  # never recorded

    body = {"consent_type": "caregiver_sharing", "granted": True}
    assert client.post("/consent/elder_1", json=body, headers=H("tok-elder")).status_code == 200
    r = client.post("/consent/elder_1", json={**body, "granted": False}, headers=H("tok-elder"))
    assert r.status_code == 200 and r.json()["recorded"]["granted"] is False

    data = client.get("/consent/elder_1", headers=H("tok-elder")).json()
    assert data["current"]["caregiver_sharing"]["granted"] is False
    assert data["current"]["caregiver_sharing"]["recorded_by"] == "elder_1"
    assert data["current"]["data_processing"] is None
    # append-only: the grant and the withdrawal are both kept
    assert [h["granted"] for h in data["history"]] == [True, False]


def test_unknown_consent_type_is_400(client):
    r = client.post("/consent/elder_1", json={"consent_type": "marketing", "granted": True}, headers=H("tok-elder"))
    assert r.status_code == 400


def test_another_user_gets_403(client, db):
    body = {"consent_type": "caregiver_sharing", "granted": False}
    assert client.get("/consent/elder_1", headers=H("tok-stranger")).status_code == 403
    assert client.post("/consent/elder_1", json=body, headers=H("tok-elder2")).status_code == 403
    assert client.delete("/user-data/elder_1", headers=H("tok-stranger")).status_code == 403
    assert db.tables["user_consent"] == []


def test_caregiver_cannot_read_or_change_consent_or_delete_data(client, db):
    # son_1 is on elder_1's allow-list, so ordinary per-user routes are open to them ...
    assert client.get("/chat-history/elder_1", headers=H("tok-son")).status_code == 200
    # ... but consent and deletion are owner-only
    body = {"consent_type": "caregiver_sharing", "granted": True}
    assert client.post("/consent/elder_1", json=body, headers=H("tok-son")).status_code == 403
    assert client.get("/consent/elder_1", headers=H("tok-son")).status_code == 403
    assert client.delete("/user-data/elder_1", headers=H("tok-son")).status_code == 403
    assert db.tables["user_consent"] == []


def test_owner_only_helper():
    assert auth.is_owner_only("/consent/u1") and auth.is_owner_only("/user-data/u1")
    assert not auth.is_owner_only("/chat-history/u1")
    assert auth.target_user_from_path("/consent/u1") == "u1"
    assert auth.target_user_from_path("/user-data/u1") == "u1"


# ---------------------------------------------------------------------------
# Consent enforcement on the caregiver notification path
# ---------------------------------------------------------------------------

CAREGIVERS = [{"caregiver_id": "son_1", "name": "Son", "fcm_token": "tok"}]


@pytest.fixture
def firebase_calls(monkeypatch):
    calls = []

    def fake_init():
        calls.append(1)
        return False  # stop before any real FCM send

    monkeypatch.setattr(notifications, "init_firebase", fake_init)
    return calls


def _notify(user_id="elder_1", report_type="daily"):
    return asyncio.run(notifications.notify_caregivers(
        caregivers=CAREGIVERS, elder_name="Ahmed", report_type=report_type, report_id="r1", elder_user_id=user_id,
    ))


def test_withdrawn_caregiver_sharing_blocks_notifications(db, firebase_calls):
    privacy.record_consent("elder_1", "caregiver_sharing", False)
    for kind in ("daily", "emergency"):
        assert _notify(report_type=kind) == {"sent": 0, "failed": 0, "details": ["caregiver_sharing_withdrawn"]}
    assert firebase_calls == []  # never got as far as FCM


def test_no_consent_record_keeps_default_behaviour(db, firebase_calls):
    assert privacy.caregiver_sharing_allowed("elder_1") is True
    assert _notify()["details"] == ["firebase_not_initialized"]  # passed the consent gate
    assert firebase_calls == [1]


def test_regranting_after_withdrawal_reenables_notifications(db, firebase_calls):
    privacy.record_consent("elder_1", "caregiver_sharing", False)
    privacy.record_consent("elder_1", "caregiver_sharing", True)
    assert _notify()["details"] == ["firebase_not_initialized"]


def test_withdrawal_is_per_user(db, firebase_calls):
    privacy.record_consent("elder_2", "caregiver_sharing", False)
    assert _notify("elder_1")["details"] == ["firebase_not_initialized"]
    assert _notify("elder_2")["details"] == ["caregiver_sharing_withdrawn"]


def test_consent_lookup_failure_falls_back_to_default(monkeypatch, firebase_calls):
    def broken():
        raise RuntimeError("APP_DATABASE_URL is not set")

    monkeypatch.setattr(privacy, "_get_connection", broken)
    assert privacy.caregiver_sharing_allowed("elder_1") is True  # documented default, logged as a warning
    assert privacy.data_processing_allowed("elder_1") is True


def test_data_processing_consent_follows_the_newest_record(db):
    # P6 (v5): no record = legacy default-allow; the newest row decides
    assert privacy.data_processing_allowed("elder_1") is True
    privacy.record_consent("elder_1", "data_processing", False)
    assert privacy.data_processing_allowed("elder_1") is False
    assert privacy.caregiver_sharing_allowed("elder_1") is True     # independent consent types
    privacy.record_consent("elder_1", "data_processing", True)
    assert privacy.data_processing_allowed("elder_1") is True


def test_withdrawn_caregiver_sharing_blocks_caregiver_reads(client, db):
    # P10 (v5): withdrawal stops caregiver reads, not only pushes
    assert client.get("/chat-history/elder_1", headers=H("tok-son")).status_code == 200
    privacy.record_consent("elder_1", "caregiver_sharing", False)
    r = client.get("/chat-history/elder_1", headers=H("tok-son"))
    assert r.status_code == 403 and "caregiver sharing" in r.json()["detail"]
    assert client.get("/chat-history/elder_1", headers=H("tok-elder")).status_code == 200   # the owner still can


def test_delete_removes_trace_rows_under_the_keyed_and_the_old_hash(client, db, sessions, monkeypatch):
    # P11 (v5): rows written before a hash key was set carry the plain hash
    from seniocare import observability as obs

    monkeypatch.setenv(obs.USER_HASH_KEY_ENV, "k")
    keyed, plain = obs.hash_user_id("elder_1"), obs.legacy_hash_user_id("elder_1")
    assert keyed != plain
    db.tables["llm_traces"] = [{"user_hash": keyed}, {"user_hash": plain}, {"user_hash": "someone_else"}]
    r = client.delete("/user-data/elder_1", headers=H("tok-elder"))
    assert r.status_code == 200 and r.json()["deleted"]["llm_traces"] == 2
    assert db.tables["llm_traces"] == [{"user_hash": "someone_else"}]


# ---------------------------------------------------------------------------
# Delete all my data
# ---------------------------------------------------------------------------


def _seed(db):
    for uid in ("elder_1", "elder_2"):
        db.tables.setdefault("health_reports", []).extend([{"user_id": uid}, {"user_id": uid}])
        db.tables.setdefault("medical_reports", []).append({"user_id": uid})
        db.tables.setdefault("llm_traces", []).extend([{"user_hash": hash_user_id(uid)}] * 3)
        privacy.record_consent(uid, "caregiver_sharing", False)
        privacy.record_consent(uid, "data_processing", True)


@pytest.fixture
def sessions(monkeypatch):
    store = FakeSessionStore()
    for uid in ("elder_1", "elder_2"):
        store.rows["adk_sessions"] += [{"user_id": uid}, {"user_id": uid}]
        store.rows["adk_events"] += [{"user_id": uid}] * 4
        store.rows["adk_user_states"].append({"user_id": uid})
    monkeypatch.setattr(privacy, "delete_session_db_rows", store.delete)
    return store


def test_delete_all_removes_only_the_owners_rows(client, db, sessions):
    _seed(db)
    auth._caregiver_cache["elder_1"] = (1e18, {"son_1"})
    r = client.delete("/user-data/elder_1", headers=H("tok-elder"))
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == {
        "health_reports": 2, "medical_reports": 1, "user_consent": 2, "llm_traces": 3,
        "adk_events": 4, "adk_sessions": 2, "adk_user_states": 1,
    }
    assert r.json()["errors"] == {}
    # nothing of elder_1 remains, elder_2 is untouched
    for table, rows in db.tables.items():
        key = "user_hash" if table == "llm_traces" else "user_id"
        assert not [x for x in rows if x[key] in ("elder_1", hash_user_id("elder_1"))], table
        assert [x for x in rows if x[key] in ("elder_2", hash_user_id("elder_2"))], table
    for label, rows in sessions.rows.items():
        assert {x["user_id"] for x in rows} == {"elder_2"}, label
    assert "elder_1" not in auth._caregiver_cache
    # repeating the request is harmless
    again = client.delete("/user-data/elder_1", headers=H("tok-elder")).json()["deleted"]
    assert set(again.values()) == {0}


def test_app_db_deletion_is_one_transaction(db):
    _seed(db)
    db.fail_on_delete_of = "user_consent"  # third table: the first two deletes must roll back
    with pytest.raises(RuntimeError):
        privacy.delete_app_db_rows("elder_1")
    assert len([x for x in db.tables["health_reports"] if x["user_id"] == "elder_1"]) == 2
    assert len([x for x in db.tables["medical_reports"] if x["user_id"] == "elder_1"]) == 1


def test_failed_store_is_reported_as_500(client, db, sessions):
    _seed(db)
    db.fail_on_delete_of = "medical_reports"
    r = client.delete("/user-data/elder_1", headers=H("tok-elder"))
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert "app_database" in detail["errors"] and detail["deleted"]["adk_sessions"] == 2


def test_missing_tables_count_as_zero(db, monkeypatch):
    # a database where reports/traces were never created
    assert privacy.delete_app_db_rows("elder_1") == {
        "health_reports": 0, "medical_reports": 0, "user_consent": 0, "llm_traces": 0,
    }
