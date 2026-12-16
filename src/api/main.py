"""Main FastAPI application for Hokusai MLOps services."""

import asyncio
import logging
import os
import time
from typing import Any

import mlflow
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mlflow.tracking import MlflowClient
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

try:
    import sentry_sdk
except ImportError:

    class _MissingSentrySDK:
        """Fallback used when sentry-sdk is not installed in the local environment."""

        @staticmethod
        def init(*args: Any, **kwargs: Any) -> None:
            raise ModuleNotFoundError("sentry-sdk is not installed")

    sentry_sdk = _MissingSentrySDK()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


_SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
    }
)


def _scrub_sensitive_headers(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Strip credential-bearing headers before events leave the process."""
    request = event.get("request") if isinstance(event, dict) else None
    headers = request.get("headers") if isinstance(request, dict) else None
    if isinstance(headers, dict):
        for key in list(headers.keys()):
            if key.lower() in _SENSITIVE_HEADER_NAMES:
                headers[key] = "[Filtered]"
    elif isinstance(headers, list):
        for index, item in enumerate(headers):
            if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], str):
                if item[0].lower() in _SENSITIVE_HEADER_NAMES:
                    headers[index] = [item[0], "[Filtered]"]
    return event


def _parse_traces_sample_rate() -> float:
    """Parse SENTRY_TRACES_SAMPLE_RATE, falling back to 0.1 on bad input."""
    raw = os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("Invalid SENTRY_TRACES_SAMPLE_RATE value %r; falling back to 0.1", raw)
        return 0.1
    if not 0.0 <= value <= 1.0:
        logger.warning(
            "SENTRY_TRACES_SAMPLE_RATE %r out of range [0.0, 1.0]; falling back to 0.1",
            raw,
        )
        return 0.1
    return value


def _init_sentry() -> None:
    """Initialize Sentry for API monitoring when configured."""
    dsn = os.getenv("SENTRY_DSN")
    if not dsn:
        logger.info("Sentry disabled: SENTRY_DSN not set")
        return

    try:
        sentry_sdk.init(
            dsn=dsn,
            environment=os.getenv("ENVIRONMENT", "development"),
            traces_sample_rate=_parse_traces_sample_rate(),
            profiles_sample_rate=0.0,
            send_default_pii=True,
            release=os.getenv("SENTRY_RELEASE") or None,
            before_send=_scrub_sensitive_headers,
        )
    except Exception:
        logger.exception("Failed to initialize Sentry")


def _should_enable_sentry_debug_route() -> bool:
    """Avoid exposing the Sentry debug endpoint in production by default."""
    if os.getenv("SENTRY_DEBUG_ENABLED", "false").lower() == "true":
        return True
    return os.getenv("ENVIRONMENT", "development").lower() != "production"


async def _mint_queue_monitor_loop() -> None:
    """Emit mint queue metrics on a fixed interval until cancelled."""
    from src.monitoring.mint_queue_monitor import MintQueueDepthEmitter

    interval_seconds = int(os.getenv("MINT_QUEUE_MONITOR_INTERVAL_SECONDS", "60"))
    emitter = MintQueueDepthEmitter.from_env()
    try:
        while True:
            await asyncio.to_thread(emitter.emit_once)
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        raise
    finally:
        emitter.close()


_init_sentry()

from src.api.endpoints import contributions, model_serving, rework_risk
from src.api.endpoints.model_registry_entries import MODEL_CONFIGS
from src.api.middleware.scanner_filter import ScannerFilterMiddleware
from src.api.middleware.validation_logging import validation_422_exception_handler
from src.api.routes import (
    arbiter_reports,
    benchmarks,
    dataset_arrivals,
    dspy,
    evaluation_schedule,
    evaluations,
    governance,
    health,
    health_mlflow,
    models,
    outcomes,
    privacy,
)
from src.api.routes import mlflow_proxy_improved as mlflow_proxy

# TODO: Fix missing APIKeyModel dependency before enabling auth
# from src.api import auth
from src.api.utils.config import get_settings
from src.middleware.auth import APIKeyAuthMiddleware
from src.middleware.rate_limiter import RateLimitMiddleware
from src.utils.mlflow_url import get_mlflow_url

# Get settings
settings = get_settings()

# Create FastAPI app
app = FastAPI(
    title="Hokusai MLOps API",
    description="API for model registry, performance tracking, and experiment management",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add authentication middleware
app.add_middleware(APIKeyAuthMiddleware)

# Add rate limiting middleware
app.add_middleware(RateLimitMiddleware)

# Register last so it runs first on ingress and drops scanner traffic
# before auth, rate limiting, validation, and routing.
app.add_middleware(ScannerFilterMiddleware)

# Configure additional rate limiting with slowapi
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_exception_handler(RequestValidationError, validation_422_exception_handler)

# Include routers
app.include_router(health.router, tags=["health"])


# Add explicit root health endpoint for ALB
@app.get("/health")
async def root_health_check() -> Any:
    """Root-level health check endpoint for ALB."""
    from src.api.routes.health import health_check

    return await health_check()


# Add root endpoint that returns available health paths
@app.get("/")
async def root() -> dict[str, Any]:
    """Root endpoint with service information."""
    return {
        "service": "Hokusai Data Pipeline API",
        "version": "1.0.0",
        "health_check": "/health",
        "health_endpoints": ["/health", "/ready", "/live", "/health/mlflow", "/health/status"],
        "documentation": "/docs",
    }


if _should_enable_sentry_debug_route():

    @app.get("/sentry-debug")
    async def trigger_sentry_error() -> None:
        """Trigger an error to verify Sentry wiring."""
        _ = 1 / 0


app.include_router(models.router, prefix="/models", tags=["models"])
app.include_router(models.router, prefix="/api/models", tags=["models"])
app.include_router(dspy.router, tags=["dspy"])
app.include_router(evaluations.router)
app.include_router(privacy.router)
app.include_router(governance.router)
app.include_router(benchmarks.router)
app.include_router(evaluation_schedule.router)
app.include_router(outcomes.router)
app.include_router(arbiter_reports.router)
app.include_router(dataset_arrivals.router)
# Before model_serving: its /api/v1/models/rework-risk/* routes must win over /{model_id}/*.
app.include_router(rework_risk.router)
app.include_router(rework_risk.installations)
app.include_router(model_serving.router, tags=["model-serving"])  # Model 21 serving endpoint
app.include_router(contributions.router)
app.include_router(contributions.lifecycle_router)
# TODO: Enable auth router after fixing APIKeyModel dependency
# app.include_router(auth.router, tags=["authentication"])

# MLflow proxy - mount at multiple prefixes for MLflow client compatibility
# /mlflow - for direct access
# /api/mlflow - for API versioned access
# /api/2.0/mlflow - for MLflow Python client (uses this path by default)
app.include_router(mlflow_proxy.router, prefix="/mlflow", tags=["mlflow"])
app.include_router(mlflow_proxy.router, prefix="/api/mlflow", tags=["mlflow"])
app.include_router(mlflow_proxy.router, prefix="/api/2.0/mlflow", tags=["mlflow"])

# MLflow health check endpoints at /api/health
app.include_router(health_mlflow.router, prefix="/api/health", tags=["health"])


# Global exception handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Handle uncaught exceptions."""
    logger.error(f"Unhandled exception: {str(exc)}", exc_info=True)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


def _prewarm_mlflow_registered_models() -> None:
    """Verify MLflow registry connectivity for configured MLflow-backed models."""
    mlflow_url = get_mlflow_url()
    client = MlflowClient(tracking_uri=mlflow_url)

    for model_id, config in MODEL_CONFIGS.items():
        if config.storage_type != "mlflow":
            continue

        registered_model_name = config.registered_model_name or config.name
        started_at = time.perf_counter()
        try:
            client.get_registered_model(registered_model_name)
            elapsed_ms = (time.perf_counter() - started_at) * 1000
            logger.info(
                "Pre-warmed MLflow registered model",
                extra={
                    "model_id": model_id,
                    "registered_model_name": registered_model_name,
                    "elapsed_ms": round(elapsed_ms, 2),
                },
            )
        except Exception as e:
            logger.exception(
                "MLflow pre-warm failed",
                extra={
                    "model_id": model_id,
                    "registered_model_name": registered_model_name,
                },
            )
            raise RuntimeError(
                f"MLflow pre-warm failed for model '{registered_model_name}': {e}"
            ) from e


async def _startup_warm_model_30() -> None:
    """Warm the model 30 artifact after MLflow transport is configured."""
    from src.api.endpoints.model_30_adapter import get_model_30_uri, warm_model_30

    entry = MODEL_CONFIGS.get("30")
    if entry is None:
        logger.warning("model_30_prewarm_skipped", extra={"event": "model_30_prewarm_skipped"})
        return

    model_uri = entry.model_uri or get_model_30_uri()
    await warm_model_30(model_uri=model_uri, timeout_s=settings.model_30_warm_timeout_s)


# Startup event
@app.on_event("startup")
async def startup_event() -> None:
    """Initialize services on startup."""
    logger.info("Starting Hokusai MLOps API...")

    # Configure mTLS for internal MLflow communication
    from src.utils.mlflow_config import configure_internal_mtls

    configure_internal_mtls()
    mlflow.set_tracking_uri(get_mlflow_url())
    logger.info("mTLS configuration completed")

    try:
        _prewarm_mlflow_registered_models()
    except Exception as e:
        logger.error(
            "MLflow pre-warm failed at startup — non-MLflow endpoints will still serve",
            extra={"error": str(e)},
        )

    if settings.model_30_prewarm_enabled:
        app.state.model_30_warmup_task = asyncio.create_task(_startup_warm_model_30())
    else:
        logger.info(
            "model_30_prewarm_disabled",
            extra={"event": "model_30_prewarm_disabled"},
        )

    if rework_risk.enabled():
        app.state.rework_risk_start_task = asyncio.create_task(_start_rework_risk())

    # Initialize database connections, caches, etc.

    if os.getenv("ENABLE_MINT_QUEUE_MONITORING", "false").lower() == "true":
        app.state.mint_queue_monitor_task = asyncio.create_task(_mint_queue_monitor_loop())

    # Start evaluation scheduler if enabled. Preflight failures log and skip
    # scheduler startup without aborting the rest of startup_event.
    if os.getenv("ENABLE_EVALUATION_SCHEDULER", "false").lower() == "true":
        try:
            from src.api.dependencies import (
                get_benchmark_spec_service,
                get_evaluation_schedule_service,
                get_redis_client,
            )
            from src.api.services.evaluation_scheduler import (
                EvaluationScheduler,
                SchedulerPreflightError,
                preflight_check,
            )
            from src.api.services.evaluation_service import EvaluationService
            from src.services.evaluation_queue import EvaluationQueueManager

            try:
                preflight_check()
            except SchedulerPreflightError as exc:
                logger.error("Scheduler preflight failed; scheduler will stay disabled: %s", exc)
            else:
                redis_client = get_redis_client()
                scheduler = EvaluationScheduler(
                    schedule_service=get_evaluation_schedule_service(),
                    evaluation_service=EvaluationService(
                        redis_client=redis_client,
                        benchmark_spec_service=get_benchmark_spec_service(),
                    ),
                    queue_manager=EvaluationQueueManager(redis_client=redis_client),
                )
                app.state.evaluation_scheduler = scheduler
                await scheduler.start()
        except Exception as e:
            logger.error(f"Failed to start evaluation scheduler: {e}")


async def _start_rework_risk() -> None:
    """Load the Rework Risk model off the event loop, then start its score worker."""
    from src.api.services.rework_risk import get_rework_risk_service
    from src.arbiter.rework_live.scorer import ScoreError, load_live_model

    try:
        model = await asyncio.to_thread(load_live_model)
        logger.info("rework_risk_model_loaded", extra={"model_version": model.version})
    except Exception as error:  # noqa: BLE001 - predict answers model_unavailable until loaded
        code = error.code if isinstance(error, ScoreError) else type(error).__name__
        logger.error("rework_risk_model_unavailable", extra={"error": code})
    get_rework_risk_service().start()


# Shutdown event
@app.on_event("shutdown")
async def shutdown_event() -> None:
    """Cleanup on shutdown."""
    logger.info("Shutting down Hokusai MLOps API...")

    # Stop evaluation scheduler if running
    scheduler = getattr(app.state, "evaluation_scheduler", None)
    if scheduler is not None:
        await scheduler.stop()

    mint_queue_monitor_task = getattr(app.state, "mint_queue_monitor_task", None)
    if mint_queue_monitor_task is not None:
        mint_queue_monitor_task.cancel()
        try:
            await mint_queue_monitor_task
        except (asyncio.CancelledError, Exception) as exc:
            # The monitor loop may have died before cancellation (e.g., bad
            # Redis env config); swallow so shutdown doesn't propagate.
            if not isinstance(exc, asyncio.CancelledError):
                logger.warning("event=mint_queue_monitor_shutdown_error error=%s", exc)
