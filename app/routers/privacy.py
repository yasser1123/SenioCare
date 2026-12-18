"""Consent and data-deletion routes. Logic lives in app/privacy.py.

Authorisation is done by app/auth.py: these paths are owner-only, so a
caregiver on the user's allow-list gets 403 here even though they may read
the user's chat history and reports.
"""

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import privacy

router = APIRouter(tags=["Privacy"])


class ConsentRequest(BaseModel):
    consent_type: str
    granted: bool
    version: str = privacy.CURRENT_CONSENT_VERSION


def _adk():
    # Imported lazily: app.config builds the ADK session service at import time.
    from app.config import APP_NAME, session_service

    return session_service, APP_NAME


@router.get("/consent/{user_id}")
async def get_consent(user_id: str):
    """Current consent per type (null = never recorded, default behaviour) and the full history."""
    try:
        data = await asyncio.to_thread(privacy.get_consent, user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read consent: {e}")
    return {"success": True, "user_id": user_id, **data}


@router.post("/consent/{user_id}")
async def set_consent(user_id: str, body: ConsentRequest):
    """Grant (granted=true) or withdraw (granted=false). Appends a row; history is kept."""
    if body.consent_type not in privacy.CONSENT_TYPES:
        raise HTTPException(status_code=400, detail=f"consent_type must be one of {list(privacy.CONSENT_TYPES)}")
    try:
        row = await asyncio.to_thread(
            privacy.record_consent, user_id, body.consent_type, body.granted, body.version, user_id
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to record consent: {e}")
    return {"success": True, "user_id": user_id, "recorded": row}


@router.delete("/user-data/{user_id}")
async def delete_all_my_data(user_id: str):
    """Delete every per-user record the backend holds; returns row counts per table.

    See app/privacy.py for the exact tables. The Firebase account itself is not
    deleted (the app does that with the Firebase client SDK), nor are backups.
    """
    session_service, app_name = _adk()
    result = await privacy.delete_all_user_data(user_id, session_service, app_name)
    from app import auth

    auth._caregiver_cache.pop(user_id, None)  # the deleted allow-list must not linger in the cache
    if result["errors"]:
        raise HTTPException(status_code=500, detail={"message": "Deletion incomplete; retry", **result})
    return {"success": True, "user_id": user_id, **result}
