# routers/github.py
"""Connect a customer's GitHub App installation to their organisation.

    1. An owner asks for the install URL. It carries a signed state.
    2. GitHub sends the browser to /github/callback, which has no session and
       therefore saves nothing. It passes the values on to the frontend.
    3. The frontend sends them back with the owner's own token. Only the person
       who started may finish, and only for repositories they can read.
"""
from __future__ import annotations

import logging
import uuid
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from models.github_schemas import (
    ConnectInstallationRequest,
    DisconnectResponse,
    InstallationListResponse,
    InstallationResponse,
    InstallUrlResponse,
)
from models.incident import GitHubInstallation
from routers.deps import OWNER_ONLY_RESPONSES, DbSession, OwnerId
from tools.github_app import (
    GitHubAppError,
    Installation,
    InvalidCodeError,
    exchange_code,
    get_installation,
    user_can_read_all,
)
from utils.signed_state import InstallState, InvalidStateError, create_state, read_state

logger = logging.getLogger(__name__)

router = APIRouter(tags=["github"])

START_AGAIN = "This link is no longer valid. Connect GitHub again."


def _back_to_frontend(**query: str) -> RedirectResponse:
    base_url = settings.frontend_base_url.rstrip("/")
    return RedirectResponse(
        f"{base_url}/integrations?{urlencode(query)}", status_code=302
    )


def _is_valid_state(state: str) -> bool:
    try:
        read_state(state, settings.github_state_secret)
    except InvalidStateError:
        return False
    return True


@router.get("/github/callback", response_class=RedirectResponse, status_code=302)
async def github_callback(
    code: str = "",
    installation_id: str = "",
    state: str = "",
    setup_action: str = "",
    error: str = "",
) -> RedirectResponse:
    """Pass GitHub's answer on to the frontend, where the user is signed in."""
    if not _is_valid_state(state):
        return _back_to_frontend(github="error", reason="invalid_state")
    if error:
        return _back_to_frontend(github="error", reason="cancelled")
    if setup_action == "request":
        return _back_to_frontend(github="error", reason="approval_required")
    if not code or not installation_id.isdecimal():
        return _back_to_frontend(github="error", reason="failed")

    # Browsers never send the part after "#" to a server, so no log contains it
    response = _back_to_frontend(github="confirm")
    fragment = urlencode(
        {"code": code, "installation_id": installation_id, "state": state}
    )
    response.headers["Location"] += f"#{fragment}"
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post(
    "/management/github/install-url",
    status_code=200,
    responses={
        **OWNER_ONLY_RESPONSES,
        503: {"description": "The GitHub App is not configured on this server"},
    },
)
async def create_install_url(request: Request, user_id: OwnerId) -> InstallUrlResponse:
    """Return the GitHub page where the owner chooses repositories."""
    if not settings.github_app_slug or not settings.github_state_secret:
        logger.error("GITHUB_APP_SLUG and GITHUB_STATE_SECRET must be set")
        raise HTTPException(status_code=503, detail="GitHub is not available yet")

    state = create_state(
        InstallState(request.state.organisation_id, user_id),
        settings.github_state_secret,
    )
    slug = quote(settings.github_app_slug, safe="")
    return InstallUrlResponse(
        url=f"https://github.com/apps/{slug}/installations/new?{urlencode({'state': state})}"
    )


def _check_started_by(state: str, organisation_id: str, user_id: str) -> None:
    """Refuse a state that is invalid or was issued to somebody else."""
    try:
        started = read_state(state, settings.github_state_secret)
    except InvalidStateError as exc:
        raise HTTPException(status_code=400, detail=START_AGAIN) from exc
    if started != InstallState(organisation_id, user_id):
        raise HTTPException(
            status_code=403, detail="Another user started this. Connect GitHub again."
        )


async def _verified_installation(code: str, installation_id: int) -> Installation:
    """Ask GitHub about the installation, after checking the user's access."""
    try:
        user_token = await exchange_code(code)
        if not await user_can_read_all(user_token, installation_id):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Your GitHub account cannot read every repository of this "
                    "installation. Ask an administrator of the account to connect it."
                ),
            )
        return await get_installation(installation_id)
    except InvalidCodeError as exc:
        raise HTTPException(status_code=400, detail=START_AGAIN) from exc
    except GitHubAppError as exc:
        logger.exception("Could not verify GitHub installation %s", installation_id)
        raise HTTPException(
            status_code=502, detail="GitHub did not answer as expected. Try again."
        ) from exc


async def _save(
    db: AsyncSession, organisation_id: uuid.UUID, installation: Installation
) -> GitHubInstallation | None:
    """Insert or refresh the row. Return None if another organisation uses it.

    One statement, so two organisations connecting at once cannot both win.
    """
    details = {
        "account_login": installation.account_login,
        "account_type": installation.account_type,
        "repository_selection": installation.repository_selection,
        "suspended_at": installation.suspended_at,
        "organisation_id": organisation_id,
    }
    result = await db.execute(
        insert(GitHubInstallation)
        .values(installation_id=installation.installation_id, **details)
        .on_conflict_do_update(
            index_elements=[GitHubInstallation.installation_id],
            set_={**details, "is_active": True, "created_at": func.now()},
            where=or_(
                GitHubInstallation.organisation_id == organisation_id,
                ~GitHubInstallation.is_active,
            ),
        )
        .returning(GitHubInstallation)
    )
    return result.scalar_one_or_none()


def _manage_url(installation: GitHubInstallation) -> str:
    path = f"settings/installations/{installation.installation_id}"
    if installation.account_type == "Organization":
        login = quote(installation.account_login, safe="")
        return f"https://github.com/organizations/{login}/{path}"
    return f"https://github.com/{path}"


def _to_response(installation: GitHubInstallation) -> InstallationResponse:
    return InstallationResponse(
        installation_id=installation.installation_id,
        account_login=installation.account_login,
        account_type=installation.account_type,
        repository_selection=installation.repository_selection,
        suspended=installation.suspended_at is not None,
        created_at=installation.created_at,
        manage_url=_manage_url(installation),
    )


@router.post(
    "/management/github/installations",
    status_code=201,
    responses={
        400: {"description": "The code or state is invalid or expired"},
        403: {"description": "Not the owner who started, or no access on GitHub"},
        409: {"description": "Another organisation already uses this installation"},
        502: {"description": "GitHub could not be reached"},
    },
)
async def connect_installation(
    request: Request, body: ConnectInstallationRequest, db: DbSession, user_id: OwnerId
) -> InstallationResponse:
    """Finish what the install URL started and save the installation."""
    organisation_id = request.state.organisation_id
    _check_started_by(body.state, organisation_id, user_id)
    verified = await _verified_installation(body.code, body.installation_id)

    installation = await _save(db, uuid.UUID(organisation_id), verified)
    if installation is None:
        raise HTTPException(
            status_code=409,
            detail="This GitHub account is already connected to another organisation",
        )

    logger.info(
        "GitHub installation %s connected to organisation %s",
        installation.installation_id, organisation_id,
    )
    return _to_response(installation)


@router.get("/management/github", status_code=200)
async def list_installations(
    request: Request, db: DbSession
) -> InstallationListResponse:
    """List the GitHub accounts connected to the organisation."""
    result = await db.execute(
        select(GitHubInstallation)
        .where(
            GitHubInstallation.organisation_id
            == uuid.UUID(request.state.organisation_id),
            GitHubInstallation.is_active,
        )
        .order_by(GitHubInstallation.account_login)
    )
    return InstallationListResponse(
        installations=[_to_response(row) for row in result.scalars()]
    )


@router.delete(
    "/management/github/installations/{installation_id}",
    status_code=200,
    responses={
        **OWNER_ONLY_RESPONSES,
        404: {"description": "Not connected to this organisation"},
    },
)
async def disconnect_installation(
    request: Request, installation_id: int, db: DbSession, _user_id: OwnerId
) -> DisconnectResponse:
    """Stop using an installation, and say where to uninstall it on GitHub."""
    result = await db.execute(
        select(GitHubInstallation).where(
            GitHubInstallation.installation_id == installation_id,
            GitHubInstallation.organisation_id
            == uuid.UUID(request.state.organisation_id),
            GitHubInstallation.is_active,
        )
    )
    installation = result.scalar_one_or_none()
    if installation is None:
        raise HTTPException(status_code=404, detail="GitHub installation not found")

    installation.is_active = False
    return DisconnectResponse(manage_url=_manage_url(installation))
