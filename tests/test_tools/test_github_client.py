from __future__ import annotations

import pytest

from tools.github_client import Repository, parse_repository


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/auth-service",
        "https://github.com/acme/auth-service/",
        "https://github.com/acme/auth-service.git",
        "https://www.github.com/acme/auth-service",
    ],
)
def test_repository_urls_are_understood(url: str) -> None:
    assert parse_repository(url) == Repository("acme", "auth-service")


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme",
        "https://github.com/acme/..",
        "https://github.com/acme/.",
        "https://github.com/acme/repo/../../../user",
        "https://github.com/acme/repo?x=1",
        "https://github.com.evil.test/acme/repo",
        "https://evil.test/github.com/acme/repo",
        "https://gitlab.com/acme/repo",
    ],
)
def test_anything_else_is_refused(url: str) -> None:
    with pytest.raises(ValueError):
        parse_repository(url)
