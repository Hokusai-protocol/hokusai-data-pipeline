"""HOK-3651: stable debit idempotency and reserve/commit billing.

Covers the middleware's retry-safe idempotency key, the skip for models
billed per scored subject, the billing profile cache, and the
``reserved_usage`` commit/release helper.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import Response

from src.api.services.usage_charges import (
    RESERVE_THEN_COMMIT,
    BillingProfileCache,
    UsageChargeClient,
    UsageChargeError,
    reserved_usage,
)
from src.middleware.auth import APIKeyAuthMiddleware, ValidationResult

VALID = ValidationResult(
    is_valid=True,
    user_id="user123",
    key_id="key123",
    service_id="platform",
    scopes=["model:read"],
    rate_limit_per_hour=1000,
    has_sufficient_balance=True,
    balance=10.0,
)


def _middleware():
    async def app(scope, receive, send):
        pass

    return APIKeyAuthMiddleware(
        app=app, auth_service_url="http://auth", cache=None, excluded_paths=["/health"]
    )


def _mock_request(headers=None, path="/api/v1/models/30/predict", body=b"{}"):
    request = MagicMock(spec=Request)
    request.url.path = path
    request.method = "POST"
    request.headers = {"authorization": "Bearer k", **(headers or {})}
    request.query_params = {}
    request.client = MagicMock(host="127.0.0.1")
    request.state = SimpleNamespace()
    request.body = AsyncMock(return_value=body)
    return request


async def _ok(_request):
    return Response(content="OK", status_code=200)


# ---------------------------------------------------------------------------
# Debit idempotency
# ---------------------------------------------------------------------------


class TestDebitIdempotencyKey:
    @pytest.mark.asyncio
    async def test_without_client_id_each_attempt_is_distinct(self):
        middleware = _middleware()
        a = await middleware._debit_idempotency_key(_mock_request(), "key123", "30", "r1")
        b = await middleware._debit_idempotency_key(_mock_request(), "key123", "30", "r2")
        assert (a, b) == ("key123-r1", "key123-r2")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("header", ["idempotency-key", "x-request-id"])
    async def test_retry_with_same_client_id_and_body_reuses_the_key(self, header):
        middleware = _middleware()
        keys = [
            await middleware._debit_idempotency_key(
                _mock_request({header: "retry-1"}, body=b'{"q":1}'), "key123", "30", rid
            )
            for rid in ("gen-a", "gen-b")
        ]
        assert keys[0] == keys[1]
        assert keys[0].startswith("key123-r-")
        assert len(keys[0]) <= 255

    @pytest.mark.asyncio
    async def test_reusing_a_client_id_for_new_input_is_a_new_charge(self):
        middleware = _middleware()
        first = await middleware._debit_idempotency_key(
            _mock_request({"idempotency-key": "same"}, body=b'{"q":1}'), "key123", "30", "r"
        )
        other_body = await middleware._debit_idempotency_key(
            _mock_request({"idempotency-key": "same"}, body=b'{"q":2}'), "key123", "30", "r"
        )
        other_model = await middleware._debit_idempotency_key(
            _mock_request({"idempotency-key": "same"}, body=b'{"q":1}'), "key123", "31", "r"
        )
        other_key = await middleware._debit_idempotency_key(
            _mock_request({"idempotency-key": "same"}, body=b'{"q":1}'), "key999", "30", "r"
        )
        assert len({first, other_body, other_model, other_key}) == 4

    def test_route_still_receives_the_body_after_hashing(self):
        """Starlette 0.27 hangs without the body replay; this runs the real stack."""
        app = FastAPI()
        app.add_middleware(APIKeyAuthMiddleware, auth_service_url="http://auth", cache=None)

        @app.post("/api/v1/models/30/predict")
        async def predict(request: Request):
            return {"echo": await request.json()}

        debit = AsyncMock(return_value="accepted")
        with (
            patch.object(
                APIKeyAuthMiddleware,
                "validate_with_auth_service",
                new=AsyncMock(return_value=VALID),
            ),
            patch.object(APIKeyAuthMiddleware, "_debit_usage", new=debit),
        ):
            client = TestClient(app)
            headers = {"Authorization": "Bearer k", "Idempotency-Key": "retry-1"}
            first = client.post("/api/v1/models/30/predict", json={"q": 1}, headers=headers)
            second = client.post("/api/v1/models/30/predict", json={"q": 1}, headers=headers)

        assert first.json() == {"echo": {"q": 1}}
        assert second.json() == {"echo": {"q": 1}}
        keys = [c.kwargs["idempotency_key"] for c in debit.call_args_list]
        assert keys[0] == keys[1]


# ---------------------------------------------------------------------------
# Reservation-billed models skip the generic debit
# ---------------------------------------------------------------------------


class TestReservationBilledSkip:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode,debited",
        [(RESERVE_THEN_COMMIT, False), ("debit_on_request", True), (None, True)],
    )
    async def test_charge_mode_decides_the_debit(self, mode, debited):
        middleware = _middleware()
        middleware.billing_profiles.charge_mode = AsyncMock(return_value=mode)
        request = _mock_request(path="/api/v1/models/rework-risk/predict")
        with (
            patch.object(middleware, "validate_with_auth_service", return_value=VALID),
            patch.object(
                middleware, "_debit_usage", new_callable=AsyncMock, return_value="accepted"
            ) as debit,
        ):
            response = await middleware.dispatch(request, _ok)

        assert response.status_code == 200
        assert debit.called is debited
        middleware.billing_profiles.charge_mode.assert_awaited_once_with("rework-risk")
        if not debited:
            assert request.state.usage_charge_mode == RESERVE_THEN_COMMIT
            assert request.state.api_key_id == "key123"

    @pytest.mark.asyncio
    async def test_lookup_crash_falls_back_to_debit(self):
        middleware = _middleware()
        middleware.billing_profiles.charge_mode = AsyncMock(side_effect=RuntimeError("x"))
        with (
            patch.object(middleware, "validate_with_auth_service", return_value=VALID),
            patch.object(
                middleware, "_debit_usage", new_callable=AsyncMock, return_value="accepted"
            ) as debit,
        ):
            response = await middleware.dispatch(_mock_request(), _ok)
        assert response.status_code == 200
        debit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth_refusal_of_a_reservation_model_fails_closed(self):
        """If the mode is unknown and /debit refuses with 409, nothing is served."""
        middleware = _middleware()
        middleware.billing_profiles.charge_mode = AsyncMock(return_value=None)
        refused = MagicMock(status_code=409, text="")
        refused.json.return_value = {"detail": {"error": "model_requires_reservation"}}
        with (
            patch.object(middleware, "validate_with_auth_service", return_value=VALID),
            patch("httpx.AsyncClient") as client_cls,
        ):
            client = AsyncMock()
            client.post.return_value = refused
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client_cls.return_value = client
            served = AsyncMock(side_effect=_ok)
            response = await middleware.dispatch(_mock_request(), served)
        assert response.status_code == 503
        served.assert_not_awaited()


# ---------------------------------------------------------------------------
# Client and profile cache
# ---------------------------------------------------------------------------


def _client(handler, token="int"):  # noqa: S107
    return UsageChargeClient("http://auth", token, transport=httpx.MockTransport(handler))


class TestClientAndCache:
    @pytest.mark.asyncio
    async def test_requests_use_the_internal_token_and_parse_refusals(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(
                429,
                json={"detail": {"error": "usage_cap_reached", "message": "cap", "cap_id": 1}},
            )

        with pytest.raises(UsageChargeError) as exc_info:
            await _client(handler).authorize(model_id="m", idempotency_key="i", api_key_id="k")
        err = exc_info.value
        assert (err.status_code, err.error, err.details) == (
            429,
            "usage_cap_reached",
            {"cap_id": 1},
        )
        assert err.retryable is False
        assert seen[0].headers["authorization"] == "Bearer int"
        body = json.loads(seen[0].content)
        assert body == {"model_id": "m", "idempotency_key": "i", "api_key_id": "k"}

    @pytest.mark.asyncio
    async def test_unreachable_auth_is_retryable(self):
        def handler(request):
            raise httpx.ConnectError("down")

        with pytest.raises(UsageChargeError) as exc_info:
            await _client(handler).get_profile("m")
        assert exc_info.value.retryable is True

    @pytest.mark.asyncio
    async def test_cache_hits_expires_and_serves_stale_on_error(self):
        calls = []
        state = {"fail": False}

        def handler(request):
            calls.append(request.url.path)
            if state["fail"]:
                return httpx.Response(503, json={"detail": "down"})
            return httpx.Response(200, json={"charge_mode": RESERVE_THEN_COMMIT})

        now = [0.0]
        cache = BillingProfileCache(_client(handler), ttl_seconds=60, clock=lambda: now[0])
        assert await cache.charge_mode("rework-risk") == RESERVE_THEN_COMMIT
        assert await cache.charge_mode("rework-risk") == RESERVE_THEN_COMMIT
        assert calls == ["/api/v1/usage-charges/profiles/rework-risk"]
        now[0] = 61
        state["fail"] = True
        assert await cache.charge_mode("rework-risk") == RESERVE_THEN_COMMIT
        assert await cache.charge_mode("other") is None
        assert len(calls) == 3

    @pytest.mark.asyncio
    async def test_unconfigured_client_returns_unknown_without_calling(self):
        handler = MagicMock()
        cache = BillingProfileCache(_client(handler, token=""))
        assert await cache.charge_mode("m") is None
        handler.assert_not_called()


# ---------------------------------------------------------------------------
# reserved_usage
# ---------------------------------------------------------------------------


def _ledger(authorize_response=None, commit_status=200):
    calls = []

    def handler(request):
        path = request.url.path.removeprefix("/api/v1/usage-charges")
        body = json.loads(request.content) if request.content else {}
        calls.append((path, body))
        if path == "/authorize":
            return httpx.Response(
                201, json=authorize_response or {"id": "c1", "status": "reserved"}
            )
        if path.endswith("/commit"):
            if commit_status != 200:
                return httpx.Response(commit_status, json={"detail": {"error": "boom"}})
            return httpx.Response(200, json={"id": "c1", "status": "committed"})
        return httpx.Response(200, json={"id": "c1", "status": "released"})

    return _client(handler), calls


KW = {
    "request_id": "req-1",
    "model_id": "rework-risk",
    "api_key_id": "k",
    "subject_key": "a/b#1@sha",
}


class TestReservedUsage:
    @pytest.mark.asyncio
    async def test_billable_result_commits_with_model_version(self):
        client, calls = _ledger()
        async with reserved_usage(client, **KW) as usage:
            usage.mark_billable(model_version="0.2.0")
        assert usage.outcome == "committed"
        assert calls[0][1]["idempotency_key"] == "req-1:authorize"
        assert calls[1] == (
            "/c1/commit",
            {"idempotency_key": "req-1:commit", "model_version": "0.2.0"},
        )

    @pytest.mark.asyncio
    async def test_no_score_releases(self):
        client, calls = _ledger()
        async with reserved_usage(client, **KW) as usage:
            usage.mark_not_billable("abstained")
        assert usage.outcome == "released"
        assert calls[1] == (
            "/c1/release",
            {"idempotency_key": "req-1:release", "reason": "abstained"},
        )

    @pytest.mark.asyncio
    async def test_failure_releases_and_reraises(self):
        client, calls = _ledger()
        with pytest.raises(TimeoutError):
            async with reserved_usage(client, **KW):
                raise TimeoutError
        assert calls[1][0] == "/c1/release"
        assert calls[1][1]["reason"] == "error"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            {"id": "c1", "status": "reserved", "deduplicated": True},
            {"id": "c1", "status": "committed", "deduplicated": True},
        ],
    )
    async def test_another_requests_reservation_is_left_alone(self, response):
        client, calls = _ledger(authorize_response=response)
        async with reserved_usage(client, **KW) as usage:
            usage.mark_billable()
        assert usage.owns_reservation is False
        assert [path for path, _ in calls] == ["/authorize"]

    @pytest.mark.asyncio
    async def test_refused_authorize_stops_before_work(self):
        def handler(request):
            return httpx.Response(402, json={"detail": {"error": "insufficient_balance"}})

        work = MagicMock()
        with pytest.raises(UsageChargeError) as exc_info:
            async with reserved_usage(_client(handler), **KW):
                work()
        assert exc_info.value.error == "insufficient_balance"
        work.assert_not_called()

    @pytest.mark.asyncio
    async def test_failed_commit_is_logged_not_raised(self):
        client, _ = _ledger(commit_status=503)
        async with reserved_usage(client, **KW) as usage:
            usage.mark_billable()
        assert usage.outcome == "commit_failed"
