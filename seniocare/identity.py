"""
Who a turn, a callback or a tool acts for (P2, v5). Pure: no ADK imports.

The API sets the ADK session's ``user_id`` from the verified Firebase uid
(app/auth.py overwrites the body's ``user_id`` on /run and /run_sse, and the
session routes carry it in the path, where the middleware checks it). Session
STATE is different: a client can write it through ``state_delta`` on /run or
the ``state`` of a new session, so ``user:user_id`` in state must never decide
whose data a tool reads or writes. Before v5, a signed-in user could set
``user:user_id`` to another user's id and get a report built from that user's data.
"""

from __future__ import annotations

from typing import Any, Optional


def acting_user_id(ctx: Any) -> Optional[str]:
    """The session's user id for an ADK InvocationContext, CallbackContext or ToolContext.

    Returns None when no session identity is available (never falls back to state)."""
    getters = (
        lambda: ctx.user_id,                                   # InvocationContext, ReadonlyContext
        lambda: ctx.session.user_id,
        lambda: ctx._invocation_context.user_id,               # CallbackContext / ToolContext
        lambda: ctx._invocation_context.session.user_id,
    )
    for get in getters:
        try:
            value = get()
        except Exception:  # noqa: BLE001 - try the next shape
            continue
        if value:
            return str(value)
    return None
