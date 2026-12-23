"""A small stand-in for api.github.com and github.com's OAuth endpoint."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

INSTALLATION_ID = 4242
GOOD_CODE = "good-code"


@dataclass
class FakeGitHub:
    """Answers like GitHub does. Tests change the fields to change the answers."""

    user_repositories: int | None = 3  # None: the user cannot see the installation
    app_repositories: int = 3
    installed: bool = True
    selected: set[str] = field(default_factory=lambda: {"auth-service"})
    token_lifetime: timedelta = timedelta(hours=1)
    account: dict = field(
        default_factory=lambda: {"login": "acme", "type": "Organization"}
    )
    requests: list[httpx.Request] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        if path == "/login/oauth/access_token":
            if f"code={GOOD_CODE}" in request.content.decode():
                return httpx.Response(200, json={"access_token": "ghu_user"})
            return httpx.Response(200, json={"error": "bad_verification_code"})

        if path == f"/user/installations/{INSTALLATION_ID}/repositories":
            assert request.headers["Authorization"] == "Bearer ghu_user"
            if self.user_repositories is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"total_count": self.user_repositories})

        if path == f"/app/installations/{INSTALLATION_ID}/access_tokens":
            return self._create_token(request)

        if path == "/installation/repositories":
            assert request.headers["Authorization"] == "Bearer ghs_installation"
            return httpx.Response(200, json={"total_count": self.app_repositories})

        if path == f"/app/installations/{INSTALLATION_ID}":
            return httpx.Response(
                200,
                json={
                    "id": INSTALLATION_ID,
                    "account": self.account,
                    "repository_selection": "selected",
                    "suspended_at": None,
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})

    def _create_token(self, request: httpx.Request) -> httpx.Response:
        if not self.installed:
            return httpx.Response(404, json={"message": "Not Found"})
        if not set(json.loads(request.content).get("repositories", [])) <= self.selected:
            return httpx.Response(422, json={"message": "Not accessible"})
        expires_at = datetime.now(timezone.utc) + self.token_lifetime
        return httpx.Response(
            201,
            json={"token": "ghs_installation", "expires_at": expires_at.isoformat()},
        )
