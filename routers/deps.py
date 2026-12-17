# routers/deps.py
"""Shared FastAPI dependencies for the routers."""
from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db

DbSession = Annotated[AsyncSession, Depends(get_db)]

OWNER_ONLY_RESPONSES = {403: {"description": "Only organisation owners can do this"}}


def require_owner(request: Request) -> str:
    """Allow only a signed-in owner through; return their user id.

    API keys are never owners: they belong to a machine, not a person.
    """
    is_user = getattr(request.state, "auth_type", None) == "user"
    if not is_user or getattr(request.state, "role", None) != "owner":
        raise HTTPException(
            status_code=403,
            detail="Only organisation owners can do this",
        )
    return request.state.user_id


OwnerId = Annotated[str, Depends(require_owner)]
