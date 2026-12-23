# utils/signed_state.py
"""The `state` value that travels through GitHub and back to us.

It says who started connecting GitHub, and for which organisation. The
signature stops anyone from changing it on the way.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass

STATE_LIFETIME_SECONDS = 600


class InvalidStateError(Exception):
    """The state was not issued by us, was changed, or is too old."""


@dataclass(frozen=True)
class InstallState:
    organisation_id: str
    user_id: str


def _sign(payload: str, secret: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def create_state(state: InstallState, secret: str) -> str:
    claims = {
        "org_id": state.organisation_id,
        "user_id": state.user_id,
        "exp": int(time.time()) + STATE_LIFETIME_SECONDS,
        "nonce": secrets.token_urlsafe(16),
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return f"{payload}.{_sign(payload, secret)}"


def read_state(value: str, secret: str | None) -> InstallState:
    """Check the signature and age of a state and return its content.

    Raises:
        InvalidStateError: If any check fails.
    """
    if not secret:
        raise InvalidStateError("No secret is configured")

    payload, _, signature = value.partition(".")
    if not hmac.compare_digest(_sign(payload, secret).encode(), signature.encode()):
        raise InvalidStateError("Signature does not match")

    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
        state = InstallState(claims["org_id"], claims["user_id"])
        expires_at = claims["exp"]
    except (binascii.Error, ValueError, KeyError, TypeError) as exc:
        raise InvalidStateError("Content is not readable") from exc

    if expires_at < time.time():
        raise InvalidStateError("Expired")
    return state
