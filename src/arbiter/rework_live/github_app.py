# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""Short-lived GitHub App installation tokens, each for one repository (HOK-3734).

A request made for an installation reads GitHub with a token for that
installation, limited to the one repo asked for. GitHub refuses to mint it
(404 or 422) when the repo is not in the installation, so one installation can
never read another's repo. Tokens are cached per installation, repo and
permission set until shortly before they expire.

Neither the key nor a token is ever logged.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from src.arbiter.rework_live.github import GitHubError, parse_repo

API_URL = "https://api.github.com"
APP_ID_VARIABLE = "REWORK_RISK_GITHUB_APP_ID"
PRIVATE_KEY_VARIABLE = "REWORK_RISK_GITHUB_APP_PRIVATE_KEY"
# Reads only. Contents is needed to clone a private repo, so it is asked for only then.
READ_PERMISSIONS = {"metadata": "read", "pull_requests": "read"}
CLONE_PERMISSIONS = {**READ_PERMISSIONS, "contents": "read"}
# Issues are read only to label a contributed PR's outcome (HOK-3646), never to score.
OUTCOME_PERMISSIONS = {**CLONE_PERMISSIONS, "issues": "read"}
# A token lives an hour. Keep one only while a whole score job still fits in what is left.
REUSE_MARGIN_SECONDS = 20 * 60


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@dataclass(frozen=True)
class _Cached:
    token: str
    expires_at: float


class GitHubAppTokens:
    """Mint installation tokens with the App's id and private key."""

    def __init__(
        self,
        app_id: str | None,
        private_key: str | None,
        *,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._app_id = (app_id or "").strip()
        self._key: rsa.RSAPrivateKey | None = None
        pem = (private_key or "").strip().replace("\\n", "\n")
        if self._app_id.isdigit() and pem.startswith("-----BEGIN"):
            try:
                loaded = serialization.load_pem_private_key(pem.encode(), password=None)
            except (ValueError, TypeError):
                loaded = None
            if isinstance(loaded, rsa.RSAPrivateKey):
                self._key = loaded
        self._timeout = timeout
        self._transport = transport
        self._clock = clock
        self._cache: dict[tuple[int, str, tuple[str, ...]], _Cached] = {}
        self._lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> GitHubAppTokens:
        """Read the App from the environment. A placeholder such as ``unset`` leaves it off."""
        return cls(os.getenv(APP_ID_VARIABLE), os.getenv(PRIVATE_KEY_VARIABLE))

    @property
    def configured(self) -> bool:
        return self._key is not None

    def _jwt(self) -> str:
        if self._key is None:
            raise GitHubError("github_app_unconfigured", retryable=False)
        now = int(self._clock())
        header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        # GitHub allows ten minutes; iat is backdated for clock drift.
        claims = _b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": self._app_id}).encode())
        signing_input = f"{header}.{claims}".encode()
        signature = self._key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{header}.{claims}.{_b64(signature)}"

    async def token(
        self, installation_id: int, repo: str, *, contents: bool = False, issues: bool = False
    ) -> str:
        """Return a token that reads only ``repo``, through ``installation_id``.

        ``issues`` also asks to read contents and issues.
        Raise ``repository_not_accessible`` when the installation does not have the repo.
        """
        if not self.configured:
            raise GitHubError("github_app_unconfigured", retryable=False)
        owner, name = parse_repo(repo)
        permissions = (
            OUTCOME_PERMISSIONS if issues else CLONE_PERMISSIONS if contents else READ_PERMISSIONS
        )
        key = (installation_id, f"{owner}/{name}".casefold(), tuple(permissions))
        async with self._lock:
            cached = self._cache.get(key)
            if cached and cached.expires_at - self._clock() > REUSE_MARGIN_SECONDS:
                return cached.token
            minted = await self._mint(installation_id, owner, name, permissions)
            self._cache[key] = minted
            return minted.token

    async def _mint(  # noqa: C901 - one branch per GitHub answer
        self, installation_id: int, owner: str, name: str, permissions: dict[str, str]
    ) -> _Cached:
        url = f"{API_URL}/app/installations/{installation_id}/access_tokens"
        body = {
            "repositories": [name],
            "permissions": permissions,
        }
        headers = {
            "Authorization": f"Bearer {self._jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "hokusai-rework-risk",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as error:
            raise GitHubError("github_timeout", retryable=True) from error
        except httpx.HTTPError as error:
            raise GitHubError("github_unavailable", retryable=True) from error
        status = response.status_code
        # 404: no such installation (or uninstalled). 422: the repo is not in it, or the
        # App lacks a permission asked for. Either way this installation cannot read it.
        if status in (404, 422):
            raise GitHubError("repository_not_accessible", retryable=False, status=status)
        if status == 401:
            raise GitHubError("github_app_rejected", retryable=False, status=status)
        if status in (403, 429):
            raise GitHubError("github_rate_limited", retryable=True, status=status)
        if status >= 500:
            raise GitHubError("github_unavailable", retryable=True, status=status)
        if status != 201:
            raise GitHubError("github_error", retryable=False, status=status)
        try:
            payload = response.json()
            token = payload["token"]
            expires = datetime.fromisoformat(payload["expires_at"].replace("Z", "+00:00"))
            repositories = payload.get("repositories") or []
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise GitHubError("github_error", retryable=False) from error
        # The token must cover this repo and nothing else.
        names = [r.get("full_name", "").casefold() for r in repositories if isinstance(r, dict)]
        if not isinstance(token, str) or not token or names != [f"{owner}/{name}".casefold()]:
            raise GitHubError("repository_not_accessible", retryable=False)
        return _Cached(token=token, expires_at=expires.timestamp())
