"""Rework Risk live scoring: request outcomes, shared scores and billing (HOK-3643)."""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.endpoints import rework_risk as route
from src.api.models.rework_risk_score import ReworkRiskScore, ReworkRiskScoreRequest
from src.api.services import rework_risk as service_module
from src.api.services.rework_risk import ReworkRiskError, ReworkRiskService
from src.api.services.usage_charges import UsageChargeError
from src.arbiter.rework_live.github import GitHubError, ResolvedPr
from src.arbiter.rework_live.scorer import LiveScore, ScoreError
from src.middleware.auth import require_auth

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

    async def resolve_pr(self, repo: str, number: int) -> ResolvedPr:
        if self.error:
            raise self.error
        return self.resolved

    async def capture_evidence(self, resolved: ResolvedPr) -> object:
        self.captures += 1
        return object()


class FakeBilling:
    """The auth service's ledger, reduced to per-payer dedup on subject_key."""

    configured = True

    def __init__(self) -> None:
        self.live: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.error: UsageChargeError | None = None
        self.issued = 0

    async def authorize(self, **kwargs: Any) -> dict[str, Any]:
        if self.error:
            raise self.error
        key = (kwargs["api_key_id"], kwargs["subject_key"])
        found = self.live.get(key)
        if found and found["status"] in ("reserved", "committed"):
            return {**found, "deduplicated": True}
        charge = {"id": f"ch-{self.issued}", "status": "reserved", "deduplicated": False}
        self.issued += 1
        self.live[key] = charge
        self.calls.append(("authorize", charge["id"]))
        return charge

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
    ReworkRiskScoreRequest.__table__.drop(engine, checkfirst=True)
    ReworkRiskScore.__table__.drop(engine, checkfirst=True)
    ReworkRiskScore.__table__.create(engine)
    ReworkRiskScoreRequest.__table__.create(engine)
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
    status, body = run(service.request_score(INPUTS, api_key_id="k1", user_id="u1"))
    assert status == 202 and body["status"] == "pending" and body["head_sha"] == HEAD
    run(service.run_score(score_ids(factory)[0]))
    status, body = run(service.read_request(service_module.UUID(body["inference_log_id"]), "k1"))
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
    run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    run(service.run_score(score_ids(factory)[0]))
    assert scorer.calls == 1 and github.captures == 1
    assert billing.calls == [("authorize", "ch-0"), ("commit", "ch-0")]


def test_two_callers_share_one_read_and_each_pay(env):
    service, _, billing, scorer, _, factory = env
    run(service.request_score(INPUTS, api_key_id="app", user_id=None))
    run(service.request_score(INPUTS, api_key_id="api", user_id=None))
    run(service.run_score(score_ids(factory)[0]))
    status, _ = run(service.request_score(INPUTS, api_key_id="late", user_id=None))
    assert status == 200 and scorer.calls == 1
    assert sorted(c for c in billing.calls if c[0] == "commit") == [
        ("commit", "ch-0"),
        ("commit", "ch-1"),
        ("commit", "ch-2"),
    ]


def test_abstention_releases_the_reservation(env):
    service, _, billing, scorer, _, factory = env
    scorer.status = "abstained"
    run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    run(service.run_score(score_ids(factory)[0]))
    assert billing.calls == [("authorize", "ch-0"), ("release", "ch-0")]


def test_upstream_timeout_releases_and_a_retry_scores_again(env):
    service, _, billing, scorer, _, factory = env
    scorer.raise_error = ScoreError("reader_unavailable", retryable=True)
    _, body = run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    run(service.run_score(score_ids(factory)[0]))
    status, polled = run(service.read_request(service_module.UUID(body["inference_log_id"]), "k1"))
    assert status == 202 and polled["last_error"] == "reader_unavailable"
    assert billing.calls[-1] == ("release", "ch-0")

    scorer.raise_error = None
    status, _ = run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    assert status == 202
    run(service.run_score(score_ids(factory)[0]))
    assert scorer.calls == 2 and billing.calls[-1] == ("commit", "ch-1")


def test_a_permanent_failure_is_reported_and_not_charged(env):
    service, _, billing, scorer, _, factory = env
    scorer.raise_error = ScoreError("diff_unavailable", retryable=False)
    run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    run(service.run_score(score_ids(factory)[0]))
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, api_key_id="k2", user_id=None))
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
        run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    assert (error.value.status, error.value.error) == (status, github_code)
    assert billing.calls == []


def test_expected_head_mismatch_is_explicit(env):
    service, _, billing, *_ = env
    with pytest.raises(ReworkRiskError) as error:
        run(
            service.request_score(
                {**INPUTS, "expected_head_sha": "c" * 40}, api_key_id="k", user_id=None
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
        run(service.request_score(inputs, api_key_id="k", user_id=None))
    assert (error.value.status, error.value.error) == (422, "unsupported_input")


def test_closed_pr_and_missing_model_and_billing_errors(env):
    service, github, billing, *_ = env
    github.resolved = replace(RESOLVED, state="MERGED")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, api_key_id="k", user_id=None))
    assert error.value.error == "pr_not_open"

    github.resolved = RESOLVED
    billing.error = UsageChargeError(402, "insufficient_funds", "No funds")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, api_key_id="k", user_id=None))
    assert (error.value.status, error.value.error) == (402, "insufficient_funds")

    def unloaded():
        raise ScoreError("model_unavailable", retryable=False)

    service._model_loader = unloaded
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, api_key_id="k", user_id=None))
    assert error.value.status == 503


def test_a_refused_request_leaves_nothing_to_score_after_a_restart(env):
    service, _, billing, _, _, factory = env
    billing.error = UsageChargeError(429, "usage_cap_exceeded", "Cap reached")
    with pytest.raises(ReworkRiskError) as error:
        run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    assert (error.value.status, error.value.error) == (429, "usage_cap_exceeded")
    assert score_ids(factory) == []


def test_resume_queues_only_scores_someone_is_waiting_for(env):
    service, *_, factory = env
    run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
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
        run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    assert (error.value.status, error.value.error) == (503, "usage_charge_unreachable")
    assert error.value.details["retryable"] is True
    assert score_ids(factory) == []


def test_another_key_cannot_read_a_score(env):
    service, *_rest, factory = env
    _, body = run(service.request_score(INPUTS, api_key_id="k1", user_id=None))
    with pytest.raises(ReworkRiskError) as error:
        run(service.read_request(service_module.UUID(body["inference_log_id"]), "k2"))
    assert error.value.status == 404


class TestRoute:
    @pytest.fixture()
    def client(self, env, monkeypatch):
        service = env[0]
        monkeypatch.setattr(route, "get_rework_risk_service", lambda: service)
        app = FastAPI()
        app.include_router(route.router)
        app.dependency_overrides[require_auth] = lambda: {"api_key_id": "k1", "user_id": "u1"}
        return TestClient(app)

    def test_disabled_route_answers_as_an_unknown_model(self, client, monkeypatch):
        monkeypatch.delenv("REWORK_RISK_ENABLED", raising=False)
        response = client.post("/api/v1/models/rework-risk/predict", json={"inputs": INPUTS})
        assert response.status_code == 404

    def test_pending_answer_tells_the_client_when_to_poll(self, client, monkeypatch):
        monkeypatch.setenv("REWORK_RISK_ENABLED", "true")
        response = client.post("/api/v1/models/rework-risk/predict", json={"inputs": INPUTS})
        assert response.status_code == 202 and response.headers["Retry-After"] == "5"
        body = response.json()
        polled = client.get(body["poll_url"])
        assert (
            polled.status_code == 202
            and polled.json()["inference_log_id"] == body["inference_log_id"]
        )

    def test_errors_render_with_their_code(self, client, env, monkeypatch):
        monkeypatch.setenv("REWORK_RISK_ENABLED", "true")
        env[1].error = GitHubError("private_repository", retryable=False)
        response = client.post("/api/v1/models/rework-risk/predict", json={"inputs": INPUTS})
        assert response.status_code == 403 and response.json()["error"] == "private_repository"
