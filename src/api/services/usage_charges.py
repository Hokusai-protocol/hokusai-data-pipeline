"""Client for the auth service's reserve/commit/release usage charges.

Models billed per scored subject (``charge_mode = reserve_then_commit``) are
not charged by the generic predict middleware. Their route reserves funds
before work starts, commits once a billable result exists and releases the
reservation otherwise::

    async with reserved_usage(
        client,
        request_id=request_id,
        model_id="rework-risk",
        api_key_id=request.state.api_key_id,
        subject_key=f"{repo}#{pr}@{head_sha}",
        repo_key=repo,
        pr_key=f"{repo}#{pr}",
    ) as usage:
        result = await score(...)
        if result.is_billable:
            usage.mark_billable(model_version=result.model_version)

Leaving the block without ``mark_billable`` (no score, abstention, an
exception) releases the reservation, so the customer is never charged for
work that produced nothing.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

RESERVE_THEN_COMMIT = "reserve_then_commit"
DEBIT_ON_REQUEST = "debit_on_request"
PROFILE_TTL_SECONDS = 60.0


class UsageChargeError(Exception):
    """The auth service refused or could not complete a charge operation."""

    def __init__(
        self,  # noqa: ANN101
        status_code: int | None,
        error: str,
        message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or error)
        self.status_code = status_code
        self.error = error
        self.message = message
        self.details = details or {}

    @property
    def retryable(self) -> bool:  # noqa: ANN101
        """Network failures and 5xx are worth retrying; refusals are not."""
        return self.status_code is None or self.status_code >= 500


class UsageChargeClient:
    """Thin async client for /api/v1/usage-charges on the auth service."""

    def __init__(
        self,  # noqa: ANN101
        base_url: str,
        token: str | None,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = (token or "").strip()
        self.timeout = timeout
        self._transport = transport

    @classmethod
    def from_env(cls, timeout: float = 5.0) -> UsageChargeClient:  # noqa: ANN102
        return cls(
            base_url=os.getenv("HOKUSAI_AUTH_SERVICE_URL", "https://auth.hokus.ai"),
            token=os.getenv("HOKUSAI_AUTH_INTERNAL_TOKEN"),
            timeout=timeout,
        )

    @property
    def configured(self) -> bool:  # noqa: ANN101
        return bool(self.token)

    async def _request(
        self,  # noqa: ANN101
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.configured:
            raise UsageChargeError(None, "usage_charge_client_not_configured")
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as client:
                response = await client.request(
                    method,
                    f"{self.base_url}/api/v1{path}",
                    json=json_body,
                    headers={"Authorization": f"Bearer {self.token}"},
                )
        except httpx.HTTPError as exc:
            raise UsageChargeError(None, "usage_charge_unreachable", str(exc)) from exc

        if 200 <= response.status_code < 300:
            return response.json()
        raise _error_from_response(response)

    async def get_profile(self, model_id: str) -> dict[str, Any]:  # noqa: ANN101
        return await self._request("GET", f"/usage-charges/profiles/{model_id}")

    async def authorize(
        self,  # noqa: ANN101
        *,
        model_id: str,
        idempotency_key: str,
        subject_key: str | None = None,
        api_key_id: str | None = None,
        github_installation_id: int | None = None,
        repo_key: str | None = None,
        pr_key: str | None = None,
        model_version: str | None = None,
        request_id: str | None = None,
        endpoint: str | None = None,
        expires_in_seconds: int | None = None,
    ) -> dict[str, Any]:
        body = {
            "model_id": model_id,
            "idempotency_key": idempotency_key,
            "subject_key": subject_key,
            "api_key_id": api_key_id,
            "github_installation_id": github_installation_id,
            "repo_key": repo_key,
            "pr_key": pr_key,
            "model_version": model_version,
            "request_id": request_id,
            "endpoint": endpoint,
            "expires_in_seconds": expires_in_seconds,
        }
        return await self._request(
            "POST",
            "/usage-charges/authorize",
            {k: v for k, v in body.items() if v is not None},
        )

    async def commit(
        self,  # noqa: ANN101
        charge_id: str,
        *,
        idempotency_key: str,
        model_version: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"idempotency_key": idempotency_key}
        if model_version is not None:
            body["model_version"] = model_version
        return await self._request("POST", f"/usage-charges/{charge_id}/commit", body)

    async def release(
        self,  # noqa: ANN101
        charge_id: str,
        *,
        idempotency_key: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"idempotency_key": idempotency_key}
        if reason is not None:
            body["reason"] = reason[:255]
        return await self._request("POST", f"/usage-charges/{charge_id}/release", body)

    async def link_sponsored_installation(
        self,  # noqa: ANN101
        installation_id: int,
        *,
        account_login: str | None = None,
    ) -> dict[str, Any]:
        """Enrol a GitHub App installation in Hokusai-sponsored usage. Idempotent."""
        body = {} if account_login is None else {"account_login": account_login}
        return await self._request("PUT", _sponsorship_path(installation_id), body)

    async def deactivate_sponsored_installation(
        self,  # noqa: ANN101
        installation_id: int,
    ) -> dict[str, Any]:
        """Stop sponsoring an installation. Only an auth admin can undo it."""
        return await self._request("DELETE", _sponsorship_path(installation_id))


def _sponsorship_path(installation_id: int) -> str:
    return f"/usage-charges/installations/{installation_id}/sponsorship"


def _error_from_response(response: httpx.Response) -> UsageChargeError:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, dict):
        return UsageChargeError(
            response.status_code,
            str(detail.get("error") or "usage_charge_error"),
            detail.get("message"),
            {k: v for k, v in detail.items() if k not in {"error", "message"}},
        )
    return UsageChargeError(
        response.status_code,
        "usage_charge_error",
        detail if isinstance(detail, str) else None,
    )


class BillingProfileCache:
    """Caches each model's charge mode for the predict middleware.

    ``charge_mode`` returns None when the mode is unknown (client not
    configured, auth service unreachable and nothing cached). Callers then
    fall back to the per-request debit, which the auth service refuses for
    reservation-billed models, so an unknown mode can never double charge.
    """

    def __init__(
        self,  # noqa: ANN101
        client: UsageChargeClient,
        ttl_seconds: float = PROFILE_TTL_SECONDS,
        clock: Any = time.monotonic,
    ) -> None:
        self.client = client
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._entries: dict[str, tuple[float, str]] = {}

    async def charge_mode(self, model_id: str) -> str | None:  # noqa: ANN101
        now = self._clock()
        cached = self._entries.get(model_id)
        if cached is not None and now - cached[0] < self.ttl_seconds:
            return cached[1]
        if not self.client.configured:
            return None
        try:
            profile = await self.client.get_profile(model_id)
        except UsageChargeError as exc:
            logger.warning(
                "billing profile lookup failed",
                extra={"model_id": model_id, "error": exc.error},
            )
            # A stale answer beats none: modes change rarely.
            return cached[1] if cached is not None else None
        mode = str(profile.get("charge_mode") or DEBIT_ON_REQUEST)
        self._entries[model_id] = (now, mode)
        return mode


@dataclass
class ReservedUsage:
    """One reservation held for the duration of a ``reserved_usage`` block."""

    charge: dict[str, Any]
    billable: bool = False
    model_version: str | None = None
    release_reason: str | None = None
    outcome: str | None = field(default=None, init=False)

    @property
    def owns_reservation(self) -> bool:  # noqa: ANN101
        """False when another request reserved or already charged the subject."""
        return self.outcome != "not_owner"

    @property
    def charge_id(self) -> str:  # noqa: ANN101
        return str(self.charge["id"])

    def mark_billable(self, model_version: str | None = None) -> None:  # noqa: ANN101
        self.billable = True
        if model_version is not None:
            self.model_version = model_version

    def mark_not_billable(self, reason: str) -> None:  # noqa: ANN101
        self.billable = False
        self.release_reason = reason


@asynccontextmanager
async def reserved_usage(
    client: UsageChargeClient,
    *,
    request_id: str,
    model_id: str,
    **authorize_kwargs: Any,
) -> AsyncIterator[ReservedUsage]:
    """Reserve before work, then commit if billable and release otherwise.

    Idempotency keys derive from ``request_id``, so a retried request reuses
    its reservation rather than buying another. ``UsageChargeError`` from
    authorize propagates before any work starts. A failed commit or release
    is logged and left to the auth service's expiry sweep, which frees the
    reservation without charging.
    """
    charge = await client.authorize(
        model_id=model_id,
        idempotency_key=f"{request_id}:authorize",
        request_id=request_id,
        **authorize_kwargs,
    )
    usage = ReservedUsage(charge=charge)
    if charge.get("status") != "reserved" or charge.get("deduplicated"):
        # Either the subject is already charged, or another request holds the
        # live reservation for it (the App and the API scoring the same head).
        # That request settles it; this one must not commit or release it.
        usage.outcome = "not_owner"
        yield usage
        return

    try:
        yield usage
    except BaseException:
        await _release(client, usage, request_id, "error")
        raise

    if usage.billable:
        try:
            await client.commit(
                usage.charge_id,
                idempotency_key=f"{request_id}:commit",
                model_version=usage.model_version,
            )
            usage.outcome = "committed"
        except UsageChargeError as exc:
            usage.outcome = "commit_failed"
            logger.error(
                "usage charge commit failed",
                extra={
                    "charge_id": usage.charge_id,
                    "model_id": model_id,
                    "error": exc.error,
                    "status_code": exc.status_code,
                },
            )
    else:
        await _release(client, usage, request_id, usage.release_reason or "not_billable")


async def _release(
    client: UsageChargeClient, usage: ReservedUsage, request_id: str, reason: str
) -> None:
    try:
        await client.release(
            usage.charge_id, idempotency_key=f"{request_id}:release", reason=reason
        )
        usage.outcome = "released"
    except UsageChargeError as exc:
        usage.outcome = "release_failed"
        logger.error(
            "usage charge release failed",
            extra={
                "charge_id": usage.charge_id,
                "error": exc.error,
                "status_code": exc.status_code,
            },
        )
