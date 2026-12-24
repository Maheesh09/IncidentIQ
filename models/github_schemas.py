# models/github_schemas.py
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

BIGINT_MAX = 2**63 - 1


class InstallUrlResponse(BaseModel):
    """Where to send the browser to install the GitHub App."""

    url: str


class ConnectInstallationRequest(BaseModel):
    """The values GitHub added to its redirect, passed on by the frontend."""

    installation_id: int = Field(..., ge=1, le=BIGINT_MAX)
    code: str = Field(..., min_length=1, max_length=200)
    state: str = Field(..., min_length=1, max_length=1000)


class InstallationResponse(BaseModel):
    installation_id: int
    account_login: str
    account_type: str
    repository_selection: str = Field(description='"all" or "selected"')
    suspended: bool
    created_at: datetime
    manage_url: str = Field(description="GitHub page to change or uninstall the App")


class InstallationListResponse(BaseModel):
    installations: list[InstallationResponse]


class DisconnectResponse(BaseModel):
    """Disconnecting stops our access. Uninstalling happens on GitHub."""

    manage_url: str
