"""Structured logging for request validation failures."""

from __future__ import annotations

import ipaddress
import json
import logging
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.responses import Response

logger = logging.getLogger(__name__)
REWORK_RISK_PATH = "/api/v1/models/rework-risk"


def classify_client_ip(ip: str | None) -> str:
    """Return a public-safe classification for a client IP."""
    if not ip:
        return "unknown"

    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"

    if parsed.is_loopback:
        return "loopback"
    if parsed.version == 6:
        return "ipv6"
    if parsed.is_private:
        return "ipv4_private"
    return "ipv4_public"


def redact_pydantic_errors(errors: list[dict]) -> list[dict]:
    """Strip value-bearing fields from Pydantic error payloads."""
    redacted: list[dict] = []
    for error in errors:
        clean_error = deepcopy(error)
        clean_error.pop("input", None)
        clean_error.pop("ctx", None)
        redacted.append(
            {
                "loc": clean_error.get("loc"),
                "type": clean_error.get("type"),
                "msg": clean_error.get("msg"),
            }
        )
    return redacted


def build_caller_fingerprint(request: Request) -> dict[str, str | None]:
    """Build safe caller context from request state and headers."""
    user_agent = (request.headers.get("user-agent") or "")[:200] or None
    state = request.state
    return {
        "user_id": getattr(state, "user_id", None),
        "api_key_id": getattr(state, "api_key_id", None),
        "user_agent": user_agent,
        "client_ip_class": classify_client_ip(request.client.host if request.client else None),
    }


def get_or_generate_request_id(request: Request) -> str:
    """Return an existing request id or assign a new one."""
    header_value = request.headers.get("X-Request-ID")
    if header_value:
        request_id = header_value[:128]
        request.state.request_id = request_id
        return request_id

    request_id = getattr(request.state, "request_id", None)
    if request_id:
        return request_id

    request_id = str(uuid4())
    request.state.request_id = request_id
    return request_id


def _summarize_validation_errors(errors: list[dict]) -> list[str]:
    summaries: list[str] = []
    for error in errors:
        location = ".".join(str(part) for part in error.get("loc") or ())
        error_type = error.get("type") or "unknown"
        summaries.append(f"{location}:{error_type}" if location else str(error_type))
    return summaries


def _log_validation_422(logger_: logging.Logger, payload: dict) -> None:
    """Emit validation details in both LogRecord extras and CloudWatch-visible text."""
    logger_.warning(json.dumps(payload, default=str, sort_keys=True), extra=payload)


def emit_rework_risk_rejection(
    request: Request, status: int, error_code: str, *, route_template: str | None = None
) -> str:
    """Log a Rework Risk refusal without including request values."""
    route_template = route_template or request.scope["route"].path
    request_id = get_or_generate_request_id(request)
    payload = {
        "event_type": "rework_risk_rejection",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "request_id": request_id,
        "route_template": route_template,
        "method": request.method,
        "http_status": status,
        "error_code": error_code,
        "caller_class": (
            "installation"
            if route_template.startswith(f"{REWORK_RISK_PATH}/installations")
            else "api_key"
        ),
    }
    logger.warning(json.dumps(payload, sort_keys=True), extra=payload)
    return request_id


def emit_model_serving_validation_422(
    logger_: logging.Logger,
    request_id: str,
    model_id: str,
    caller_context: dict | None,
    pydantic_errors: list[dict],
) -> None:
    """Emit a structured validation_422 record for model-serving schema errors."""
    validation_errors = redact_pydantic_errors(pydantic_errors)
    payload = {
        "event_type": "validation_422",
        "request_id": request_id,
        "endpoint": f"/api/v1/models/{model_id}/predict",
        "validation_errors": validation_errors,
        "validation_error_summary": _summarize_validation_errors(validation_errors),
        "caller_fingerprint": (caller_context or {}).get("caller_fingerprint"),
        "model_id": model_id,
    }
    _log_validation_422(logger_, payload)


async def validation_422_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> Response:
    """Log FastAPI request validation errors without exposing payload values."""
    route_template = getattr(request.scope.get("route"), "path", "")
    if route_template.startswith(f"{REWORK_RISK_PATH}/"):
        request_id = emit_rework_risk_rejection(request, 422, "request_validation_failed")
        response = await request_validation_exception_handler(request, exc)
        response.headers["X-Request-ID"] = request_id
        return response

    request_id = get_or_generate_request_id(request)
    validation_errors = redact_pydantic_errors(exc.errors())
    payload = {
        "event_type": "validation_422",
        "request_id": request_id,
        "endpoint": request.url.path,
        "method": request.method,
        "path_params": dict(request.path_params),
        "validation_errors": validation_errors,
        "validation_error_summary": _summarize_validation_errors(validation_errors),
        "caller_fingerprint": build_caller_fingerprint(request),
    }
    _log_validation_422(logger, payload)
    response = await request_validation_exception_handler(request, exc)
    response.headers["X-Request-ID"] = request_id
    return response
