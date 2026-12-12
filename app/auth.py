"""
Authentication and per-user authorisation for every route (AUDIT C-01).

Before this module existed, every endpoint, including ADK's ``/run_sse`` and
``/apps/{app}/users/{user_id}/sessions/…``, accepted any ``user_id`` from any
caller. Health profiles, conversations and reports were readable and
writable by anyone who knew (or guessed) an id.

Design
------
- **Firebase ID tokens.** The Flutter apps already sign users in with
  Firebase, and ``firebase-admin`` is already a dependency for push
  notifications, so ``Authorization: Bearer <id_token>`` is verified with
  ``firebase_admin.auth.verify_id_token``. The verifier is pluggable
  (``set_verifier``) for tests and for other identity providers.
- **Pure ASGI middleware**, not a router dependency, so ADK's own routes are
  covered too. The target ``user_id`` is taken from the path when the route
  has one, otherwise from the JSON body (``user_id`` for ``/run_sse``,
  ``/run``, ``/create-session``, ``/reports/generate``; ``elder_user_id`` +
  ``caregiver_id`` for ``/register-caregiver-fcm``). The body is read once and
  replayed to the app.
- **Owner-only routes.** ``/consent/{user_id}`` and ``/user-data/{user_id}``
  accept only ``uid == user_id``; the caregiver allow-list does not apply.
- **Rule.** A request may act on ``user_id`` U when the token's ``uid`` is U.
  A caregiver — ``uid`` listed in U's ``user:caregiver_ids``, the allow-list
  the elder's own profile controls — gets READ-ONLY access: GET on U's chat
  history and reports, and only while U has not withdrawn
  ``caregiver_sharing`` (v5, P4 and P10). Before v5 a caregiver could chat as
  the elder, overwrite the profile and the caregiver list, and delete memory.
  Being present in ``user:caregivers`` is not enough, because a caregiver
  writes that list themselves when registering a push token. Admin-only
  surfaces (ADK dev UI, debug traces, eval sets, ``/metrics``,
  ``/debug/health``) require ``uid`` in ``ADMIN_UIDS``.
- **Chat requests** (``/run``, ``/run_sse``, v5): a body with both ``user_id``
  and ``userId`` is rejected (ADK accepts either spelling, so the two could
  disagree, P3); the user id is then overwritten with the verified ``uid``.
  A user whose newest ``data_processing`` consent row is a withdrawal is
  refused with a clear message (P6), in every auth mode.
- **Client-writable state** (v5, P2): a request body that tries to set
  ``user:user_id``, ``user:caregiver_ids`` or ``user:caregivers`` (through
  ``state_delta`` on /run or the ``state`` of a new ADK session) is rejected.
  Tools and callbacks also stop trusting those keys (seniocare/identity.py).
- **WebSockets** (ADK ``/run_live``) are refused unless ``AUTH_MODE=off`` (P8):
  this middleware cannot read a bearer token from a browser WebSocket.
- **Modes.** ``AUTH_MODE=firebase`` (the default since v5, P1) enforces all of
  the above, and the server refuses to start without the Firebase
  service-account file (``check_startup``). ``AUTH_MODE=off`` must be set
  explicitly; it disables authentication (local development, the eval
  harness in HTTP mode) and is announced loudly at startup. Any other value
  is treated as ``firebase``.

What this does not do: rate limiting, or token revocation checks
(``check_revoked``). Those are listed in docs/PLAN.md as follow-ups.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Awaitable, Callable, Optional

from seniocare import observability as obs

logger = logging.getLogger("seniocare.auth")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _default_mode() -> str:
    """``off`` only when set explicitly; unset or any other value means ``firebase`` (P1, v5).

    Until v5 an unset AUTH_MODE silently became ``off`` whenever the Firebase key
    file was missing, so a deployment that lost its key file served every
    endpoint without authentication."""
    explicit = os.environ.get("AUTH_MODE", "").strip().lower()
    return "off" if explicit == "off" else "firebase"


def firebase_credentials_path() -> str:
    # Same default path as app/config.py, resolved here so this module can be
    # imported without the ADK-backed config (tests, tooling).
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.environ.get("FIREBASE_CREDENTIALS_PATH", os.path.join(root, "seniocare-firebase-adminsdk.json"))


AUTH_MODE = _default_mode()
ADMIN_UIDS = {u.strip() for u in os.environ.get("ADMIN_UIDS", "").split(",") if u.strip()}

OFF_WARNING = ("AUTH_MODE=off: authentication is DISABLED and every endpoint is open to anyone who can reach "
               "this server. Use it only for local development and the eval harness.")


def check_startup(mode: Optional[str] = None) -> None:
    """Called once before the app is built (main.py). Refuses to start in firebase
    mode without the service-account file; warns loudly when auth is off."""
    mode = (mode or AUTH_MODE).lower()
    if mode == "off":
        logger.warning(OFF_WARNING)
        print("\n" + "!" * 78 + f"\n[SenioCare] WARNING: {OFF_WARNING}\n" + "!" * 78 + "\n")
        return
    path = firebase_credentials_path()
    if not os.path.exists(path):
        raise RuntimeError(
            f"AUTH_MODE=firebase but the Firebase service-account file was not found at {path!r}. "
            "Set FIREBASE_CREDENTIALS_PATH, or set AUTH_MODE=off explicitly for local development."
        )


PUBLIC_PATHS = {"/", "/health", "/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc", "/list-apps", "/favicon.ico"}
ADMIN_PREFIXES = ("/dev-ui", "/debug/", "/builder/", "/metrics", "/apps/{app}/eval")
_ADMIN_RE = re.compile(r"^/apps/[^/]+/(eval|metrics-info)")

# What a caregiver may do: GET the elder's chat history and reports (P4, v5)
_CAREGIVER_READ_RES = [
    re.compile(r"^/chat-history/[^/]+(?:/[^/]+)?$"),
    re.compile(r"^/reports/medical/[^/]+$"),
    re.compile(r"^/reports/[^/]+(?:/[^/]+)?$"),
]
# Chat requests: consent-gated, and the user id is overwritten with the verified uid
_CHAT_PATHS = {"/run", "/run_sse"}
# ADK session routes; their bodies can carry initial state or a state delta
_ADK_SESSION_RE = re.compile(r"^/apps/[^/]+/users/[^/]+/sessions(?:/|$)")
# State keys a client must never set (P2, v5): who the session acts for, and who gets alerts
PROTECTED_STATE_KEYS = frozenset({"user:user_id", "user:caregiver_ids", "user:caregivers"})

# Routes whose target user is in the path
_PATH_USER_RES = [
    re.compile(r"^/apps/[^/]+/users/(?P<user_id>[^/]+)"),
    re.compile(r"^/(?:chat-history|set-user-profile|get-user-profile|sync-user-profile|user-memory)/(?P<user_id>[^/]+)"),
    re.compile(r"^/reports/medical/(?P<user_id>[^/]+)$"),
    re.compile(r"^/reports/(?P<user_id>[^/]+)(?:/[^/]+)?$"),
    re.compile(r"^/(?:consent|user-data)/(?P<user_id>[^/]+)$"),
]
# Per-user routes that only the user themself may call: caregivers on the
# allow-list may read chat history and reports, but must not read or change the
# user's consent or delete the user's data (app/privacy.py).
_OWNER_ONLY_RE = re.compile(r"^/(?:consent|user-data)/[^/]+$")
# Routes whose target user is in the JSON body
_BODY_USER_PATHS = {"/run_sse", "/run", "/create-session", "/reports/generate", "/register-caregiver-fcm"}
_MAX_BODY_INSPECT = 2 * 1024 * 1024

# ---------------------------------------------------------------------------
# Pluggable verifier and user-state loader
# ---------------------------------------------------------------------------

Verifier = Callable[[str], Awaitable[dict]]
StateLoader = Callable[[str], Awaitable[dict]]


class AuthError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


async def _firebase_verifier(token: str) -> dict:
    import asyncio

    from firebase_admin import auth as fb_auth

    from app.notifications import init_firebase

    if not init_firebase():
        raise AuthError(503, "authentication unavailable: Firebase Admin is not initialised")
    try:
        # verify_id_token is synchronous (may fetch Google's public keys); keep the loop free
        claims = await asyncio.to_thread(fb_auth.verify_id_token, token)
    except Exception as e:  # noqa: BLE001 - expired, malformed, wrong project, …
        raise AuthError(401, f"invalid token: {type(e).__name__}") from e
    return {"uid": claims.get("uid") or claims.get("sub"), "claims": claims}


async def _session_state_loader(user_id: str) -> dict:
    """The elder's user-scoped state (caregiver_ids). Temp-session pattern, like the routers."""
    import uuid

    from app.config import APP_NAME, session_service

    sid = f"_auth_read_{uuid.uuid4().hex[:8]}"
    session = await session_service.create_session(app_name=APP_NAME, user_id=user_id, session_id=sid)
    try:
        return dict(session.state or {})
    finally:
        await session_service.delete_session(app_name=APP_NAME, user_id=user_id, session_id=sid)


ConsentChecker = Callable[[str, str], Awaitable[bool]]


async def _privacy_consent_checker(user_id: str, consent_type: str) -> bool:
    """app/privacy.py's rule: False only if the newest row is a withdrawal."""
    import asyncio

    from app import privacy

    return await asyncio.to_thread(privacy._consent_allowed, user_id, consent_type)


_verifier: Verifier = _firebase_verifier
_state_loader: StateLoader = _session_state_loader
_consent_checker: ConsentChecker = _privacy_consent_checker
_caregiver_cache: dict[str, tuple[float, set[str]]] = {}
CAREGIVER_CACHE_TTL_S = 60.0


def set_verifier(fn: Optional[Verifier]) -> None:
    global _verifier
    _verifier = fn or _firebase_verifier


def set_state_loader(fn: Optional[StateLoader]) -> None:
    global _state_loader, _caregiver_cache
    _state_loader = fn or _session_state_loader
    _caregiver_cache = {}


def set_consent_checker(fn: Optional[ConsentChecker]) -> None:
    global _consent_checker
    _consent_checker = fn or _privacy_consent_checker


async def consent_allowed(user_id: str, consent_type: str) -> bool:
    try:
        return bool(await _consent_checker(user_id, consent_type))
    except Exception as e:  # noqa: BLE001 - same documented default as app/privacy.py
        obs.emit("consent_lookup_failed", consent_type=consent_type, error=type(e).__name__)
        return True


async def caregiver_ids_of(user_id: str) -> set[str]:
    now = time.monotonic()
    hit = _caregiver_cache.get(user_id)
    if hit and hit[0] > now:
        return hit[1]
    try:
        state = await _state_loader(user_id)
    except Exception as e:  # noqa: BLE001
        obs.emit("auth_state_lookup_failed", user_hash=obs.hash_user_id(user_id), error=f"{type(e).__name__}: {e}"[:120])
        return set()
    ids = {str(x) for x in (state.get("user:caregiver_ids") or [])}
    _caregiver_cache[user_id] = (now + CAREGIVER_CACHE_TTL_S, ids)
    return ids


# ---------------------------------------------------------------------------
# Decision logic (pure)
# ---------------------------------------------------------------------------


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith("/docs/")


def is_admin_path(path: str) -> bool:
    return path.startswith(("/dev-ui", "/debug/", "/builder/", "/metrics")) or bool(_ADMIN_RE.match(path))


def is_owner_only(path: str) -> bool:
    return bool(_OWNER_ONLY_RE.match(path))


def is_caregiver_readable(method: Optional[str], path: str) -> bool:
    """GET on the elder's chat history or reports; nothing else (P4, v5)."""
    return (method or "").upper() == "GET" and any(rx.match(path) for rx in _CAREGIVER_READ_RES)


def protected_keys_in(body: Any) -> set[str]:
    """Protected state keys anywhere in a JSON body (state, state_delta, events[].actions…)."""
    found: set[str] = set()
    stack = [body]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            found |= PROTECTED_STATE_KEYS & {str(k) for k in node}
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


def _body_inspected(path: str, method: Optional[str]) -> bool:
    return (method or "").upper() in ("POST", "PUT", "PATCH") and (
        path in _BODY_USER_PATHS or bool(_ADK_SESSION_RE.match(path)))


def target_user_from_path(path: str) -> Optional[str]:
    if path in ("/reports/generate", "/reports/seed"):
        return None
    for rx in _PATH_USER_RES:
        m = rx.match(path)
        if m:
            return m.group("user_id")
    return None


def target_users_from_body(path: str, body: dict) -> tuple[Optional[str], Optional[str]]:
    """(elder/user id the request acts on, caregiver id when the caller registers as one)"""
    if path == "/register-caregiver-fcm":
        return body.get("elder_user_id"), body.get("caregiver_id")
    if path in _BODY_USER_PATHS:
        if "user_id" in body and "userId" in body:
            # ADK accepts either spelling; with both, the id checked here and the
            # id ADK runs as could differ (P3, v5)
            raise AuthError(400, "send either user_id or userId, not both")
        return body.get("user_id") or body.get("userId"), None
    return None, None


async def authorise(uid: str, path: str, target_user: Optional[str], caregiver_self: Optional[str],
                    method: Optional[str] = None) -> None:
    """Raise AuthError(403) unless `uid` may act on this request.

    ``method`` decides what a caregiver may do; without it a caregiver gets nothing."""
    if is_admin_path(path):
        if uid not in ADMIN_UIDS:
            raise AuthError(403, "admin only")
        return
    if path == "/register-caregiver-fcm":
        # A caregiver may register only their own device, and only for an older
        # adult whose allow-list (caregiver_ids) already names them. Registering
        # puts the device on the alert list, so it must not be open to any
        # signed-in account (gap found during the paper revision, 2026-11).
        if not (caregiver_self and uid == caregiver_self):
            raise AuthError(403, "caregiver_id must match the signed-in user")
        if target_user and uid in await caregiver_ids_of(target_user):
            return
        raise AuthError(403, "not on this user's caregiver list")
    if target_user is None:
        return  # authenticated, no per-user resource (e.g. /run without user_id -> app validates)
    if uid == target_user:
        return
    if is_owner_only(path):
        raise AuthError(403, "only the user may do this")
    if uid in await caregiver_ids_of(target_user):
        if not is_caregiver_readable(method, path):
            raise AuthError(403, "caregivers have read-only access to chat history and reports")
        if not await consent_allowed(target_user, "caregiver_sharing"):
            raise AuthError(403, "the user has withdrawn caregiver sharing")
        return
    raise AuthError(403, "not allowed to act on this user")


# ---------------------------------------------------------------------------
# ASGI middleware
# ---------------------------------------------------------------------------


class AuthMiddleware:
    def __init__(self, app, mode: Optional[str] = None):
        self.app = app
        self.mode = (mode or AUTH_MODE).lower()

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind == "websocket" and self.mode != "off":
            # No bearer-token check is possible here for a browser WebSocket, so
            # ADK's /run_live is refused instead of left open (P8, v5).
            message = await receive()
            if message.get("type") == "websocket.connect":
                obs.emit("auth_denied", path=scope.get("path", ""), status=403, reason="websocket refused")
                await send({"type": "websocket.close", "code": 1008})
            return
        if kind != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "") or ""
        method: str = (scope.get("method") or "").upper()
        if self.mode == "off":
            await self._call_without_auth(scope, receive, send, path, method)
            return
        if is_public(path):
            await self.app(scope, receive, send)
            return

        body_bytes: Optional[bytes] = None
        try:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            token = _bearer(headers.get("authorization"))
            if not token:
                raise AuthError(401, "missing bearer token")
            identity = await _verifier(token)
            uid = identity.get("uid")
            if not uid:
                raise AuthError(401, "token has no uid")

            target = target_user_from_path(path)
            caregiver_self = None
            body: Any = None
            if _body_inspected(path, method):
                body_bytes = await _read_body(receive)
                body = _parse_json(body_bytes)
                bad = protected_keys_in(body)
                if bad:
                    raise AuthError(403, f"these state keys are set by the server only: {sorted(bad)}")
                if target is None and path in _BODY_USER_PATHS:
                    target, caregiver_self = target_users_from_body(path, body if isinstance(body, dict) else {})

            await authorise(uid, path, target, caregiver_self, method=method)

            if path in _CHAT_PATHS and method == "POST":
                if not await consent_allowed(uid, "data_processing"):
                    raise AuthError(403, _withdrawn_message())
                if body_bytes and isinstance(body, dict):
                    # One user id per request, and it is the verified one (P3)
                    body.pop("userId", None)
                    body["user_id"] = uid
                    body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    _set_content_length(scope, len(body_bytes))
        except AuthError as e:
            obs.emit("auth_denied", path=path, status=e.status, reason=e.detail[:120])
            await _reject(send, e.status, e.detail)
            return

        scope.setdefault("state", {})["auth_uid"] = uid
        if body_bytes is not None:
            receive = _replay(body_bytes)
        await self.app(scope, receive, send)

    async def _call_without_auth(self, scope, receive, send, path: str, method: str) -> None:
        """AUTH_MODE=off: no authentication, but a withdrawn data_processing consent still stops chat (P6)."""
        if path in _CHAT_PATHS and method == "POST":
            try:
                body_bytes = await _read_body(receive)
            except AuthError as e:
                await _reject(send, e.status, e.detail)
                return
            body = _parse_json(body_bytes)
            user_id = (body.get("user_id") or body.get("userId")) if isinstance(body, dict) else None
            if user_id and not await consent_allowed(str(user_id), "data_processing"):
                obs.emit("consent_refused", path=path, consent_type="data_processing")
                await _reject(send, 403, _withdrawn_message())
                return
            receive = _replay(body_bytes)
        await self.app(scope, receive, send)


def _withdrawn_message() -> str:
    try:
        from app.privacy import DATA_PROCESSING_WITHDRAWN_MESSAGE
        return DATA_PROCESSING_WITHDRAWN_MESSAGE
    except Exception:  # noqa: BLE001 - auth.py is also loaded standalone in tests
        return "Consent to data processing was withdrawn: the assistant cannot process messages. In an emergency call 123."


def _parse_json(body_bytes: Optional[bytes]) -> Any:
    """The parsed body; {} for an empty body; None if it is not JSON (the app rejects it)."""
    if not body_bytes:
        return {}
    try:
        return json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _set_content_length(scope, length: int) -> None:
    headers = [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"content-length"]
    headers.append((b"content-length", str(length).encode("latin-1")))
    scope["headers"] = headers


def _bearer(header: Optional[str]) -> Optional[str]:
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


async def _read_body(receive) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        total += len(chunk)
        if total > _MAX_BODY_INSPECT:
            raise AuthError(413, "request body too large")
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _replay(body: bytes):
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


async def _reject(send, status: int, detail: str) -> None:
    payload = json.dumps({"detail": detail}).encode("utf-8")
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


def describe() -> dict[str, Any]:
    return {"mode": AUTH_MODE, "admins": len(ADMIN_UIDS), "public_paths": sorted(PUBLIC_PATHS)}
