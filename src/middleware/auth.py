"""API key authentication middleware using external auth service."""

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from hmac import compare_digest
from typing import Any, Optional
from uuid import uuid4

import boto3
import botocore.exceptions
import httpx
import redis
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from src.api.middleware.validation_logging import (
    REWORK_RISK_PATH,
    emit_rework_risk_rejection,
    get_or_generate_request_id,
)
from src.api.services.usage_charges import (
    RESERVE_THEN_COMMIT,
    BillingProfileCache,
    UsageChargeClient,
)
from src.api.utils.config import get_settings

try:
    import sentry_sdk
except ImportError:
    sentry_sdk = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_UPSTREAM_SCHEMA_ERROR_MARKERS = (
    "psycopg2.errors.UndefinedTable",
    "UndefinedTable",
    "psycopg2.ProgrammingError",
)
_LOG_RESPONSE_BODY_LIMIT = 2048
_DEBIT_REJECTED_HTTP_STATUS = 402
_DEBIT_UNAVAILABLE_HTTP_STATUS = 503
_DEBIT_ACCEPTED = "accepted"
_DEBIT_REJECTED = "rejected"
_DEBIT_ERROR = "error"
_CONTRIBUTION_INGESTION_PATH_RE = re.compile(r"^/api/v1/models/[^/]+/contributions/?$")
_BILLABLE_PREDICTION_PATH_RE = re.compile(r"^/api/v1/models/[^/]+/predict/?$")


@dataclass
class ValidationResult:
    """Result from API key validation."""

    is_valid: bool
    user_id: Optional[str] = None
    email: Optional[str] = None
    key_id: Optional[str] = None
    service_id: Optional[str] = None
    scopes: Optional[list[str]] = None
    roles: Optional[list[str]] = None
    is_admin: bool = False
    rate_limit_per_hour: Optional[int] = None
    error: Optional[str] = None
    has_sufficient_balance: bool = True
    balance: float = 0.0
    # Distinguishes *why* validation failed. "unavailable" means the auth
    # service could not be reached / errored (timeout, connection failure, 5xx),
    # which is a transient upstream problem and should surface as 503 (retryable),
    # NOT 401 (which implies the caller's credentials are bad). None for a
    # genuine invalid-credential rejection.
    error_type: Optional[str] = None


def _normalize_email(email: str) -> str:
    return email.strip().strip("\"'").lower()


def _split_env_list(value: str) -> list[str]:
    return [item.strip().strip("\"'") for item in value.split(",") if item.strip()]


def get_api_key_from_request(request: Request) -> Optional[str]:
    """Extract API key from request headers or query parameters."""
    # Check Authorization header (Bearer token)
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:]
    elif auth_header.startswith("ApiKey "):
        return auth_header[7:]

    # Check X-API-Key header
    x_api_key = request.headers.get("x-api-key")
    if x_api_key:
        return x_api_key

    # Check query parameter
    api_key = request.query_params.get("api_key")
    if api_key:
        return api_key

    return None


ARBITER_REPORTS_PATH = "/api/v1/arbiter/reports"
ARBITER_REPORT_PRS_PATH = f"{ARBITER_REPORTS_PATH}/prs"


def _require_arbiter_service_token(request: Request) -> JSONResponse | None:
    """Authenticate the dedicated read and ingest service callers before reading the body."""
    read_token = os.getenv("ARBITER_UPSTREAM_TOKEN", "").strip()
    if request.method == "PUT":
        expected = os.getenv("ARBITER_INGEST_TOKEN", "").strip()
        if expected == read_token:
            expected = ""
    else:
        expected = read_token
    if not expected:
        return JSONResponse(status_code=503, content={"detail": "Arbiter service not configured"})

    auth = request.headers.get("authorization", "")
    if not compare_digest(auth.encode(), f"Bearer {expected}".encode()):
        return JSONResponse(
            status_code=401,
            content={"detail": "Arbiter service token required"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return None


_REWORK_RISK_INSTALLATIONS_PATH = f"{REWORK_RISK_PATH}/installations"
_INSTALLATION_ROUTE_TEMPLATES = (
    (r"/[^/]+/consents/[^/]+", "/{installation_id}/consents/{consent_id}"),
    (r"/[^/]+/consents", "/{installation_id}/consents"),
    (r"/[^/]+/training-grants/[^/]+", "/{installation_id}/training-grants/{grant_id}"),
    (r"/[^/]+/training-grants", "/{installation_id}/training-grants"),
    (r"/[^/]+/scores/[^/]+", "/{installation_id}/scores/{inference_log_id}"),
    (r"/[^/]+/scores", "/{installation_id}/scores"),
    (r"/[^/]+", "/{installation_id}"),
)
REWORK_RISK_SERVICE_CALLER = "rework-risk-installations"


def _is_rework_risk_installation_request(request: Request) -> bool:
    path = request.url.path
    return path == _REWORK_RISK_INSTALLATIONS_PATH or path.startswith(
        f"{_REWORK_RISK_INSTALLATIONS_PATH}/"
    )


def _require_rework_risk_service_token(request: Request) -> JSONResponse | None:
    """Authenticate the website, the only caller that may act for an installation."""
    expected = os.getenv("REWORK_RISK_SERVICE_TOKEN", "").strip()
    if not expected:
        suffix = request.url.path.removeprefix(_REWORK_RISK_INSTALLATIONS_PATH).rstrip("/")
        template = next(
            (
                template
                for pattern, template in _INSTALLATION_ROUTE_TEMPLATES
                if re.fullmatch(pattern, suffix)
            ),
            "",
        )
        emit_rework_risk_rejection(
            request,
            503,
            "installation_auth_unconfigured",
            route_template=f"{_REWORK_RISK_INSTALLATIONS_PATH}{template}",
        )
        return JSONResponse(
            status_code=503, content={"detail": "Rework Risk installations are not configured"}
        )
    presented = request.headers.get("authorization", "")
    if not compare_digest(presented.encode(), f"Bearer {expected}".encode()):
        return JSONResponse(
            status_code=401,
            content={"detail": "Rework Risk service token required"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    request.state.service_caller = REWORK_RISK_SERVICE_CALLER
    return None


class APIKeyAuthMiddleware(BaseHTTPMiddleware):
    """Middleware for API key authentication using external auth service."""

    def __init__(  # noqa: ANN204
        self,  # noqa: ANN101
        app: ASGIApp,
        auth_service_url: Optional[str] = None,
        cache: Optional[redis.Redis] = None,
        excluded_paths: Optional[list[str]] = None,
        timeout: float = 5.0,
    ) -> None:
        """Initialize authentication middleware.

        Args:
        ----
            app: The ASGI application
            auth_service_url: URL of the external auth service
            cache: Optional Redis cache instance
            excluded_paths: List of paths that don't require authentication
            timeout: Timeout for auth service requests in seconds

        """
        super().__init__(app)

        # Get settings
        self.settings = get_settings()

        # Configure auth service URL
        self.auth_service_url = auth_service_url or os.getenv(
            "HOKUSAI_AUTH_SERVICE_URL", self.settings.auth_service_url
        )
        self.timeout = timeout or self.settings.auth_service_timeout

        # Initialize cache if not provided
        if cache is None:
            try:
                # Build Redis URL from components or use REDIS_URL directly
                redis_url = os.getenv("REDIS_URL")
                if not redis_url:
                    redis_host = os.getenv("REDIS_HOST", "localhost")
                    redis_port = os.getenv("REDIS_PORT", "6379")
                    redis_auth_token = os.getenv("REDIS_AUTH_TOKEN")

                    # Check if we need TLS (ElastiCache with encryption)
                    if redis_host.startswith("master.hokusai") or redis_host.endswith(
                        ".cache.amazonaws.com"
                    ):
                        # ElastiCache with transit encryption requires rediss://
                        if redis_auth_token:
                            redis_url = f"rediss://:{redis_auth_token}@{redis_host}:{redis_port}/0"
                        else:
                            # ElastiCache without auth but with TLS
                            redis_url = f"rediss://{redis_host}:{redis_port}/0"
                        logger.info(f"Using TLS connection to Redis at {redis_host}")
                    else:
                        # Local Redis without TLS
                        if redis_auth_token:
                            redis_url = f"redis://:{redis_auth_token}@{redis_host}:{redis_port}/0"
                        else:
                            redis_url = f"redis://{redis_host}:{redis_port}/0"

                # Only try to connect if not localhost (avoid hanging on local dev)
                if "localhost" not in redis_url and "127.0.0.1" not in redis_url:
                    self.cache = redis.from_url(
                        redis_url,
                        decode_responses=True,
                        socket_connect_timeout=2,  # 2 second connection timeout
                        socket_timeout=2,  # 2 second operation timeout
                        ssl_cert_reqs=None,  # Allow self-signed certs for ElastiCache
                    )
                    # Test connection with timeout
                    self.cache.ping()
                    logger.info("Redis cache connected for auth middleware")
                else:
                    logger.info("Skipping Redis connection for localhost")
                    self.cache = None
            except Exception as e:
                # Cache is optional - continue without it
                logger.warning(f"Redis cache not available: {e}")
                self.cache = None
        else:
            self.cache = cache

        # Paths that don't require authentication
        self.excluded_paths = excluded_paths or [
            "/health",
            "/ready",
            "/live",
            "/version",
            "/metrics",
            "/docs",
            "/openapi.json",
            "/redoc",
            "/favicon.ico",
            "/api/v1/dspy/health",
            "/api/health/mlflow",
        ]
        self._cloudwatch_disabled = False
        # Models billed per scored subject reserve and commit in their own
        # route; the generic per-request debit skips them.
        self.billing_profiles = BillingProfileCache(
            UsageChargeClient.from_env(timeout=self.timeout)
        )

    def _truncate_response_body(self, body: Optional[str]) -> str:  # noqa: ANN101
        """Keep logged upstream bodies bounded."""
        return (body or "")[:_LOG_RESPONSE_BODY_LIMIT]

    def _get_upstream_schema_error_marker(self, body: Optional[str]) -> Optional[str]:  # noqa: ANN101
        """Return the first matching schema-error marker from an upstream response body."""
        if not body:
            return None
        for marker in _UPSTREAM_SCHEMA_ERROR_MARKERS:
            if marker in body:
                return marker
        return None

    def _log_auth_service_schema_error(
        self: "APIKeyAuthMiddleware",
        *,
        status_code: int,
        endpoint: str,
        response_body: Optional[str],
        error_marker: str,
        key_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        model_id: Optional[str] = None,
        request_id: Optional[str] = None,
        outcome: Optional[str] = None,
        attempts: Optional[int] = None,
    ) -> None:
        """Emit structured attribution for deterministic upstream schema failures."""
        logger.warning(
            json.dumps(
                {
                    "event": "auth_service_schema_error",
                    "status_code": status_code,
                    "endpoint": endpoint,
                    "response_body": self._truncate_response_body(response_body),
                    "error_marker": error_marker,
                    "key_id": key_id,
                    "idempotency_key": idempotency_key,
                    "model_id": model_id,
                    "request_id": request_id,
                    "outcome": outcome,
                    "attempts": attempts,
                }
            )
        )

    async def validate_with_auth_service(
        self,  # noqa: ANN101
        api_key: str,
        client_ip: Optional[str] = None,
    ) -> ValidationResult:
        """Validate API key with external auth service.

        Args:
        ----
            api_key: The API key to validate
            client_ip: Optional client IP for IP-based restrictions

        Returns:
        -------
            ValidationResult with validation details

        """
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                # FIXED: Send API key in Authorization header, not JSON body
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

                # Only send service_id and client_ip in body
                body = {
                    "service_id": self.settings.auth_service_id  # Configurable service ID
                }
                if client_ip:
                    body["client_ip"] = client_ip

                response = await client.post(
                    f"{self.auth_service_url}/api/v1/keys/validate", headers=headers, json=body
                )

                if response.status_code == 200:
                    data = response.json()
                    if not isinstance(data, dict):
                        logger.warning(
                            json.dumps(
                                {
                                    "event": "auth_service_non_dict_response",
                                    "endpoint": "/api/v1/keys/validate",
                                    "observed_type": type(data).__name__,
                                }
                            )
                        )
                        return ValidationResult(
                            is_valid=False, error="Authentication service error"
                        )
                    user_data = data.get("user") if isinstance(data.get("user"), dict) else {}
                    return ValidationResult(
                        is_valid=True,
                        user_id=data.get("user_id") or user_data.get("id"),
                        email=data.get("email") or user_data.get("email"),
                        key_id=data.get("key_id"),
                        service_id=data.get("service_id"),
                        scopes=data.get("scopes", []),
                        roles=data.get("roles") or user_data.get("roles") or [],
                        is_admin=bool(data.get("is_admin") or user_data.get("is_admin")),
                        rate_limit_per_hour=data.get("rate_limit_per_hour", 1000),
                        has_sufficient_balance=data.get("has_sufficient_balance", True),
                        balance=data.get("balance", 0.0),
                    )
                elif response.status_code == 401:
                    return ValidationResult(is_valid=False, error="Invalid or expired API key")
                elif response.status_code == 429:
                    return ValidationResult(
                        is_valid=False,
                        error="Rate limit exceeded",
                        error_type="rate_limited",
                    )
                else:
                    if response.status_code >= 500:
                        error_marker = self._get_upstream_schema_error_marker(response.text)
                        if error_marker:
                            self._log_auth_service_schema_error(
                                status_code=response.status_code,
                                endpoint="/api/v1/keys/validate",
                                response_body=response.text,
                                error_marker=error_marker,
                            )
                    logger.error(f"Auth service returned {response.status_code}")
                    return ValidationResult(
                        is_valid=False,
                        error="Authentication service error",
                        error_type="unavailable",
                    )

        except httpx.TimeoutException:
            logger.error("Auth service request timed out")
            return ValidationResult(
                is_valid=False,
                error="Authentication service timeout",
                error_type="unavailable",
            )
        except Exception as e:
            logger.error(f"Auth service error: {str(e)}")
            return ValidationResult(
                is_valid=False,
                error="Authentication service unavailable",
                error_type="unavailable",
            )

    def is_mlflow_write_operation(self, request: Request) -> bool:  # noqa: ANN101
        """Check if the request is for an MLflow write operation.

        Args:
        ----
            request: The incoming request

        Returns:
        -------
            True if this is a write operation requiring write permissions

        """
        path = request.url.path.lower()
        method = request.method.upper()

        # MLflow write operation patterns
        write_patterns = [
            # Run operations
            "/mlflow/runs/create",
            "/mlflow/runs/update",
            "/mlflow/runs/delete",
            "/mlflow/runs/restore",
            "/mlflow/runs/log-metric",
            "/mlflow/runs/log-parameter",
            "/mlflow/runs/log-batch",
            "/mlflow/runs/set-tag",
            "/mlflow/runs/delete-tag",
            # Experiment operations
            "/mlflow/experiments/create",
            "/mlflow/experiments/update",
            "/mlflow/experiments/delete",
            "/mlflow/experiments/restore",
            "/mlflow/experiments/set-experiment-tag",
            # Model registry operations
            "/mlflow/registered-models/create",
            "/mlflow/registered-models/update",
            "/mlflow/registered-models/delete",
            "/mlflow/registered-models/rename",
            "/mlflow/registered-models/set-tag",
            "/mlflow/registered-models/delete-tag",
            # Model version operations
            "/mlflow/model-versions/create",
            "/mlflow/model-versions/update",
            "/mlflow/model-versions/delete",
            "/mlflow/model-versions/set-tag",
            "/mlflow/model-versions/delete-tag",
            "/mlflow/model-versions/transition-stage",
            # Artifact operations
            "/mlflow-artifacts/",
        ]

        # Check if path contains any write pattern
        for pattern in write_patterns:
            if pattern in path:
                return True

        # Also check HTTP method for certain endpoints
        # POST, PUT, PATCH, DELETE are generally write operations for MLflow
        if method in ["POST", "PUT", "PATCH", "DELETE"]:
            # Check if this is an MLflow endpoint
            if "/mlflow/" in path or "/api/mlflow/" in path:
                # Exclude read operations that use POST
                read_post_patterns = [
                    "/search",
                    "/get",
                    "/list",
                    "/download",
                    "/get-by-name",
                ]
                # If it's a POST to a read endpoint, it's not a write operation
                for read_pattern in read_post_patterns:
                    if read_pattern in path:
                        return False
                # Otherwise, POST/PUT/PATCH/DELETE to MLflow is a write operation
                return True

        return False

    def check_scope_for_write_operation(
        self,  # noqa: ANN101
        scopes: Optional[list[str]],
    ) -> bool:
        """Check if the provided scopes include write permissions.

        Args:
        ----
            scopes: List of permission scopes

        Returns:
        -------
            True if write permission is present

        """
        if not scopes:
            return False

        # List of scopes that grant write permission
        write_scopes = [
            "model:write",
            "mlflow:write",
            "mlflow:access",  # Full access scope
            "admin",
            "mlflow:admin",
            "write",
            "full_access",
        ]

        # Check if any write scope is present
        for scope in scopes:
            if scope in write_scopes:
                return True

        return False

    def _is_mlflow_registry_request(self, request: Request) -> bool:  # noqa: ANN101
        """Return True for any request that reaches the MLflow registry proxy."""
        path = request.url.path.lower()
        registry_prefixes = (
            "/mlflow",
            "/api/mlflow",
            "/api/2.0/mlflow",
            "/api/2.0/preview/mlflow",
            "/api/2.0/mlflow-artifacts",
            "/ajax-api/2.0/mlflow",
            "/ajax-api/2.0/mlflow-artifacts",
        )
        return path.startswith(registry_prefixes)

    def _configured_registry_admin_emails(self) -> list[str]:  # noqa: ANN101
        """Return admin emails configured for registry access.

        Mirrors the site admin pattern: prefer registry-specific config, then
        reuse the blog admin allow-list, then the historical single admin email.
        """
        configured = (
            os.getenv("REGISTRY_ADMIN_USER_EMAILS")
            or os.getenv("REGISTRY_ADMIN_USER_EMAIL")
            or os.getenv("ADMIN_BLOG_USER_EMAILS")
            or os.getenv("ADMIN_BLOG_USER_EMAIL")
            or "me@timogilvie.com"
        )
        emails = [_normalize_email(email) for email in _split_env_list(configured)]
        return emails or ["me@timogilvie.com"]

    def _configured_registry_admin_scopes(self) -> set[str]:  # noqa: ANN101
        configured = os.getenv(
            "REGISTRY_ADMIN_SCOPES",
            "admin,mlflow:admin,registry:admin,model-registry:admin",
        )
        return set(_split_env_list(configured))

    def _is_registry_admin(self, validation_result: ValidationResult) -> bool:  # noqa: ANN101
        """Return True when the validated principal can administer the registry."""
        if validation_result.is_admin:
            return True

        email = _normalize_email(validation_result.email or "")
        if email and email in self._configured_registry_admin_emails():
            return True

        admin_scopes = self._configured_registry_admin_scopes()
        scopes = set(validation_result.scopes or [])
        roles = set(validation_result.roles or [])
        return bool((scopes | roles) & admin_scopes)

    def _registry_admin_denied_response(
        self,  # noqa: ANN101
        validation_result: ValidationResult,
        request: Request,
    ) -> JSONResponse:
        logger.warning(
            "Registry admin access denied: "
            f"user_id={validation_result.user_id}, "
            f"key_id={validation_result.key_id}, "
            f"path={request.url.path}, method={request.method}, "
            f"scopes={validation_result.scopes}, roles={validation_result.roles}"
        )
        return JSONResponse(
            status_code=403,
            content={
                "detail": "Admin access required for the model registry",
                "error": "REGISTRY_ADMIN_REQUIRED",
            },
        )

    def _is_contribution_ingestion_request(self, request: Request) -> bool:  # noqa: ANN101
        """Return True for POST /api/v1/models/{model_id}/contributions requests.

        These are free data-submission routes that must not trigger a usage debit.
        Authentication and request-state population still happen before this check.
        """
        return (
            request.method.upper() == "POST"
            and _CONTRIBUTION_INGESTION_PATH_RE.fullmatch(request.url.path) is not None
        )

    def _is_billable_prediction_request(self, request: Request) -> bool:  # noqa: ANN101
        """Return True for billable POST model prediction requests."""
        return (
            request.method.upper() == "POST"
            and _BILLABLE_PREDICTION_PATH_RE.fullmatch(request.url.path) is not None
        )

    def _usage_debit_unavailable_response(self, request_id: str) -> JSONResponse:  # noqa: ANN101
        """Return a retryable response without exposing auth-service details."""
        return JSONResponse(
            status_code=_DEBIT_UNAVAILABLE_HTTP_STATUS,
            content={
                "error": "usage_debit_unavailable",
                "detail": "Unable to confirm usage debit. Please retry.",
            },
            headers={"Retry-After": "1", "X-Request-ID": request_id},
        )

    def _is_internal_request(self, client_ip: str) -> bool:  # noqa: ANN101
        """Detect if request is from internal service.

        Internal requests are identified by private IP ranges used by ECS services.

        Args:
        ----
            client_ip: Client IP address

        Returns:
        -------
            True if request is from internal ECS service

        """
        if not client_ip:
            return False

        # Internal requests come from ECS private subnet (10.0.0.0/8)
        if client_ip.startswith("10."):
            return True

        return False

    def _verify_mtls_certificate(self, request: Request) -> bool:  # noqa: ANN101
        """Verify mTLS client certificate from request.

        Checks if a valid client certificate was presented and verified
        during the TLS handshake.

        Args:
        ----
            request: The incoming request

        Returns:
        -------
            True if valid mTLS certificate is present

        """
        # Check if request has state attribute
        if not hasattr(request, "state"):
            return False

        # Check if peer certificate was verified by TLS layer
        # This would be set by the ASGI server (uvicorn/gunicorn)
        if hasattr(request.state, "peer_cert_verified"):
            return bool(request.state.peer_cert_verified)

        # Default to False if certificate verification info not available
        return False

    async def dispatch(  # noqa: C901, ANN201
        self,  # noqa: ANN101
        request: Request,
        call_next,  # noqa: ANN001
    ):
        """Process the request and validate API key."""
        # Allow CORS preflight requests to pass through without authentication
        # OPTIONS requests are used by browsers to check CORS headers before the actual request
        if request.method == "OPTIONS":
            response = await call_next(request)
            return response

        if (request.url.path, request.method) in {
            (ARBITER_REPORTS_PATH, "POST"),
            (ARBITER_REPORTS_PATH, "PUT"),
            (ARBITER_REPORT_PRS_PATH, "POST"),
        }:
            unauthorized = _require_arbiter_service_token(request)
            if unauthorized is not None:
                return unauthorized
            return await call_next(request)

        if _is_rework_risk_installation_request(request):
            unauthorized = _require_rework_risk_service_token(request)
            if unauthorized is not None:
                return unauthorized
            return await call_next(request)

        # Check if path is excluded
        if any(request.url.path.startswith(path) for path in self.excluded_paths):
            response = await call_next(request)
            return response

        # Extract client IP for internal request detection
        client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if not client_ip:
            client_ip = request.client.host if request.client else None

        # NEW: Check if this is an internal mTLS request
        if self._is_internal_request(client_ip):
            if self._verify_mtls_certificate(request):
                # Trust mTLS, bypass external auth service
                request.state.user_id = "internal_service"
                request.state.api_key_id = "mtls_cert"
                request.state.service_id = "hokusai_internal"
                request.state.scopes = ["mlflow:write", "mlflow:read"]
                request.state.rate_limit_per_hour = None  # No rate limit for internal

                logger.debug("Internal mTLS request authenticated")
                response = await call_next(request)
                return response
            else:
                logger.warning(f"Internal request from {client_ip} without valid mTLS certificate")
                # Fall through to API key auth

        # EXISTING: Extract API key for external authentication
        api_key = get_api_key_from_request(request)

        if not api_key:
            return JSONResponse(status_code=401, content={"detail": "API key required"})

        # Check cache first (client_ip already extracted above)
        validation_result = None
        cache_key = f"api_key:validation:{api_key}"

        if self.cache:
            try:
                cached_data = self.cache.get(cache_key)
                if cached_data:
                    cached_result = json.loads(cached_data)
                    validation_result = ValidationResult(**cached_result)
                    logger.debug(f"Using cached validation for key {api_key[:8]}...")
            except Exception as e:
                logger.warning(f"Cache read error: {e}")

        # Validate with auth service if not cached
        if validation_result is None:
            validation_result = await self.validate_with_auth_service(api_key, client_ip)

            # Cache successful validation for 60 seconds
            if self.cache and validation_result.is_valid:
                try:
                    cache_data = {
                        "is_valid": validation_result.is_valid,
                        "user_id": validation_result.user_id,
                        "email": validation_result.email,
                        "key_id": validation_result.key_id,
                        "service_id": validation_result.service_id,
                        "scopes": validation_result.scopes,
                        "roles": validation_result.roles,
                        "is_admin": validation_result.is_admin,
                        "rate_limit_per_hour": validation_result.rate_limit_per_hour,
                        "has_sufficient_balance": validation_result.has_sufficient_balance,
                        "balance": validation_result.balance,
                    }
                    self.cache.setex(
                        cache_key,
                        60,  # 60 second TTL
                        json.dumps(cache_data),
                    )
                except Exception as e:
                    logger.warning(f"Cache write error: {e}")

        # Check validation result
        if not validation_result.is_valid:
            # A transient upstream failure (timeout / connection error / auth 5xx)
            # is NOT an authentication failure — surface it as a retryable 503 so
            # callers don't treat a blip as bad credentials.
            if validation_result.error_type == "unavailable":
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": validation_result.error or "Authentication service unavailable"
                    },
                    headers={"Retry-After": "1"},
                )
            # Auth service signalled the caller is rate limited -> surface a real
            # 429 so clients back off, rather than a misleading 401.
            if validation_result.error_type == "rate_limited":
                return JSONResponse(
                    status_code=429,
                    content={"detail": validation_result.error or "Rate limit exceeded"},
                    headers={"Retry-After": "60"},
                )
            return JSONResponse(
                status_code=401, content={"detail": validation_result.error or "Invalid API key"}
            )

        is_registry_request = self._is_mlflow_registry_request(request)
        if is_registry_request and not self._is_registry_admin(validation_result):
            return self._registry_admin_denied_response(validation_result, request)

        # Check balance. Registry administration is not a billable inference path.
        if not is_registry_request and not validation_result.has_sufficient_balance:
            return JSONResponse(status_code=402, content={"detail": "Insufficient balance"})

        # Check authorization for write operations
        if not is_registry_request and self.is_mlflow_write_operation(request):
            if not self.check_scope_for_write_operation(validation_result.scopes):
                logger.warning(
                    f"Authorization denied: user_id={validation_result.user_id}, "
                    f"key_id={validation_result.key_id}, "
                    f"path={request.url.path}, method={request.method}, "
                    f"scopes={validation_result.scopes}"
                )
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "Insufficient permissions for this operation",
                        "error": "FORBIDDEN",
                        "message": (
                            "This operation requires write permissions. "
                            f"Your API key has scopes: {validation_result.scopes or []}. "
                            "Required: 'model:write' or 'mlflow:write'"
                        ),
                        "required_scope": "model:write or mlflow:write",
                        "current_scopes": validation_result.scopes or [],
                    },
                )
            else:
                logger.info(
                    "Authorization granted for write operation: "
                    f"user_id={validation_result.user_id}, "
                    f"path={request.url.path}, method={request.method}"
                )

        # Set request state for downstream use
        request.state.user_id = validation_result.user_id
        request.state.user_email = validation_result.email
        request.state.api_key_id = validation_result.key_id
        request.state.service_id = validation_result.service_id
        request.state.scopes = validation_result.scopes
        request.state.roles = validation_result.roles
        request.state.is_admin = validation_result.is_admin
        request.state.rate_limit_per_hour = validation_result.rate_limit_per_hour

        # Contribution ingestion is free — skip debit and forward directly to handler.
        if self._is_contribution_ingestion_request(request):
            logger.debug(
                "contribution ingestion bypass: skipping debit",
                extra={
                    "path": request.url.path,
                    "method": request.method,
                    "key_id": validation_result.key_id,
                },
            )
            return await call_next(request)

        # Debit usage before the model handler runs. Billable predictions must never
        # reach the handler without both a debit identity and a confirmed 2xx outcome.
        if (
            not is_registry_request
            and self._is_billable_prediction_request(request)
            and not validation_result.key_id
        ):
            request_id = get_or_generate_request_id(request)
            logger.error(
                json.dumps(
                    {
                        "event": "usage_debit_outcome",
                        "outcome": _DEBIT_ERROR,
                        "failure_type": "missing_key_id",
                        "status_code": None,
                        "key_id": None,
                        "model_id": self._extract_model_id(request.url.path),
                        "endpoint": request.url.path,
                        "idempotency_key": None,
                        "request_id": request_id,
                        "attempts": 0,
                    }
                )
            )
            return self._usage_debit_unavailable_response(request_id)

        if validation_result.key_id and not is_registry_request:
            model_id = self._extract_model_id(request.url.path)
            request_id = get_or_generate_request_id(request)
            if await self._is_reservation_billed(model_id):
                request.state.usage_charge_mode = RESERVE_THEN_COMMIT
                logger.debug(
                    "reservation-billed model: skipping per-request debit",
                    extra={"model_id": model_id, "request_id": request_id},
                )
                return await call_next(request)
            idempotency_key = await self._debit_idempotency_key(
                request, validation_result.key_id, model_id, request_id
            )
            try:
                debit_outcome = await self._debit_usage(
                    validation_result.key_id,
                    model_id,
                    request.url.path,
                    0,
                    0,
                    request_id=request_id,
                    account_id=validation_result.user_id,
                    request_state=request.state,
                    idempotency_key=idempotency_key,
                )
            except Exception as exc:
                # Keep coroutine-boundary and other unexpected debit failures client-safe,
                # but never turn them into unbilled downstream work.
                logger.exception(
                    json.dumps(
                        {
                            "event": "usage_debit_outcome",
                            "outcome": _DEBIT_ERROR,
                            "failure_type": "unexpected_exception",
                            "exception_type": type(exc).__name__,
                            "status_code": None,
                            "key_id": validation_result.key_id,
                            "model_id": model_id,
                            "endpoint": request.url.path,
                            "idempotency_key": idempotency_key,
                            "request_id": request_id,
                            "attempts": 1,
                        }
                    )
                )
                return self._usage_debit_unavailable_response(request_id)
            if debit_outcome == _DEBIT_REJECTED:
                return JSONResponse(
                    status_code=_DEBIT_REJECTED_HTTP_STATUS,
                    content={
                        "error": "usage_debit_rejected",
                        "reason": getattr(request.state, "_debit_reject_reason", None),
                        "reason_code": getattr(request.state, "_debit_reject_reason_code", None),
                    },
                    headers={"X-Request-ID": request_id},
                )
            if debit_outcome != _DEBIT_ACCEPTED:
                return self._usage_debit_unavailable_response(request_id)

        # Process request
        response = await call_next(request)

        return response

    async def _is_reservation_billed(self, model_id: Optional[str]) -> bool:  # noqa: ANN101
        """Return True when the model reserves and commits through usage charges.

        An unknown mode falls back to the per-request debit. The auth service
        refuses that debit for reservation-billed models, so the fallback
        fails closed instead of charging twice.
        """
        if not model_id:
            return False
        try:
            mode = await self.billing_profiles.charge_mode(model_id)
        except Exception:  # noqa: BLE001 - billing lookups must never 500
            logger.warning("billing profile lookup raised", exc_info=True)
            return False
        return mode == RESERVE_THEN_COMMIT

    async def _debit_idempotency_key(  # noqa: ANN101
        self,  # noqa: ANN101
        request: Request,
        key_id: str,
        model_id: Optional[str],
        request_id: str,
    ) -> str:
        """Build the debit idempotency key so a retried request is charged once.

        A client that sends ``Idempotency-Key`` (or ``X-Request-ID``) and
        retries gets the same key. The key also hashes the request body, so
        reusing one id for different inputs does not buy free predictions.
        Without a client id, the generated request id makes every attempt
        a distinct charge, as before.
        """
        client_key = request.headers.get("idempotency-key") or request.headers.get("x-request-id")
        if not client_key:
            return f"{key_id}-{request_id}"

        body = await request.body()

        # Starlette 0.27's BaseHTTPMiddleware does not replay a body read here
        # to the route, so hand the route a receive that returns it.
        async def _replay_body() -> dict[str, Any]:
            return {"type": "http.request", "body": body, "more_body": False}

        request._receive = _replay_body
        digest = hashlib.sha256()
        for part in (client_key[:255].encode(), (model_id or "").encode(), body):
            digest.update(len(part).to_bytes(8, "big"))
            digest.update(part)
        return f"{key_id}-r-{digest.hexdigest()[:48]}"

    def _extract_model_id(self, path: str) -> Optional[str]:  # noqa: ANN101
        """Extract model ID from the request URL path.

        Args:
        ----
            path: The request URL path

        Returns:
        -------
            The model ID if found, None otherwise

        """
        match = re.search(r"/api/v1/models/([^/]+)", path)
        return match.group(1) if match else None

    def _emit_usage_debit_rejected_metric(  # noqa: ANN101
        self,  # noqa: ANN101
        model_id: Optional[str],
        rejection_reason: str,
    ) -> None:
        """Emit UsageDebitRejected metric to CloudWatch without affecting requests."""
        if self._cloudwatch_disabled:
            return

        try:
            region = os.getenv("AWS_REGION", "us-east-1")
            client = boto3.client("cloudwatch", region_name=region)
            client.put_metric_data(
                Namespace="Hokusai/API",
                MetricData=[
                    {
                        "MetricName": "UsageDebitRejected",
                        "Dimensions": [
                            {"Name": "RejectionReason", "Value": rejection_reason},
                            {"Name": "ModelId", "Value": model_id or "unknown"},
                        ],
                        "Value": 1.0,
                        "Unit": "Count",
                    }
                ],
            )
        except (
            botocore.exceptions.NoCredentialsError,
            botocore.exceptions.PartialCredentialsError,
        ):
            self._cloudwatch_disabled = True
            is_deployed = bool(os.getenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI")) or os.getenv(
                "ENVIRONMENT", ""
            ).lower() in ("development", "staging", "production")
            if is_deployed:
                logger.warning(
                    "UsageDebitRejected metric: AWS credentials unavailable; "
                    "check ECS task IAM role for cloudwatch:PutMetricData"
                )
            else:
                logger.debug("UsageDebitRejected metric: no AWS credentials (local/test env)")
        except botocore.exceptions.ClientError as exc:
            error_code = exc.response["Error"]["Code"]
            logger.warning(f"UsageDebitRejected metric: CloudWatch error {error_code}: {exc}")
        except Exception as exc:
            logger.warning(f"UsageDebitRejected metric: unexpected error: {exc}")

    async def _debit_usage(  # noqa: C901
        self,  # noqa: ANN101
        key_id: str,
        model_id: Optional[str],
        endpoint: str,
        response_time_ms: int,
        status_code: int,
        max_retries: int = 1,
        request_id: Optional[str] = None,
        account_id: Optional[str] = None,
        request_state: Any = None,
        idempotency_key: Optional[str] = None,
    ) -> str:
        """Debit usage to auth service with retry logic.

        Args:
        ----
            key_id: The API key ID
            model_id: The model ID from the request path
            endpoint: The request endpoint path
            response_time_ms: Response time in milliseconds
            status_code: HTTP status code of the response
            max_retries: Maximum number of retry attempts
            request_id: Request identifier for logging
            account_id: Account/user identifier for logging
            request_state: Request state object to store rejection details for the response
            idempotency_key: Stable key supplied by dispatch for request correlation

        """
        idempotency_key = idempotency_key or f"{key_id}-{uuid4()}"
        payload = {
            "model_id": model_id,
            "endpoint": endpoint,
            "response_time_ms": response_time_ms,
            "status_code": status_code,
            "service_id": self.settings.auth_service_id,
            "idempotency_key": idempotency_key,
            "compute_ms": response_time_ms,
            "predictions_count": 1,
        }

        for attempt in range(max_retries):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(
                        f"{self.auth_service_url}/api/v1/usage/{key_id}/debit",
                        json=payload,
                    )
                    if 200 <= response.status_code < 300:
                        logger.info(
                            json.dumps(
                                {
                                    "event": "usage_debit_outcome",
                                    "outcome": _DEBIT_ACCEPTED,
                                    "status_code": response.status_code,
                                    "key_id": key_id,
                                    "model_id": model_id,
                                    "endpoint": endpoint,
                                    "idempotency_key": idempotency_key,
                                    "request_id": request_id,
                                    "attempts": attempt + 1,
                                }
                            )
                        )
                        return _DEBIT_ACCEPTED

                    if response.status_code == _DEBIT_REJECTED_HTTP_STATUS:
                        try:
                            response_data = response.json()
                        except Exception:
                            response_data = {}

                        detail = (
                            response_data.get("detail", {})
                            if isinstance(response_data, dict)
                            else response_data
                        )
                        if isinstance(detail, dict):
                            reason = detail.get("message") or detail.get("reason")
                            reason_code = detail.get("error")
                        elif detail:
                            reason = None
                            reason_code = str(detail)
                        else:
                            reason = None
                            reason_code = None

                        if request_state is not None:
                            request_state._debit_reject_reason = reason
                            request_state._debit_reject_reason_code = reason_code

                        rejection_fields = {
                            "event": "usage.debit.rejected",
                            "outcome": _DEBIT_REJECTED,
                            "status_code": response.status_code,
                            "account_id": account_id,
                            "key_id": key_id,
                            "model_id": model_id,
                            "endpoint": endpoint,
                            "idempotency_key": idempotency_key,
                            "reason_code": reason_code,
                            "request_id": request_id,
                            "attempts": attempt + 1,
                        }
                        logger.warning(json.dumps(rejection_fields), extra=rejection_fields)
                        if sentry_sdk:
                            sentry_sdk.set_context(
                                "usage_debit",
                                {
                                    "account_id": account_id,
                                    "model_id": model_id,
                                    "reason": reason,
                                    "reason_code": reason_code,
                                    "request_id": request_id,
                                },
                            )
                            sentry_sdk.capture_message("usage.debit.rejected", level="warning")
                        self._emit_usage_debit_rejected_metric(
                            model_id, rejection_reason="InsufficientBalance"
                        )
                        return _DEBIT_REJECTED

                    response_body = self._truncate_response_body(response.text)

                    failure_fields = {
                        "event": "usage_debit_failure",
                        "outcome": _DEBIT_ERROR,
                        "status_code": response.status_code,
                        "response_body": response_body,
                        "key_id": key_id,
                        "model_id": model_id,
                        "endpoint": endpoint,
                        "idempotency_key": idempotency_key,
                        "request_id": request_id,
                        "attempts": attempt + 1,
                    }

                    if response.status_code < 500:
                        logger.warning(json.dumps(failure_fields))
                        return _DEBIT_ERROR  # Client error — don't retry

                    error_marker = self._get_upstream_schema_error_marker(response.text)
                    if error_marker:
                        self._log_auth_service_schema_error(
                            status_code=response.status_code,
                            endpoint=endpoint,
                            response_body=response.text,
                            error_marker=error_marker,
                            key_id=key_id,
                            idempotency_key=idempotency_key,
                            model_id=model_id,
                            request_id=request_id,
                            outcome=_DEBIT_ERROR,
                            attempts=attempt + 1,
                        )
                        self._emit_usage_debit_rejected_metric(
                            model_id, rejection_reason="UpstreamSchemaError"
                        )
                        return _DEBIT_ERROR

                    logger.warning(json.dumps(failure_fields))

                    if attempt == max_retries - 1:
                        logger.error(
                            json.dumps(
                                {
                                    **failure_fields,
                                    "event": "usage_debit_retry_exhausted",
                                    "attempts": max_retries,
                                }
                            )
                        )
                        return _DEBIT_ERROR
            except Exception as e:
                if attempt == max_retries - 1:
                    logger.warning(
                        json.dumps(
                            {
                                "event": "usage_debit_failure",
                                "outcome": _DEBIT_ERROR,
                                "failure_type": "transport_error",
                                "exception_type": type(e).__name__,
                                "status_code": None,
                                "key_id": key_id,
                                "model_id": model_id,
                                "endpoint": endpoint,
                                "idempotency_key": idempotency_key,
                                "request_id": request_id,
                                "attempts": max_retries,
                            }
                        )
                    )
                    return _DEBIT_ERROR
            # Exponential backoff: 1s, 2s, 4s
            if attempt < max_retries - 1:
                await asyncio.sleep(2**attempt)

        return _DEBIT_ERROR


# Compatibility functions for routes that expect these functions
from fastapi import HTTPException, status  # noqa: E402, F811
from fastapi.security import HTTPBearer  # noqa: E402

security = HTTPBearer()


async def require_auth(request: Request) -> dict[str, Any]:
    """Dependency for requiring authentication.

    This function is used by routes and expects the APIKeyAuthMiddleware
    to have already validated the API key and set request.state attributes.
    """
    # Check if middleware has validated the request
    if not hasattr(request.state, "user_id"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required"
        )

    # Return user information from request state
    return {
        "user_id": request.state.user_id,
        "api_key_id": getattr(request.state, "api_key_id", None),
        "service_id": getattr(request.state, "service_id", None),
        "scopes": getattr(request.state, "scopes", []),
        "rate_limit_per_hour": getattr(request.state, "rate_limit_per_hour", None),
    }


async def get_current_user(request: Request) -> dict[str, Any]:
    """Get current authenticated user - same as require_auth."""
    return await require_auth(request)
