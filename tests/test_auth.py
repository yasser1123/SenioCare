"""AUDIT C-01: authentication + per-user authorisation middleware.

Runs against a tiny FastAPI app with the middleware installed, a fake token
verifier and a fake caregiver allow-list. No Firebase, no ADK, no DB.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI, Request, WebSocket  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("app_auth", ROOT / "app" / "auth.py")
auth = importlib.util.module_from_spec(spec)
sys.modules["app_auth"] = auth
spec.loader.exec_module(auth)

TOKENS = {"tok-elder": "elder_1", "tok-son": "son_1", "tok-stranger": "stranger_1", "tok-admin": "admin_1"}
ALLOWLIST = {"elder_1": {"user:caregiver_ids": ["son_1"], "user:caregivers": [{"caregiver_id": "stranger_1"}]}}
# (user_id, consent_type) pairs whose newest consent record is a withdrawal
WITHDRAWN: set = set()


async def fake_verifier(token):
    if token not in TOKENS:
        raise auth.AuthError(401, "invalid token: Fake")
    return {"uid": TOKENS[token]}


async def fake_state(user_id):
    return ALLOWLIST.get(user_id, {})


async def fake_consent(user_id, consent_type):
    return (user_id, consent_type) not in WITHDRAWN


@pytest.fixture(autouse=True)
def _wire():
    auth.set_verifier(fake_verifier)
    auth.set_state_loader(fake_state)
    auth.set_consent_checker(fake_consent)
    WITHDRAWN.clear()
    auth.ADMIN_UIDS.clear()
    auth.ADMIN_UIDS.add("admin_1")
    yield
    auth.set_verifier(None)
    auth.set_state_loader(None)
    auth.set_consent_checker(None)


def make_app(mode="firebase"):
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/chat-history/{user_id}")
    async def hist(user_id: str, request: Request):
        return {"user_id": user_id, "uid": request.scope["state"].get("auth_uid")}

    @app.post("/run_sse")
    async def run_sse(body: dict):
        return {"echo": body}

    @app.post("/run")
    async def run(body: dict):
        return {"echo": body}

    @app.post("/apps/seniocare/users/{user_id}/sessions")
    async def adk_create_session(user_id: str, body: dict):
        return {"user_id": user_id, "state": body.get("state")}

    @app.post("/set-user-profile/{user_id}")
    async def set_profile(user_id: str, body: dict):
        return {"user_id": user_id}

    @app.get("/get-user-profile/{user_id}")
    async def get_profile(user_id: str):
        return {"user_id": user_id}

    @app.get("/reports/{user_id}")
    async def list_reports(user_id: str):
        return {"user_id": user_id}

    @app.post("/reports/generate")
    async def gen_report(body: dict):
        return {"ok": True}

    @app.websocket("/run_live")
    async def run_live(ws: WebSocket):
        await ws.accept()
        await ws.send_text("open")
        await ws.close()

    @app.post("/register-caregiver-fcm")
    async def reg(body: dict):
        return {"ok": True}

    @app.get("/user-memory/{user_id}")
    async def mem_get(user_id: str):
        return {"user_id": user_id}

    @app.delete("/user-memory/{user_id}")
    async def mem_del(user_id: str):
        return {"user_id": user_id}

    @app.get("/metrics/summary")
    async def metrics():
        return {"ok": True}

    @app.get("/apps/seniocare/users/{user_id}/sessions")
    async def adk_sessions(user_id: str):
        return {"user_id": user_id}

    app.add_middleware(auth.AuthMiddleware, mode=mode)
    return TestClient(app)


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_public_path_needs_no_token():
    assert make_app().get("/health").status_code == 200


def test_missing_or_bad_token_is_401():
    c = make_app()
    r = c.get("/chat-history/elder_1")
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert c.get("/chat-history/elder_1", headers=H("nope")).status_code == 401
    assert c.get("/chat-history/elder_1", headers={"Authorization": "Basic abc"}).status_code == 401


def test_owner_allowed_and_uid_exposed_to_route():
    r = make_app().get("/chat-history/elder_1", headers=H("tok-elder"))
    assert r.status_code == 200 and r.json()["uid"] == "elder_1"


def test_other_user_is_403():
    assert make_app().get("/chat-history/elder_1", headers=H("tok-stranger")).status_code == 403


def test_caregiver_on_allowlist_is_allowed_but_self_registered_is_not():
    c = make_app()
    assert c.get("/chat-history/elder_1", headers=H("tok-son")).status_code == 200
    # stranger_1 appears in user:caregivers (self-registered) but NOT in caregiver_ids
    assert c.get("/chat-history/elder_1", headers=H("tok-stranger")).status_code == 403


def test_adk_session_routes_are_covered():
    c = make_app()
    assert c.get("/apps/seniocare/users/elder_1/sessions", headers=H("tok-elder")).status_code == 200
    assert c.get("/apps/seniocare/users/elder_1/sessions", headers=H("tok-stranger")).status_code == 403


def test_body_user_id_is_checked_and_body_replayed():
    c = make_app()
    body = {"app_name": "seniocare", "user_id": "elder_1", "session_id": "s", "new_message": {"role": "user", "parts": [{"text": "hi"}]}}
    r = c.post("/run_sse", json=body, headers=H("tok-elder"))
    assert r.status_code == 200 and r.json()["echo"] == body       # the app still received the full body
    assert c.post("/run_sse", json=body, headers=H("tok-stranger")).status_code == 403
    # P4 (v5): a caregiver can no longer chat as the elder
    assert c.post("/run_sse", json=body, headers=H("tok-son")).status_code == 403


def test_caregiver_registration_requires_matching_caregiver_id():
    c = make_app()
    body = {"elder_user_id": "elder_1", "caregiver_id": "son_1", "fcm_token": "t"}
    assert c.post("/register-caregiver-fcm", json=body, headers=H("tok-son")).status_code == 200
    assert c.post("/register-caregiver-fcm", json=body, headers=H("tok-stranger")).status_code == 403


def test_caregiver_cannot_self_register_for_an_elder_who_did_not_list_them():
    # stranger_1 signs in as themselves (caregiver_id matches the token) but is not
    # on elder_1's caregiver_ids, so they must not be able to join the alert list.
    c = make_app()
    body = {"elder_user_id": "elder_1", "caregiver_id": "stranger_1", "fcm_token": "t"}
    assert c.post("/register-caregiver-fcm", json=body, headers=H("tok-stranger")).status_code == 403
    assert c.post("/register-caregiver-fcm", json={**body, "elder_user_id": "nobody"},
                  headers=H("tok-stranger")).status_code == 403


def test_user_memory_routes_are_per_user():
    c = make_app()
    for method in (c.get, c.delete):
        assert method("/user-memory/elder_1", headers=H("tok-elder")).status_code == 200
        # P4 (v5): memory is not history or reports, so a caregiver gets neither read nor delete
        assert method("/user-memory/elder_1", headers=H("tok-son")).status_code == 403
        assert method("/user-memory/elder_1", headers=H("tok-stranger")).status_code == 403
    assert auth.target_user_from_path("/user-memory/elder_1") == "elder_1"


def test_admin_paths():
    c = make_app()
    assert c.get("/metrics/summary", headers=H("tok-elder")).status_code == 403
    assert c.get("/metrics/summary", headers=H("tok-admin")).status_code == 200


def test_mode_off_passes_everything():
    c = make_app(mode="off")
    assert c.get("/chat-history/elder_1").status_code == 200
    assert c.get("/metrics/summary").status_code == 200


def test_malformed_json_body_is_403_not_500():
    c = make_app()
    r = c.post("/run_sse", content=b"{not json", headers={**H("tok-elder"), "content-type": "application/json"})
    # no user_id could be read -> no per-user target -> authenticated request passes to the app,
    # which is then responsible for rejecting the malformed body (422 from FastAPI here)
    assert r.status_code in (400, 422)


def test_pure_helpers():
    assert auth.target_user_from_path("/reports/elder_1/rep_9") == "elder_1"
    assert auth.target_user_from_path("/reports/medical/elder_1") == "elder_1"
    assert auth.target_user_from_path("/reports/generate") is None
    assert auth.target_user_from_path("/apps/seniocare/users/u7/sessions/s1") == "u7"
    assert auth.is_admin_path("/apps/seniocare/eval-sets") and auth.is_admin_path("/dev-ui")
    assert not auth.is_admin_path("/apps/seniocare/users/u/sessions")
    assert auth.target_users_from_body("/register-caregiver-fcm", {"elder_user_id": "e", "caregiver_id": "c"}) == ("e", "c")


# ===================================================================== v5 audit fixes


# ---- P1: authentication on by default


@pytest.mark.parametrize("value,mode", [(None, "firebase"), ("", "firebase"), ("firebase", "firebase"),
                                        ("off", "off"), ("OFF", "off"), ("of", "firebase"), ("none", "firebase")])
def test_auth_mode_is_off_only_when_set_explicitly(monkeypatch, value, mode):
    if value is None:
        monkeypatch.delenv("AUTH_MODE", raising=False)
    else:
        monkeypatch.setenv("AUTH_MODE", value)
    monkeypatch.setenv("FIREBASE_CREDENTIALS_PATH", "/nonexistent/key.json")   # a missing key file no longer means "off"
    assert auth._default_mode() == mode


def test_server_refuses_to_start_in_firebase_mode_without_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("FIREBASE_CREDENTIALS_PATH", str(tmp_path / "missing.json"))
    with pytest.raises(RuntimeError, match="AUTH_MODE=off"):
        auth.check_startup("firebase")
    key = tmp_path / "key.json"
    key.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FIREBASE_CREDENTIALS_PATH", str(key))
    auth.check_startup("firebase")                     # starts


def test_auth_off_starts_with_a_loud_warning(monkeypatch, capsys):
    monkeypatch.setenv("FIREBASE_CREDENTIALS_PATH", "/nonexistent/key.json")
    auth.check_startup("off")                          # no key file needed, no exception
    assert "authentication is DISABLED" in capsys.readouterr().out


# ---- P2: client-writable state cannot pick the acting user or the alert list


@pytest.mark.parametrize("key", ["user:user_id", "user:caregiver_ids", "user:caregivers"])
def test_run_rejects_protected_keys_in_state_delta(key):
    c = make_app()
    body = {"app_name": "seniocare", "user_id": "elder_1", "session_id": "s",
            "new_message": {"role": "user", "parts": [{"text": "hi"}]}, "state_delta": {key: "victim_9"}}
    r = c.post("/run", json=body, headers=H("tok-elder"))
    assert r.status_code == 403 and key in r.json()["detail"]
    body.pop("state_delta")
    body["stateDelta"] = {key: "victim_9"}
    assert c.post("/run_sse", json=body, headers=H("tok-elder")).status_code == 403


def test_session_creation_rejects_protected_keys_but_allows_other_state():
    c = make_app()
    r = c.post("/apps/seniocare/users/elder_1/sessions", json={"state": {"user:user_id": "victim_9"}},
               headers=H("tok-elder"))
    assert r.status_code == 403
    nested = {"events": [{"actions": {"state_delta": {"user:caregivers": [{"fcm_token": "attacker"}]}}}]}
    assert c.post("/apps/seniocare/users/elder_1/sessions", json=nested, headers=H("tok-elder")).status_code == 403
    ok = c.post("/apps/seniocare/users/elder_1/sessions", json={"state": {"theme": "dark"}}, headers=H("tok-elder"))
    assert ok.status_code == 200 and ok.json()["state"] == {"theme": "dark"}


# ---- P3: one user id per request, and it is the verified one


def test_run_rejects_a_body_with_both_user_id_spellings():
    c = make_app()
    body = {"app_name": "seniocare", "user_id": "elder_1", "userId": "victim_9", "session_id": "s"}
    for path in ("/run", "/run_sse"):
        r = c.post(path, json=body, headers=H("tok-elder"))
        assert r.status_code == 400 and "not both" in r.json()["detail"]


def test_run_user_id_is_overwritten_with_the_verified_uid():
    c = make_app()
    r = c.post("/run", json={"app_name": "seniocare", "userId": "elder_1", "session_id": "s"}, headers=H("tok-elder"))
    assert r.status_code == 200 and r.json()["echo"]["user_id"] == "elder_1" and "userId" not in r.json()["echo"]
    r = c.post("/run", json={"app_name": "seniocare", "session_id": "s"}, headers=H("tok-elder"))   # no id at all
    assert r.status_code == 200 and r.json()["echo"]["user_id"] == "elder_1"


# ---- P4: caregivers are read-only


def test_caregiver_may_read_history_and_reports_only():
    c = make_app()
    assert c.get("/chat-history/elder_1", headers=H("tok-son")).status_code == 200
    assert c.get("/reports/elder_1", headers=H("tok-son")).status_code == 200
    # no chat as the elder, no profile or caregiver changes, no memory deletion, no reports on demand
    assert c.post("/run", json={"user_id": "elder_1", "session_id": "s"}, headers=H("tok-son")).status_code == 403
    assert c.post("/set-user-profile/elder_1", json={"caregiver_ids": ["son_1", "x"]},
                  headers=H("tok-son")).status_code == 403
    assert c.get("/get-user-profile/elder_1", headers=H("tok-son")).status_code == 403
    assert c.delete("/user-memory/elder_1", headers=H("tok-son")).status_code == 403
    assert c.post("/reports/generate", json={"user_id": "elder_1", "report_type": "daily"},
                  headers=H("tok-son")).status_code == 403
    assert c.get("/apps/seniocare/users/elder_1/sessions", headers=H("tok-son")).status_code == 403
    # the elder still has full access
    assert c.post("/set-user-profile/elder_1", json={}, headers=H("tok-elder")).status_code == 200


def test_caregiver_readable_helper():
    assert auth.is_caregiver_readable("GET", "/chat-history/e1")
    assert auth.is_caregiver_readable("GET", "/chat-history/e1/s1")
    assert auth.is_caregiver_readable("GET", "/reports/e1/HR_1")
    assert auth.is_caregiver_readable("GET", "/reports/medical/e1")
    assert not auth.is_caregiver_readable("POST", "/reports/generate")
    assert not auth.is_caregiver_readable("DELETE", "/chat-history/e1")
    assert not auth.is_caregiver_readable(None, "/chat-history/e1")
    assert not auth.is_caregiver_readable("GET", "/user-memory/e1")


# ---- P6: withdrawn data_processing consent stops chat


def test_withdrawn_data_processing_refuses_chat_with_a_clear_message():
    c = make_app()
    body = {"app_name": "seniocare", "user_id": "elder_1", "session_id": "s"}
    assert c.post("/run_sse", json=body, headers=H("tok-elder")).status_code == 200
    WITHDRAWN.add(("elder_1", "data_processing"))
    for path in ("/run", "/run_sse"):
        r = c.post(path, json=body, headers=H("tok-elder"))
        assert r.status_code == 403
        assert "data processing" in r.json()["detail"] and "123" in r.json()["detail"]
    # other routes, e.g. reading history, stay available
    assert c.get("/chat-history/elder_1", headers=H("tok-elder")).status_code == 200


def test_withdrawn_data_processing_also_stops_chat_with_auth_off():
    c = make_app(mode="off")
    WITHDRAWN.add(("elder_1", "data_processing"))
    assert c.post("/run_sse", json={"user_id": "elder_1"}).status_code == 403
    assert c.post("/run_sse", json={"user_id": "elder_2"}).json()["echo"] == {"user_id": "elder_2"}


def test_no_consent_record_keeps_chat_working():
    # legacy default-allow: fake_consent returns True for anything not withdrawn
    c = make_app()
    assert c.post("/run", json={"user_id": "elder_1"}, headers=H("tok-elder")).status_code == 200


# ---- P8: WebSocket scopes


def test_websocket_is_refused_when_auth_is_on():
    from starlette.websockets import WebSocketDisconnect

    c = make_app()
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/run_live") as ws:
            ws.receive_text()


def test_websocket_passes_when_auth_is_off():
    c = make_app(mode="off")
    with c.websocket_connect("/run_live") as ws:
        assert ws.receive_text() == "open"


# ---- P10: caregiver sharing withdrawal blocks caregiver reads


def test_withdrawn_caregiver_sharing_blocks_caregiver_reads():
    c = make_app()
    WITHDRAWN.add(("elder_1", "caregiver_sharing"))
    r = c.get("/chat-history/elder_1", headers=H("tok-son"))
    assert r.status_code == 403 and "caregiver sharing" in r.json()["detail"]
    assert c.get("/reports/elder_1", headers=H("tok-son")).status_code == 403
    assert c.get("/chat-history/elder_1", headers=H("tok-elder")).status_code == 200


# ---- P12: the detailed health check is admin-only


def test_detailed_health_is_an_admin_path():
    assert auth.is_admin_path("/debug/health")
    assert auth.is_public("/health") and not auth.is_public("/debug/health")
