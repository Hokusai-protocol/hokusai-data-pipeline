"""Rework Risk on the model-serving surface (HOK-3643).

``POST /api/v1/models/rework-risk/predict`` takes the generic predict body::

    {"inputs": {"repo": "owner/name", "pr_number": 123, "expected_head_sha": "<40 hex>"},
     "options": {"model_version": "rework-risk/0.2.0"}}

and answers 200 with a result, or 202 with ``inference_log_id`` and a
``poll_url`` while the revision is scored. ``GET .../scores/{inference_log_id}``
returns the same body for the key that asked.

The route is mounted before the generic ``/{model_id}/predict`` so it wins for
this model id. With ``REWORK_RISK_ENABLED`` unset it answers as an unknown
model, which is the rollback switch.
"""

from __future__ import annotations

import os
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.api.services.rework_risk import (
    RETRY_AFTER_SECONDS,
    ReworkRiskError,
    get_rework_risk_service,
)
from src.arbiter.rework_live.scorer import MODEL_ID
from src.middleware.auth import require_auth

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


def _error(error: ReworkRiskError) -> JSONResponse:
    headers = {"Retry-After": "30"} if error.status in (503, 504) else None
    return JSONResponse(status_code=error.status, content=error.body(), headers=headers)


@router.post("/predict")
async def predict_rework_risk(
    payload: ReworkRiskRequest,
    auth: dict[str, Any] = Depends(require_auth),
) -> JSONResponse:
    """Score an open public PR, or report the score already under way."""
    if not enabled():
        return _disabled()
    api_key_id = auth.get("api_key_id")
    if not api_key_id:
        return _error(ReworkRiskError(401, "api_key_required", "Score with a Hokusai API key"))
    try:
        status, body = await get_rework_risk_service().request_score(
            payload.inputs,
            api_key_id=str(api_key_id),
            user_id=auth.get("user_id"),
            options=payload.options,
        )
    except ReworkRiskError as error:
        return _error(error)
    return _render(status, body)


@router.get("/scores/{inference_log_id}")
async def get_rework_risk_score(
    inference_log_id: UUID,
    auth: dict[str, Any] = Depends(require_auth),
) -> JSONResponse:
    """Return a score request made with the same key."""
    if not enabled():
        return _disabled()
    try:
        status, body = await get_rework_risk_service().read_request(
            inference_log_id, str(auth.get("api_key_id") or "")
        )
    except ReworkRiskError as error:
        return _error(error)
    return _render(status, body)
