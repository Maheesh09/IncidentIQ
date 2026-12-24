from __future__ import annotations

import base64
import json

import pytest

from utils import signed_state
from utils.signed_state import InstallState, InvalidStateError, create_state, read_state

SECRET = "state-secret"
STATE = InstallState(organisation_id="org-1", user_id="user-1")


def test_a_state_can_be_read_back() -> None:
    assert read_state(create_state(STATE, SECRET), SECRET) == STATE


def test_two_states_for_the_same_user_differ() -> None:
    first = create_state(STATE, SECRET)
    second = create_state(STATE, SECRET)

    assert first != second


def test_changed_content_is_rejected() -> None:
    payload, signature = create_state(STATE, SECRET).split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload)) | {"org_id": "org-2"}
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()

    with pytest.raises(InvalidStateError):
        read_state(f"{forged}.{signature}", SECRET)


def test_expired_state_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(signed_state, "STATE_LIFETIME_SECONDS", -1)

    with pytest.raises(InvalidStateError):
        read_state(create_state(STATE, SECRET), SECRET)


@pytest.mark.parametrize("value", ["", ".", "abc", "a.b", "é.é"])
def test_garbage_is_rejected(value: str) -> None:
    with pytest.raises(InvalidStateError):
        read_state(value, SECRET)


@pytest.mark.parametrize("secret", [None, ""])
def test_nothing_is_accepted_without_a_secret(secret: str | None) -> None:
    with pytest.raises(InvalidStateError):
        read_state(create_state(STATE, ""), secret)
