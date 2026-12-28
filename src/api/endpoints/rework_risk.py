"""Rework Risk on the model-serving surface (HOK-3643).

``POST /api/v1/models/rework-risk/predict`` takes the generic predict body::

    {"inputs": {"repo": "owner/name", "pr_number": 123, "expected_head_sha": "<40 hex>"},
     "options": {"model_version": "rework-risk/0.3.0"}}

and answers 200 with a result, or 202 with ``inference_log_id`` and a
``poll_url`` while the revision is scored. ``GET .../scores/{inference_log_id}``
returns the same body for the key that asked.

``/installations/{installation_id}/scores`` is the same request made for a GitHub
App installation. Only the website calls it, with ``REWORK_RISK_SERVICE_TOKEN``.
For a private repo the body also names a consent the website recorded through
``/installations/{installation_id}/consents`` (HOK-3734)::

    {"inputs": {...}, "consent": {"id": "<consent_id>", "disclosure_version": "2026-12-18"}}

The route is mounted before the generic ``/{model_id}/predict`` so it wins for
this model id. With ``REWORK_RISK_ENABLED`` unset it answers as an unknown
model, which is the rollback switch.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from src.api.middleware.validation_logging import emit_rework_risk_rejection
from src.api.services.rework_risk import (
    RETRY_AFTER_SECONDS,
    Caller,
    ConsentClaim,
    ReworkRiskError,
    get_rework_risk_service,
)
from src.api.services.rework_training import TrainingError
from src.arbiter.rework_live.github import parse_repo
from src.arbiter.rework_live.scorer import MODEL_ID
from src.middleware.auth import REWORK_RISK_SERVICE_CALLER, require_auth

router = APIRouter(prefix=f"/api/v1/models/{MODEL_ID}", tags=["model-serving"])


def enabled() -> bool:
    """Return whether the route serves; unset means it answers as an unknown model."""
    return os.getenv("REWORK_RISK_ENABLED", "false").lower() == "true"


class ReworkRiskRequest(BaseModel):
    """The generic predict body."""

    inputs: dict[str, Any] = Field(..., description="repo, pr_number, optional expected_head_sha")
    options: dict[str, Any] = Field(default_factory=dict)


def _disabled() -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"detail": f"Model {MODEL_ID} not found"},
    )


def _render(status: int, body: dict[str, Any]) -> JSONResponse:
    headers = {"Retry-After": str(RETRY_AFTER_SECONDS)} if status == 202 else None
    return JSONResponse(status_code=status, content=body, headers=headers)


def _error(request: Request, error: ReworkRiskError) -> JSONResponse:
    emit_rework_risk_rejection(request, error.status, error.error)
    headers = {"Retry-After": "30"} if error.status in (503, 504) else None
    return JSONResponse(status_code=error.status, content=error.body(), headers=headers)


@router.post("/predict")
async def predict_rework_risk(
    request: Request,
    payload: ReworkRiskRequest,
    auth: dict[str, Any] = Depends(require_auth),
) -> JSONResponse:
    """Score an open public PR, or report the score already under way."""
    if not enabled():
        return _disabled()
    api_key_id = auth.get("api_key_id")
    if not api_key_id:
        return _error(
            request, ReworkRiskError(401, "api_key_required", "Score with a Hokusai API key")
        )
    try:
        status, body = await get_rework_risk_service().request_score(
            payload.inputs,
            caller=Caller(api_key_id=str(api_key_id), user_id=auth.get("user_id")),
            options=payload.options,
        )
    except ReworkRiskError as error:
        return _error(request, error)
    return _render(status, body)


@router.get("/scores/{inference_log_id}")
async def get_rework_risk_score(
    request: Request,
    inference_log_id: UUID,
    auth: dict[str, Any] = Depends(require_auth),
) -> JSONResponse:
    """Return a score request made with the same key."""
    if not enabled():
        return _disabled()
    try:
        status, body = await get_rework_risk_service().read_request(
            inference_log_id, Caller(api_key_id=str(auth.get("api_key_id") or ""))
        )
    except ReworkRiskError as error:
        return _error(request, error)
    return _render(status, body)


# ------------------------------------------------------------- GitHub installations


def require_installation_service(request: Request) -> None:
    """Refuse anything the middleware did not authenticate with the service token.

    An API key must never reach these routes: they act for any installation.
    """
    if getattr(request.state, "service_caller", None) != REWORK_RISK_SERVICE_CALLER:
        raise HTTPException(status_code=401, detail="Rework Risk service token required")


installations = APIRouter(
    prefix=f"/api/v1/models/{MODEL_ID}/installations/{{installation_id}}",
    tags=["model-serving"],
    dependencies=[Depends(require_installation_service)],
    include_in_schema=False,
)

InstallationId = Annotated[int, Path(gt=0, lt=2**63)]


class InstallationLink(BaseModel):
    """What the website knows about the installation. Who pays is not its choice."""

    model_config = ConfigDict(extra="forbid")

    account_login: str | None = Field(default=None, min_length=1, max_length=255)


@installations.put("")
async def enrol_installation(
    request: Request, installation_id: InstallationId, payload: InstallationLink
) -> JSONResponse:
    """Enrol an installation in Hokusai-sponsored scoring. Safe to repeat."""
    return await _set_sponsorship(request, installation_id, True, payload.account_login)


@installations.delete("")
async def withdraw_installation(request: Request, installation_id: InstallationId) -> JSONResponse:
    """Stop sponsoring an installation after an uninstall. Only an auth admin can undo it."""
    return await _set_sponsorship(request, installation_id, False)


async def _set_sponsorship(
    request: Request, installation_id: int, active: bool, account_login: str | None = None
) -> JSONResponse:
    # Works with scoring turned off, so an uninstall is never lost.
    try:
        body = await get_rework_risk_service().set_sponsorship(
            installation_id, active=active, account_login=account_login
        )
    except ReworkRiskError as error:
        return _error(request, error)
    return _render(200, body)


class ConsentReference(BaseModel):
    """The consent that allows a private read, and the disclosure version the admin saw."""

    model_config = ConfigDict(extra="forbid")

    id: UUID  # noqa: A003 - the field the website sends
    disclosure_version: str = Field(..., min_length=1, max_length=32)


class InstallationScoreRequest(ReworkRiskRequest):
    """The predict body, plus the consent for a private repo."""

    consent: ConsentReference | None = None


class ConsentRecord(BaseModel):
    """An admin's consent to scoring one private repo, as the website collected it."""

    model_config = ConfigDict(extra="forbid")

    repo: str = Field(..., min_length=3, max_length=140)
    disclosure_version: str = Field(..., min_length=1, max_length=32)
    consented_by: str = Field(..., min_length=1, max_length=255)
    consented_at: datetime | None = None


@installations.post("/consents")
async def record_consent(
    request: Request, installation_id: InstallationId, payload: ConsentRecord
) -> JSONResponse:
    """Record consent for one private repo. Works with scoring off."""
    try:
        body = await get_rework_risk_service().record_consent(
            installation_id,
            repo=payload.repo,
            disclosure_version=payload.disclosure_version,
            consented_by=payload.consented_by,
            consented_at=payload.consented_at,
        )
    except ReworkRiskError as error:
        return _error(request, error)
    return _render(201, body)


@installations.delete("/consents/{consent_id}")
async def withdraw_consent(
    request: Request, installation_id: InstallationId, consent_id: UUID
) -> JSONResponse:
    """Withdraw a consent. Safe to repeat, and works with scoring off, so it is never lost."""
    try:
        body = await get_rework_risk_service().withdraw_consent(installation_id, consent_id)
    except ReworkRiskError as error:
        return _error(request, error)
    return _render(200, body)


class TrainingGrantRecord(BaseModel):
    """An admin's agreement to train on one repo's PRs, as the website collected it."""

    model_config = ConfigDict(extra="forbid")

    repo: str = Field(..., min_length=3, max_length=140)
    terms_version: str = Field(..., min_length=1, max_length=32)
    granted_by: str = Field(..., min_length=1, max_length=255)
    granted_at: datetime | None = None


def _training_error(request: Request, error: TrainingError) -> JSONResponse:
    return _error(
        request, ReworkRiskError(error.status, error.code, error.message, **error.details)
    )


@installations.post("/training-grants")
async def record_training_grant(
    request: Request, installation_id: InstallationId, payload: TrainingGrantRecord
) -> JSONResponse:
    """Record a training grant for one repo (HOK-3646). Refused while training is off."""
    try:
        parse_repo(payload.repo)
    except ValueError:
        return _error(
            request, ReworkRiskError(422, "unsupported_input", "repo must be a GitHub owner/name")
        )
    try:
        body = await get_rework_risk_service().training.record_grant(
            installation_id,
            repo=payload.repo,
            terms_version=payload.terms_version,
            granted_by=payload.granted_by,
            granted_at=payload.granted_at,
        )
    except TrainingError as error:
        return _training_error(request, error)
    return _render(201, body)


@installations.delete("/training-grants/{grant_id}")
async def withdraw_training_grant(
    request: Request, installation_id: InstallationId, grant_id: UUID
) -> JSONResponse:
    """End a grant and delete the PRs no training run has used.

    Safe to repeat, and works with training and scoring off, so it is never lost.
    """
    try:
        body = await get_rework_risk_service().training.withdraw_grant(installation_id, grant_id)
    except TrainingError as error:
        return _training_error(request, error)
    return _render(200, body)


@installations.post("/scores")
async def score_for_installation(
    request: Request, installation_id: InstallationId, payload: InstallationScoreRequest
) -> JSONResponse:
    """Score an open PR for an installation; a private one needs ``consent``."""
    if not enabled():
        return _disabled()
    consent = (
        ConsentClaim(payload.consent.id, payload.consent.disclosure_version)
        if payload.consent
        else None
    )
    try:
        status, body = await get_rework_risk_service().request_score(
            payload.inputs,
            caller=Caller(github_installation_id=installation_id),
            options=payload.options,
            consent=consent,
        )
    except ReworkRiskError as error:
        return _error(request, error)
    return _render(status, body)


@installations.get("/scores/{inference_log_id}")
async def get_installation_score(
    request: Request, installation_id: InstallationId, inference_log_id: UUID
) -> JSONResponse:
    """Return a score request made for the same installation."""
    if not enabled():
        return _disabled()
    try:
        status, body = await get_rework_risk_service().read_request(
            inference_log_id, Caller(github_installation_id=installation_id)
        )
    except ReworkRiskError as error:
        return _error(request, error)
    return _render(status, body)
