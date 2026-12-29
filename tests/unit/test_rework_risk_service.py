"""Rework Risk live scoring: request outcomes, shared scores and billing (HOK-3643)."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.endpoints import rework_risk as route
from src.api.middleware.validation_logging import validation_422_exception_handler
from src.api.models.rework_risk_score import (
    ReworkRiskConsent,
    ReworkRiskScore,
    ReworkRiskScoreRequest,
    ReworkTrainingContribution,
    ReworkTrainingGrant,
    ReworkTrainingUse,
)
from src.api.services import rework_risk as service_module
from src.api.services.rework_risk import Caller, ReworkRiskError, ReworkRiskService
from src.api.services.usage_charges import UsageChargeClient, UsageChargeError
from src.arbiter.rework_live.github import GitHubError, ResolvedPr
from src.arbiter.rework_live.scorer import LiveScore, ScoreError
from src.middleware.auth import APIKeyAuthMiddleware, ValidationResult, require_auth

HEAD = "a" * 40
RESOLVED = ResolvedPr(
    repo="octo/hello",
    pr_number=5,
    head_sha=HEAD,
    state="OPEN",
    is_draft=False,
    created_at="2026-01-01T00:00:00Z",
    base_ref="main",
    default_branch="main",
    default_branch_sha="b" * 40,
    author_login="dev",
    author_type="User",
    disk_usage_kb=100,
)
INPUTS = {"repo": "octo/hello", "pr_number": 5}


class FakeModel:
    version = "rework-risk/0.2.0"
    threshold = 0.05


class FakeGitHub:
    def __init__(self) -> None:
        self.resolved = RESOLVED
        self.error: GitHubError | None = None
        self.captures = 0
        self.tokens: list[tuple[str, bool]] = []

    def with_token(self, token: str, *, allow_private: bool = False) -> FakeGitHub:
        self.tokens.append((token, allow_private))
        return self

    async def resolve_pr(self, repo: str, number: int) -> ResolvedPr:
        if self.error:
            raise self.error
        return self.resolved

    async def capture_evidence(self, resolved: ResolvedPr) -> object:
        self.captures += 1
        return object()


class FakeAppTokens:
    """Installation tokens: one per installation and repo."""

    def __init__(self) -> None:
        self.minted: list[tuple[int, str, bool]] = []

    async def token(self, installation_id: int, repo: str, *, contents: bool = False) -> str:
        self.minted.append((installation_id, repo, contents))
        return f"ghs_{installation_id}"


class FakeBilling:
    """The auth service's ledger, reduced to per-payer dedup on subject_key."""

    configured = True

    def __init__(self) -> None:
        self.live: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.error: UsageChargeError | None = None
        self.issued = 0
        self.identities: list[tuple[str | None, int | None]] = []

    async def authorize(self, **kwargs: Any) -> dict[str, Any]:
        if self.error:
            raise self.error
        self.identities.append((kwargs["api_key_id"], kwargs["github_installation_id"]))
        payer = kwargs.get("api_key_id") or kwargs.get("github_installation_id")
        key = (payer, kwargs["subject_key"])
        found = self.live.get(key)
        if found and found["status"] in ("reserved", "committed"):
            return {**found, "deduplicated": True}
        charge = {"id": f"ch-{self.issued}", "status": "reserved", "deduplicated": False}
        self.issued += 1
        self.live[key] = charge
        self.calls.append(("authorize", charge["id"]))
        return charge

    async def link_sponsored_installation(self, installation_id, *, account_login=None):
        if self.error:
            raise self.error
        self.calls.append(("link", installation_id))
        return {"is_active": True}

    async def deactivate_sponsored_installation(self, installation_id):
        if self.error:
            raise self.error
        self.calls.append(("deactivate", installation_id))
        return {"is_active": False}

    def _set(self, charge_id: str, status: str) -> None:
        for charge in self.live.values():
            if charge["id"] == charge_id:
                charge["status"] = status

    async def commit(self, charge_id: str, **kwargs: Any) -> dict:
        self.calls.append(("commit", charge_id))
        self._set(charge_id, "committed")
        return {}

    async def release(self, charge_id: str, **kwargs: Any) -> dict:
        self.calls.append(("release", charge_id))
        self._set(charge_id, "released")
        return {}


class FakeLogger:
    def __init__(self) -> None:
        self.logged: list[dict] = []

    def log_inference(self, **kwargs: Any) -> None:
        self.logged.append(kwargs)


class Scorer:
    def __init__(self) -> None:
        self.calls = 0
        self.raise_error: Exception | None = None
        self.status = "scored"

    def __call__(self, resolved, evidence, *, as_of, clones) -> LiveScore:
        self.calls += 1
        if self.raise_error:
            raise self.raise_error
        result = {
            "score_status": self.status,
            "probability": 0.2 if self.status == "scored" else None,
        }
        return LiveScore(result=result, billable=self.status == "scored", provider_cost_usd=0.03)


@pytest.fixture()
def env():
    # REWORK_RISK_TEST_DATABASE_URL runs the same tests on Postgres (an empty, throwaway database).
    url = os.getenv("REWORK_RISK_TEST_DATABASE_URL")
    if url:
        engine = create_engine(url)
    else:
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
    for table in (ReworkTrainingUse, ReworkTrainingContribution, ReworkRiskScoreRequest):
        table.__table__.drop(engine, checkfirst=True)
    ReworkTrainingGrant.__table__.drop(engine, checkfirst=True)
    ReworkRiskScore.__table__.drop(engine, checkfirst=True)
    ReworkRiskConsent.__table__.drop(engine, checkfirst=True)
    ReworkRiskConsent.__table__.create(engine)
    ReworkRiskScore.__table__.create(engine)
    for table in (
        ReworkTrainingGrant,
        ReworkRiskScoreRequest,
        ReworkTrainingContribution,
        ReworkTrainingUse,
    ):
        table.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    github, billing, scorer, logger = FakeGitHub(), FakeBilling(), Scorer(), FakeLogger()
    service = ReworkRiskService(
        session_factory=factory,
        github=github,
        billing=billing,
        clones=object(),
        scorer=scorer,
        model_loader=lambda: FakeModel(),
        contributor_logger=logger,
        app_tokens=FakeAppTokens(),
    )
    service.enqueue = lambda score_id: None  # tests run jobs explicitly
    return service, github, billing, scorer, logger, factory


def run(coro):
    return asyncio.run(coro)


def score_ids(factory) -> list:
    with factory() as session:
        return [row.id for row in session.query(ReworkRiskScore)]


def test_scores_a_revision_once_and_commits_the_charge(env):
    service, github, billing, scorer, logger, factory = env
    status, body = run(service.request_score(INPUTS, caller=Caller(api_key_id="k1", user_id="u1")))
    assert status == 202 and body["status"] == "pending" and body["head_sha"] == HEAD
    run(service.run_score(score_ids(factory)[0]))
    status, body = run(
        service.read_request(service_module.UUID(body["inference_log_id"]), Caller(api_key_id="k1"))
    )
    assert status == 200 and body["result"]["score_status"] == "scored"
    assert billing.calls == [("authorize", "ch-0"), ("commit", "ch-0")]
    assert [entry["inference_log_id"] for entry in logger.logged] == [
        service_module.UUID(body["inference_log_id"])
    ]
    assert "title" not in str(logger.logged) and logger.logged[0]["input_payload"] == {
        "repo": "octo/hello",
        "pr_number": 5,
        "head_sha": HEAD,
    }


def test_retry_by_the_same_key_reuses_the_reservation_and_the_read(env):
    service, github, billing, scorer, _, factory = env
    run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    run(service.run_score(score_ids(factory)[0]))
    assert scorer.calls == 1 and github.captures == 1
    assert billing.calls == [("authorize", "ch-0"), ("commit", "ch-0")]


def test_two_callers_share_one_read_and_each_pay(env):
    service, _, billing, scorer, _, factory = env
    run(service.request_score(INPUTS, caller=Caller(api_key_id="app")))
    run(service.request_score(INPUTS, caller=Caller(api_key_id="api")))
    run(service.run_score(score_ids(factory)[0]))
    status, _ = run(service.request_score(INPUTS, caller=Caller(api_key_id="late")))
    assert status == 200 and scorer.calls == 1
    assert sorted(c for c in billing.calls if c[0] == "commit") == [
        ("commit", "ch-0"),
        ("commit", "ch-1"),
        ("commit", "ch-2"),
    ]


def test_abstention_releases_the_reservation(env):
    service, _, billing, scorer, _, factory = env
    scorer.status = "abstained"
    run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    run(service.run_score(score_ids(factory)[0]))
    assert billing.calls == [("authorize", "ch-0"), ("release", "ch-0")]


def test_upstream_timeout_releases_and_a_retry_scores_again(env):
    service, _, billing, scorer, _, factory = env
    scorer.raise_error = ScoreError("reader_unavailable", retryable=True)
    _, body = run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    run(service.run_score(score_ids(factory)[0]))
    status, polled = run(
        service.read_request(service_module.UUID(body["inference_log_id"]), Caller(api_key_id="k1"))
    )
    assert status == 202 and polled["last_error"] == "reader_unavailable"
    assert billing.calls[-1] == ("release", "ch-0")

    scorer.raise_error = None
    status, _ = run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    assert status == 202
    run(service.run_score(score_ids(factory)[0]))
    assert scorer.calls == 2 and billing.calls[-1] == ("commit", "ch-1")


def test_a_permanent_failure_is_reported_and_not_charged(env):
    service, _, billing, scorer, _, factory = env
    scorer.raise_error = ScoreError("diff_unavailable", retryable=False)
    run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    run(service.run_score(score_ids(factory)[0]))
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, caller=Caller(api_key_id="k2")))
    assert error.value.status == 502 and error.value.error == "diff_unavailable"
    assert ("commit", "ch-0") not in billing.calls and ("release", "ch-1") in billing.calls


@pytest.mark.parametrize(
    "github_code,status",
    [("private_repository", 403), ("not_found", 404), ("github_timeout", 504)],
)
def test_github_outcomes_charge_nothing(env, github_code, status):
    service, github, billing, *_ = env
    github.error = GitHubError(github_code, retryable=github_code == "github_timeout")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    assert (error.value.status, error.value.error) == (status, github_code)
    assert billing.calls == []


def test_expected_head_mismatch_is_explicit(env):
    service, _, billing, *_ = env
    with pytest.raises(ReworkRiskError) as error:
        run(
            service.request_score(
                {**INPUTS, "expected_head_sha": "c" * 40}, caller=Caller(api_key_id="k")
            )
        )
    assert error.value.status == 409 and error.value.details["current_head_sha"] == HEAD
    assert billing.calls == []


@pytest.mark.parametrize(
    "inputs",
    [
        {"repo": "octo", "pr_number": 5},
        {"repo": "octo/hello", "pr_number": "5"},
        {"repo": "octo/hello", "pr_number": 5, "expected_head_sha": "abc"},
        {"repo": "octo/hello", "pr_number": 5, "diff": "..."},
    ],
)
def test_unsupported_input_is_422(env, inputs):
    service, *_ = env
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(inputs, caller=Caller(api_key_id="k")))
    assert (error.value.status, error.value.error) == (422, "unsupported_input")


def test_closed_pr_and_missing_model_and_billing_errors(env):
    service, github, billing, *_ = env
    github.resolved = replace(RESOLVED, state="MERGED")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, caller=Caller(api_key_id="k")))
    assert error.value.error == "pr_not_open"

    github.resolved = RESOLVED
    billing.error = UsageChargeError(402, "insufficient_funds", "No funds")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, caller=Caller(api_key_id="k")))
    assert (error.value.status, error.value.error) == (402, "insufficient_funds")

    def unloaded():
        raise ScoreError("model_unavailable", retryable=False)

    service._model_loader = unloaded
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, caller=Caller(api_key_id="k")))
    assert error.value.status == 503


def test_a_refused_request_leaves_nothing_to_score_after_a_restart(env):
    service, _, billing, _, _, factory = env
    billing.error = UsageChargeError(429, "usage_cap_exceeded", "Cap reached")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    assert (error.value.status, error.value.error) == (429, "usage_cap_exceeded")
    assert score_ids(factory) == []


def test_resume_queues_only_scores_someone_is_waiting_for(env):
    service, *_, factory = env
    run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    waited_for = score_ids(factory)
    with factory() as session:
        # Left by a request refused before billing ran first, or by a crash mid-request.
        session.add(
            ReworkRiskScore(
                repo="octo/hello",
                pr_number=6,
                head_sha="c" * 40,
                model_version=FakeModel.version,
                status="pending",
                as_of=service_module._now(),
            )
        )
        session.commit()
    queued: list = []
    service.enqueue = queued.append
    run(service._resume())
    assert queued == waited_for


@pytest.mark.parametrize("status_code", [None, 500, 503])
def test_an_auth_outage_is_a_retryable_503(env, status_code):
    service, _, billing, _, _, factory = env
    billing.error = UsageChargeError(status_code, "usage_charge_unreachable", "down")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    assert (error.value.status, error.value.error) == (503, "usage_charge_unreachable")
    assert error.value.details["retryable"] is True
    assert score_ids(factory) == []


def test_another_key_cannot_read_a_score(env):
    service, *_rest, factory = env
    _, body = run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    with pytest.raises(ReworkRiskError) as error:
        run(
            service.read_request(
                service_module.UUID(body["inference_log_id"]), Caller(api_key_id="k2")
            )
        )
    assert error.value.status == 404


class TestRoute:
    @pytest.fixture()
    def client(self, env, monkeypatch):
        service = env[0]
        monkeypatch.setattr(route, "get_rework_risk_service", lambda: service)
        app = FastAPI()
        app.add_exception_handler(RequestValidationError, validation_422_exception_handler)
        app.include_router(route.router)
        app.dependency_overrides[require_auth] = lambda: {"api_key_id": "k1", "user_id": "u1"}
        return TestClient(app)

    def test_disabled_route_answers_as_an_unknown_model(self, client, monkeypatch):
        monkeypatch.delenv("REWORK_RISK_ENABLED", raising=False)
        response = client.post("/api/v1/models/rework-risk/predict", json={"inputs": INPUTS})
        assert response.status_code == 404

    def test_pending_answer_tells_the_client_when_to_poll(self, client, monkeypatch, caplog):
        monkeypatch.setenv("REWORK_RISK_ENABLED", "true")
        response = client.post("/api/v1/models/rework-risk/predict", json={"inputs": INPUTS})
        assert response.status_code == 202 and response.headers["Retry-After"] == "5"
        body = response.json()
        polled = client.get(body["poll_url"])
        assert (
            polled.status_code == 202
            and polled.json()["inference_log_id"] == body["inference_log_id"]
        )
        assert not any(
            getattr(record, "event_type", None) == "rework_risk_rejection"
            for record in caplog.records
        )

    def test_errors_render_with_their_code(self, client, env, monkeypatch):
        monkeypatch.setenv("REWORK_RISK_ENABLED", "true")
        env[1].error = GitHubError("private_repository", retryable=False)
        response = client.post("/api/v1/models/rework-risk/predict", json={"inputs": INPUTS})
        assert response.status_code == 403 and response.json()["error"] == "private_repository"

    @pytest.mark.parametrize(
        ("scenario", "status", "reason"),
        [
            ("large", 422, "repository_too_large"),
            ("closed", 422, "pr_not_open"),
            ("bad_body", 422, "request_validation_failed"),
            ("no_model", 503, "model_unavailable"),
        ],
    )
    def test_logs_one_safe_rejection(
        self, client, env, monkeypatch, caplog, scenario, status, reason
    ):
        monkeypatch.setenv("REWORK_RISK_ENABLED", "true")
        body = {"inputs": INPUTS}
        if scenario == "large":
            env[1].resolved = replace(RESOLVED, disk_usage_kb=service_module.MAX_REPO_KB + 1)
        elif scenario == "closed":
            env[1].resolved = replace(RESOLVED, state="MERGED")
        elif scenario == "bad_body":
            body = {"inputs": "private-value"}
        else:

            def unloaded():
                raise ScoreError("model_unavailable", retryable=False)

            env[0]._model_loader = unloaded

        path = "/api/v1/models/rework-risk/predict"
        response = client.post(path, json=body, headers={"X-Request-ID": "test-request"})
        assert response.status_code == status
        (event,) = (
            json.loads(record.getMessage())
            for record in caplog.records
            if getattr(record, "event_type", None)
        )
        assert event["event_type"] == "rework_risk_rejection"
        assert event["request_id"] == "test-request"
        assert event["occurred_at"].endswith("+00:00")
        assert (event["http_status"], event["error_code"]) == (status, reason)
        assert (event["route_template"], event["method"], event["caller_class"]) == (
            path,
            "POST",
            "api_key",
        )
        assert "private-value" not in caplog.text
        assert INPUTS["repo"] not in caplog.text


# ------------------------------------------------------------- GitHub installations


def test_the_app_and_the_api_share_one_read_and_the_same_result(env):
    service, github, billing, scorer, logger, factory = env
    app, key = Caller(github_installation_id=42), Caller(api_key_id="k1")
    _, from_app = run(service.request_score(INPUTS, caller=app))
    _, from_api = run(service.request_score(INPUTS, caller=key))
    run(service.run_score(score_ids(factory)[0]))
    app_id = service_module.UUID(from_app["inference_log_id"])
    api_id = service_module.UUID(from_api["inference_log_id"])
    _, app_body = run(service.read_request(app_id, app))
    _, api_body = run(service.read_request(api_id, key))
    assert app_body["result"] == api_body["result"]
    assert app_body["head_sha"] == api_body["head_sha"]
    assert scorer.calls == 1 and github.captures == 1
    # Each pays as itself: never an API key and an installation on one charge.
    assert billing.identities == [(None, 42), ("k1", None)]
    assert sorted(entry["api_token_id"] for entry in logger.logged) == [
        "github_installation:42",
        "k1",
    ]


def test_a_caller_is_exactly_one_identity():
    for identity in ({}, {"api_key_id": "k", "github_installation_id": 1}):
        with pytest.raises(ValueError):
            Caller(**identity)


@pytest.mark.parametrize(
    "other",
    [
        Caller(github_installation_id=43),
        Caller(api_key_id="42"),
        Caller(api_key_id="github_installation:42"),
    ],
)
def test_only_the_same_installation_reads_its_score(env, other):
    service, *_ = env
    _, body = run(service.request_score(INPUTS, caller=Caller(github_installation_id=42)))
    with pytest.raises(ReworkRiskError) as error:
        run(service.read_request(service_module.UUID(body["inference_log_id"]), other))
    assert error.value.status == 404


class TestInstallationRoutes:
    BASE = "/api/v1/models/rework-risk/installations/42"
    TOKEN = {"Authorization": "Bearer site-token"}

    @pytest.fixture()
    def client(self, env, monkeypatch):
        monkeypatch.setattr(route, "get_rework_risk_service", lambda: env[0])
        monkeypatch.setenv("REWORK_RISK_ENABLED", "true")
        monkeypatch.setenv("REWORK_RISK_SERVICE_TOKEN", "site-token")
        app = FastAPI()
        app.include_router(route.router)
        app.include_router(route.installations)
        app.add_middleware(APIKeyAuthMiddleware)

        # Any other bearer token is a valid customer key.
        async def valid_key(self, api_key, client_ip=None):
            return ValidationResult(
                is_valid=True, user_id="u", key_id="k", service_id="prediction", scopes=[]
            )

        monkeypatch.setattr(APIKeyAuthMiddleware, "validate_with_auth_service", valid_key)
        return TestClient(app)

    def test_scores_and_polls_as_the_installation(self, client, env):
        response = client.post(f"{self.BASE}/scores", json={"inputs": INPUTS}, headers=self.TOKEN)
        assert response.status_code == 202 and response.headers["Retry-After"] == "5"
        poll = response.json()["poll_url"]
        assert poll.startswith(f"{self.BASE}/scores/")
        run(env[0].run_score(score_ids(env[5])[0]))
        polled = client.get(poll, headers=self.TOKEN)
        assert polled.status_code == 200 and polled.json()["status"] == "scored"
        other = poll.replace("/42/", "/43/")
        assert client.get(other, headers=self.TOKEN).status_code == 404
        assert env[2].identities == [(None, 42)]

    def test_enrols_and_withdraws(self, client, env):
        enrolled = client.put(self.BASE, json={"account_login": "acme"}, headers=self.TOKEN)
        assert enrolled.json() == {"installation_id": 42, "active": True}
        withdrawn = client.delete(self.BASE, headers=self.TOKEN)
        assert withdrawn.json() == {"installation_id": 42, "active": False}
        assert env[2].calls == [("link", 42), ("deactivate", 42)]

    def test_the_website_cannot_choose_the_payer(self, client):
        response = client.put(self.BASE, json={"organization_id": "x"}, headers=self.TOKEN)
        assert response.status_code == 422

    def test_withdrawal_works_while_scoring_is_off(self, client, monkeypatch):
        monkeypatch.setenv("REWORK_RISK_ENABLED", "false")
        assert client.delete(self.BASE, headers=self.TOKEN).status_code == 200
        response = client.post(f"{self.BASE}/scores", json={"inputs": INPUTS}, headers=self.TOKEN)
        assert response.status_code == 404

    @pytest.mark.parametrize(
        "path", ["/scores", "", "/scores/2a44c1ab-34bf-4731-b25f-27d686c78c15"]
    )
    @pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer hk_live_customer"}])
    def test_a_customer_key_cannot_act_for_an_installation(self, client, env, path, headers):
        methods = {"/scores": "POST", "": "PUT"}
        for url in (f"{self.BASE}{path}", f"{self.BASE}{path}".replace("inst", "%69nst")):
            response = client.request(
                methods.get(path, "GET"), url, json={"inputs": INPUTS}, headers=headers
            )
            assert response.status_code == 401
        assert env[2].calls == []

    def test_routes_are_closed_until_the_token_is_set(self, client, monkeypatch):
        monkeypatch.setenv("REWORK_RISK_SERVICE_TOKEN", "")
        for headers in ({"Authorization": "Bearer "}, self.TOKEN):
            assert client.put(self.BASE, json={}, headers=headers).status_code == 503

    def test_logs_installation_failures_without_path_values(self, client, env, monkeypatch, caplog):
        env[1].resolved = replace(RESOLVED, state="MERGED")
        response = client.post(f"{self.BASE}/scores", json={"inputs": INPUTS}, headers=self.TOKEN)
        assert response.status_code == 422
        monkeypatch.delenv("REWORK_RISK_SERVICE_TOKEN")
        assert (
            client.get(f"{self.BASE}/scores/private-score-id", headers=self.TOKEN).status_code
            == 503
        )
        events = [
            json.loads(record.getMessage())
            for record in caplog.records
            if getattr(record, "event_type", None) == "rework_risk_rejection"
        ]
        assert [(event["http_status"], event["error_code"]) for event in events] == [
            (422, "pr_not_open"),
            (503, "installation_auth_unconfigured"),
        ]
        assert events[1]["route_template"] == (
            "/api/v1/models/rework-risk/installations/{installation_id}/scores/{inference_log_id}"
        )
        assert all(event["caller_class"] == "installation" for event in events)
        assert "private-score-id" not in caplog.text
        assert "/installations/42" not in caplog.text
        assert "site-token" not in caplog.text

    def test_the_service_token_is_refused_without_the_middleware(self, env, monkeypatch):
        app = FastAPI()
        app.include_router(route.installations)
        assert TestClient(app).put(self.BASE, json={}, headers=self.TOKEN).status_code == 401

    @pytest.mark.parametrize(
        "code,error,expected",
        [
            (404, "installation_not_linked", 404),
            (409, "sponsored_usage_disabled", 409),
            (402, "promotional_budget_exhausted", 402),
            (429, "usage_cap_reached", 429),
            (None, "usage_charge_unreachable", 503),
        ],
    )
    def test_billing_refusals_keep_their_code_and_buy_nothing(
        self, client, env, code, error, expected
    ):
        env[2].error = UsageChargeError(code, error, "refused")
        response = client.post(f"{self.BASE}/scores", json={"inputs": INPUTS}, headers=self.TOKEN)
        assert response.status_code == expected and response.json()["error"] == error
        assert score_ids(env[5]) == []

    def test_a_full_cap_says_which_limit_and_nothing_internal(self, client, env):
        env[2].error = UsageChargeError(
            429,
            "usage_cap_reached",
            "cap",
            {
                "scope": "pull_request",
                "period": "total",
                "limit_count": 5,
                "cap_id": 3,
                "scope_key": "octo/hello#5",
            },
        )
        body = client.post(
            f"{self.BASE}/scores", json={"inputs": INPUTS}, headers=self.TOKEN
        ).json()
        assert (body["scope"], body["period"], body["limit_count"]) == ("pull_request", "total", 5)
        assert "cap_id" not in body and "scope_key" not in body
        assert "held_for_first_scores" not in body

    def test_a_rescore_held_back_near_the_limit_says_so(self, client, env):
        env[2].error = UsageChargeError(
            429,
            "usage_cap_reached",
            "cap",
            {"scope": "repo", "period": "day", "limit_count": 200, "held_for_first_scores": True},
        )
        body = client.post(
            f"{self.BASE}/scores", json={"inputs": INPUTS}, headers=self.TOKEN
        ).json()
        assert (body["limit_count"], body["held_for_first_scores"]) == (200, True)

    def test_bad_installation_ids_are_422(self, client):
        for bad in ("0", "-1", "abc", str(2**63)):
            url = self.BASE.replace("42", bad)
            assert client.put(url, json={}, headers=self.TOKEN).status_code == 422


def test_the_client_calls_the_auth_service_sponsorship_route():
    seen: list[tuple[str, str, bytes]] = []

    def auth_service(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        return httpx.Response(200, json={"is_active": request.method == "PUT"})

    client = UsageChargeClient("https://auth", "int", transport=httpx.MockTransport(auth_service))
    assert run(client.link_sponsored_installation(42, account_login="acme"))["is_active"]
    assert not run(client.deactivate_sponsored_installation(42))["is_active"]
    path = "/api/v1/usage-charges/installations/42/sponsorship"
    assert [(method, url) for method, url, _ in seen] == [("PUT", path), ("DELETE", path)]
    assert json.loads(seen[0][2]) == {"account_login": "acme"}


def test_a_score_queued_for_another_model_version_is_not_run(env):
    """A switch or a rollback must not store one model's score under the other's name."""
    service, _, billing, scorer, _, factory = env
    _, body = run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))

    class Switched(FakeModel):
        version = "rework-risk/0.3.0"

    service._model_loader = lambda: Switched()
    run(service.run_score(score_ids(factory)[0]))
    assert scorer.calls == 0
    assert billing.calls == [("authorize", "ch-0"), ("release", "ch-0")]
    status, again = run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    assert status == 202 and again["model_version"] == "rework-risk/0.3.0"


def test_a_provider_failure_charges_nothing_and_can_be_retried(env):
    service, _, billing, scorer, _, factory = env
    _, body = run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    scorer.raise_error = ScoreError("provider_unavailable", retryable=True)
    run(service.run_score(score_ids(factory)[0]))
    assert billing.calls == [("authorize", "ch-0"), ("release", "ch-0")]
    scorer.raise_error = None
    run(service.request_score(INPUTS, caller=Caller(api_key_id="k1")))
    run(service.run_score(score_ids(factory)[0]))
    assert billing.calls[-1] == ("commit", "ch-1")
