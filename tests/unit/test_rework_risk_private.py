"""Private repos through the GitHub App, after a consent check (HOK-3734).

GitHub is a fake behind ``httpx.MockTransport``: it mints installation tokens
for the repos each installation has, and answers GraphQL only for the repo a
token was minted for. The real token, GitHub and service code run against it,
and every request it sees is recorded, so a test can show that none was made.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.endpoints import rework_risk as route
from src.api.models.rework_risk_score import (
    ReworkRiskConsent,
    ReworkRiskScore,
    ReworkRiskScoreRequest,
    ReworkTrainingGrant,
)
from src.api.services.rework_risk import (
    Caller,
    ConsentClaim,
    ReworkRiskError,
    ReworkRiskService,
)
from src.arbiter import rework_consent
from src.arbiter.rework_live import clones as clones_module
from src.arbiter.rework_live.clones import PrivateCloneCache
from src.arbiter.rework_live.github import GitHubClient, GitHubError
from src.arbiter.rework_live.github_app import GitHubAppTokens
from src.arbiter.rework_live.scorer import LiveScore
from src.middleware.auth import APIKeyAuthMiddleware
from tests.unit.test_rework_risk_service import FakeBilling, FakeLogger, FakeModel, run

HEAD = "a" * 40
TIP = "b" * 40
VERSION = rework_consent.CURRENT_DISCLOSURE_VERSION
# Text that must never be kept or logged for a private PR.
SECRETS = ("SECRET-TITLE-7f3a", "SECRET-BODY-91c2", "SECRET-COMMIT-55d0", "SECRET-REVIEWER-0b1e")
SHARED_TOKEN = "shared-public-token"  # noqa: S105 - a test value
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
).decode()

# installation -> the repos it has; repo -> private?
INSTALLATIONS = {1: ["acme/secret", "acme/open"], 2: ["other/thing"]}
PRIVATE = {"acme/secret": True, "acme/open": False, "other/thing": True}


def _page(nodes):
    return {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}


class FakeGitHubServer:
    """GitHub's token and GraphQL endpoints, for the installations above."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.tokens: dict[str, str] = {SHARED_TOKEN: "*"}  # token -> the one repo it reads
        self.minted: list[tuple[int, list[str], dict]] = []
        self.graphql_tokens: list[str] = []  # the token each GraphQL read used
        self.mint_status: int | None = None  # set to make every mint fail

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def graphql_requests(self) -> list[str]:
        return [body for path, body in self.requests if path == "/graphql"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        self.requests.append((request.url.path, body))
        auth = request.headers.get("authorization", "")
        if request.url.path.startswith("/app/installations/"):
            return self._mint(request, auth, json.loads(body))
        return self._graphql(auth.removeprefix("Bearer "), json.loads(body))

    def _mint(self, request: httpx.Request, auth: str, body: dict) -> httpx.Response:
        jwt = auth.removeprefix("Bearer ")
        header, claims, signature = jwt.split(".")
        pad = lambda part: base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))  # noqa: E731
        KEY.public_key().verify(
            pad(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        assert json.loads(pad(claims))["iss"] == "123"
        installation = int(request.url.path.split("/")[3])
        if self.mint_status is not None:
            return httpx.Response(self.mint_status, json={"message": "failed"})
        self.minted.append((installation, body["repositories"], body["permissions"]))
        owned = [
            r
            for r in INSTALLATIONS.get(installation, [])
            if r.split("/")[1] in body["repositories"]
        ]
        if installation not in INSTALLATIONS:
            return httpx.Response(404, json={"message": "Not Found"})
        if not owned:
            return httpx.Response(
                422,
                json={"message": "A repository does not exist or is not accessible"},
            )
        token = f"ghs_{installation}_{owned[0]}"
        self.tokens[token] = owned[0]
        expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        return httpx.Response(
            201,
            json={
                "token": token,
                "expires_at": expires,
                "repositories": [{"full_name": owned[0], "private": PRIVATE[owned[0]]}],
            },
        )

    def _graphql(self, token: str, body: dict) -> httpx.Response:
        variables = body["variables"]
        repo = f"{variables['owner']}/{variables['name']}"
        self.graphql_tokens.append(token)
        allowed = self.tokens.get(token)
        # A token reads its one repo. The shared token reads everything, as a PAT with access would.
        if allowed is None or (allowed != "*" and allowed != repo):
            return httpx.Response(
                200, json={"errors": [{"type": "NOT_FOUND"}], "data": {"repository": None}}
            )
        query = body["query"]
        if "isPrivate" in query:
            data = {
                "isPrivate": PRIVATE[repo],
                "visibility": "PRIVATE" if PRIVATE[repo] else "PUBLIC",
                "diskUsage": 10,
                "defaultBranchRef": {"name": "main", "target": {"oid": TIP}},
                "pullRequest": {
                    "number": 5,
                    "state": "OPEN",
                    "isDraft": False,
                    "createdAt": "2026-12-01T00:00:00Z",
                    "headRefOid": HEAD,
                    "baseRefName": "main",
                    "author": {"login": "dev", "__typename": "User"},
                },
            }
        elif "timelineItems" in query:
            data = {"pr": {"number": 5, "timelineItems": _page([])}}
        else:
            data = {
                "pr": {
                    "number": 5,
                    "createdAt": "2026-12-01T00:00:00Z",
                    "mergedAt": None,
                    "title": SECRETS[0],
                    "body": SECRETS[1],
                    "headRefName": "feature",
                    "headRefOid": HEAD,
                    "reviews": _page(
                        [
                            {
                                "id": "r1",
                                "state": "APPROVED",
                                "submittedAt": None,
                                "author": {"login": SECRETS[3]},
                            }
                        ]
                    ),
                    "userContentEdits": _page([]),
                    "commits": _page(
                        [
                            {
                                "commit": {
                                    "oid": HEAD,
                                    "message": SECRETS[2],
                                    "author": {"name": "Dev", "email": "d@x.io", "user": None},
                                }
                            }
                        ]
                    ),
                }
            }
        return httpx.Response(200, json={"data": {"repository": data}})


class PrivateClones:
    """Stands in for a private clone: records the token and that it was deleted."""

    made: list[PrivateClones] = []

    def __init__(self, token: str) -> None:
        self.token = token
        self.closed = False
        PrivateClones.made.append(self)

    def close(self) -> None:
        self.closed = True


class TextReadingScorer:
    """Reads the PR's text, as the real model does, and returns only a score."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, Any]] = []
        self.crash = False

    def __call__(self, resolved, evidence, *, as_of, clones) -> LiveScore:
        self.seen.append((evidence.title, clones))
        if self.crash:
            raise RuntimeError(f"could not read {evidence.title} {evidence.body}")
        return LiveScore(
            result={"score_status": "scored", "probability": 0.4, "risk_band": "top_decile"},
            billable=True,
            provider_cost_usd=0.01,
        )


@pytest.fixture()
def world():
    url = os.getenv("REWORK_RISK_TEST_DATABASE_URL")
    engine = (
        create_engine(url)
        if url
        else create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
    )
    for table in (ReworkRiskScoreRequest, ReworkRiskScore, ReworkRiskConsent, ReworkTrainingGrant):
        table.__table__.drop(engine, checkfirst=True)
    for table in (ReworkRiskConsent, ReworkTrainingGrant, ReworkRiskScore, ReworkRiskScoreRequest):
        table.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    github = FakeGitHubServer()
    transport = github.transport()
    scorer, logger = TextReadingScorer(), FakeLogger()
    PrivateClones.made = []
    service = ReworkRiskService(
        session_factory=factory,
        github=GitHubClient(SHARED_TOKEN, transport=transport),
        billing=FakeBilling(),
        clones=object(),
        scorer=scorer,
        model_loader=lambda: FakeModel(),
        contributor_logger=logger,
        app_tokens=GitHubAppTokens("123", PEM, transport=transport),
        private_clones=PrivateClones,
    )
    service.enqueue = lambda score_id: None
    return service, github, scorer, logger, factory


def consent_for(service, installation=1, repo="acme/secret") -> UUID:
    body = run(
        service.record_consent(
            installation, repo=repo, disclosure_version=VERSION, consented_by="admin-login"
        )
    )
    return UUID(body["consent_id"])


def score_ids(factory) -> list:
    with factory() as session:
        return [row.id for row in session.query(ReworkRiskScore)]


def everything_stored(factory) -> str:
    """Every value in every Rework Risk table, as text."""
    with factory() as session:
        rows = [
            *session.query(ReworkRiskScore),
            *session.query(ReworkRiskScoreRequest),
            *session.query(ReworkRiskConsent),
        ]
        return repr([{c.name: getattr(r, c.name) for c in r.__table__.columns} for r in rows])


def private_score(service, installation=1, repo="acme/secret", consent=None):
    claim = ConsentClaim(consent, VERSION) if consent else None
    return run(
        service.request_score(
            {"repo": repo, "pr_number": 5},
            caller=Caller(github_installation_id=installation),
            consent=claim,
        )
    )


# ---------------------------------------------------------------- acceptance 1


def test_a_private_repo_with_consent_gets_a_score(world):
    service, github, scorer, logger, factory = world
    consent = consent_for(service)
    status, body = private_score(service, consent=consent)
    assert status == 202
    run(service.run_score(score_ids(factory)[0]))
    status, polled = run(
        service.read_request(UUID(body["inference_log_id"]), Caller(github_installation_id=1))
    )
    assert status == 200 and polled["status"] == "scored"
    assert polled["result"]["probability"] == 0.4
    # The installation's token, for this repo only, with contents to clone it.
    assert {(i, tuple(r)) for i, r, _ in github.minted} == {(1, ("secret",))}
    assert all(p.get("contents") == "read" for _, _, p in github.minted)
    # The PR was read and scored through a private clone that was deleted afterwards.
    [(title, clone)] = scorer.seen
    assert title == SECRETS[0] and isinstance(clone, PrivateClones)
    assert clone.token == "ghs_1_acme/secret" and clone.closed
    with factory() as session:
        assert session.query(ReworkRiskScoreRequest).one().consent_id == consent


@pytest.mark.parametrize(
    "case,reason",
    [
        ("unknown", "unknown"),
        ("other_installation", "unknown"),
        ("withdrawn", "withdrawn"),
        ("other_repo", "repo_mismatch"),
        ("old_disclosure", "disclosure_outdated"),
        ("claimed_other_version", "disclosure_mismatch"),
    ],
)
def test_without_a_consent_that_holds_no_github_request_is_made(world, case, reason):
    service, github, scorer, _, factory = world
    claimed = VERSION
    if case == "unknown":
        consent = uuid4()
    elif case == "other_installation":
        consent = consent_for(service, installation=2)
    elif case == "withdrawn":
        consent = consent_for(service)
        run(service.withdraw_consent(1, consent))
    elif case == "other_repo":
        consent = consent_for(service, repo="acme/open")
    elif case == "old_disclosure":
        consent = consent_for(service)
        with factory() as session:
            session.get(ReworkRiskConsent, consent).disclosure_version = "2026-01-01"
            session.commit()
    else:
        consent = consent_for(service)
        claimed = "2026-01-01"
    with pytest.raises(ReworkRiskError) as error:
        run(
            service.request_score(
                {"repo": "acme/secret", "pr_number": 5},
                caller=Caller(github_installation_id=1),
                consent=ConsentClaim(consent, claimed),
            )
        )
    assert error.value.status == 403 and error.value.error == "consent_required"
    assert error.value.details == {"reason": reason, "disclosure_version": VERSION}
    assert github.requests == []  # not a token, not a GraphQL read
    assert score_ids(factory) == [] and scorer.seen == []


def test_a_private_repo_sent_without_consent_is_refused_before_any_pr_text(world):
    """The website did not say the repo is private: only its visibility is read."""
    service, github, scorer, _, factory = world
    with pytest.raises(ReworkRiskError) as error:
        private_score(service)
    assert error.value.error == "consent_required"
    assert error.value.details["reason"] == "missing"
    # One read of identity and visibility, with a token that cannot clone.
    [query] = github.graphql_requests()
    assert "isPrivate" in query and "title" not in query
    assert [p for _, _, p in github.minted] == [{"metadata": "read", "pull_requests": "read"}]
    assert score_ids(factory) == []


def test_a_consent_withdrawn_while_queued_stops_the_read(world):
    service, github, scorer, _, factory = world
    consent = consent_for(service)
    private_score(service, consent=consent)
    run(service.withdraw_consent(1, consent))
    before = len(github.graphql_requests())
    run(service.run_score(score_ids(factory)[0]))
    with factory() as session:
        row = session.query(ReworkRiskScore).one()
        assert (row.status, row.error_code, row.retryable) == ("failed", "consent_required", False)
    # Only visibility was read again; never the PR's text.
    assert all("title" not in q for q in github.graphql_requests()[before:])
    assert scorer.seen == []
    assert service.billing.calls[-1][0] == "release"


# ---------------------------------------------------------------- acceptance 2


def test_one_installation_cannot_read_another_installations_repo(world):
    service, github, scorer, _, factory = world
    # Installation 2 even holds a consent naming acme/secret: GitHub still refuses the token.
    consent = consent_for(service, installation=2)
    with pytest.raises(ReworkRiskError) as error:
        private_score(service, installation=2, consent=consent)
    assert (error.value.status, error.value.error) == (404, "repository_not_accessible")
    assert github.graphql_requests() == [] and score_ids(factory) == []


def test_a_token_minted_for_one_installation_is_never_reused_for_another():
    github = FakeGitHubServer()
    tokens = GitHubAppTokens("123", PEM, transport=github.transport())
    first = run(tokens.token(1, "acme/secret"))
    assert run(tokens.token(1, "ACME/secret")) == first  # cached for the same pair
    with pytest.raises(GitHubError) as error:
        run(tokens.token(2, "acme/secret"))
    assert error.value.code == "repository_not_accessible"
    # And the first token reads only its own repo.
    reader = GitHubClient(first, transport=github.transport(), allow_private=True)
    with pytest.raises(GitHubError) as error:
        run(reader.resolve_pr("other/thing", 5))
    assert error.value.code == "not_found"


def test_a_token_that_covers_other_repos_is_refused():
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                "token": "t",
                "expires_at": "2099-01-01T00:00:00Z",
                "repositories": [{"full_name": "acme/secret"}, {"full_name": "acme/open"}],
            },
        )

    tokens = GitHubAppTokens("123", PEM, transport=httpx.MockTransport(answer))
    with pytest.raises(GitHubError) as error:
        run(tokens.token(1, "acme/secret"))
    assert error.value.code == "repository_not_accessible"


UNSET_APPS = [("unset", "unset"), ("", PEM), ("123", "not a key")]


def unset_app(service, github, app_id="unset", key="unset"):
    service.app_tokens = GitHubAppTokens(app_id, key, transport=github.transport())


@pytest.mark.parametrize("app_id,key", UNSET_APPS, ids=["placeholder", "no_id", "bad_key"])
def test_an_unset_app_keeps_public_installation_scoring_on_the_shared_token(world, app_id, key):
    """Deploying before the App's secrets are set must not break what works today."""
    service, github, scorer, _, factory = world
    unset_app(service, github, app_id, key)
    status, _ = run(
        service.request_score(
            {"repo": "acme/open", "pr_number": 5}, caller=Caller(github_installation_id=1)
        )
    )
    assert status == 202
    run(service.run_score(score_ids(factory)[0]))
    with factory() as session:
        assert session.query(ReworkRiskScore).one().status == "scored"
    assert github.minted == [] and set(github.graphql_tokens) == {SHARED_TOKEN}
    assert len(scorer.seen) == 1 and PrivateClones.made == []


@pytest.mark.parametrize("app_id,key", UNSET_APPS, ids=["placeholder", "no_id", "bad_key"])
def test_an_unset_app_refuses_private_repos(world, app_id, key):
    service, github, scorer, _, factory = world
    consent = consent_for(service)
    unset_app(service, github, app_id, key)
    with pytest.raises(ReworkRiskError) as error:
        private_score(service, consent=consent)
    assert (error.value.status, error.value.error) == (503, "github_app_unconfigured")
    assert github.requests == []  # the shared token never reads a consented private repo
    # Without consent, the shared token reads visibility only, and the answer is unchanged.
    with pytest.raises(ReworkRiskError) as error:
        private_score(service)
    assert error.value.error == "consent_required"
    assert all("title" not in q for q in github.graphql_requests())
    assert score_ids(factory) == [] and scorer.seen == []


@pytest.mark.parametrize("status", [500, 401, 403])
def test_a_failed_mint_reads_a_public_repo_with_the_shared_token(world, status):
    service, github, scorer, _, factory = world
    github.mint_status = status
    status_code, _ = run(
        service.request_score(
            {"repo": "acme/open", "pr_number": 5}, caller=Caller(github_installation_id=1)
        )
    )
    assert status_code == 202
    run(service.run_score(score_ids(factory)[0]))
    with factory() as session:
        assert session.query(ReworkRiskScore).one().status == "scored"
    assert set(github.graphql_tokens) == {SHARED_TOKEN}


def test_a_failed_mint_never_falls_back_for_a_consented_private_repo(world):
    service, github, scorer, _, factory = world
    consent = consent_for(service)
    github.mint_status = 500
    with pytest.raises(ReworkRiskError) as error:
        private_score(service, consent=consent)
    assert (error.value.status, error.value.error) == (503, "github_unavailable")
    assert github.graphql_requests() == []


def test_the_worker_falls_back_too_but_not_for_a_private_repo(world):
    """The App's secrets were cleared between the request and the job."""
    service, github, scorer, _, factory = world
    run(
        service.request_score(
            {"repo": "acme/open", "pr_number": 5}, caller=Caller(github_installation_id=1)
        )
    )
    consent = consent_for(service)
    private_score(service, consent=consent)
    unset_app(service, github)
    before = len(github.graphql_requests())
    for score_id in score_ids(factory):
        run(service.run_score(score_id))
    with factory() as session:
        rows = {r.repo: (r.status, r.error_code) for r in session.query(ReworkRiskScore)}
    assert rows == {
        "acme/open": ("scored", None),
        "acme/secret": ("failed", "github_app_unconfigured"),
    }
    assert all("title" not in q for q in github.graphql_requests()[before:] if "secret" in q)
    assert [title for title, _ in scorer.seen] == [SECRETS[0]]  # the public PR's fake text
    assert PrivateClones.made == []


def test_a_key_with_escaped_newlines_is_read():
    assert GitHubAppTokens("123", PEM.replace("\n", "\\n")).configured


# ---------------------------------------------------------------- acceptance 3


def test_public_scoring_through_an_installation_uses_its_own_token(world):
    service, github, scorer, _, factory = world
    status, _ = run(
        service.request_score(
            {"repo": "acme/open", "pr_number": 5}, caller=Caller(github_installation_id=1)
        )
    )
    assert status == 202
    run(service.run_score(score_ids(factory)[0]))
    with factory() as session:
        assert session.query(ReworkRiskScore).one().status == "scored"
    assert [p for _, _, p in github.minted] == [{"metadata": "read", "pull_requests": "read"}]
    [(_, clones)] = scorer.seen
    assert clones is service.clones  # a public repo uses the shared clone cache
    assert PrivateClones.made == []


def test_api_keys_still_get_private_repository_for_private_repos(world):
    service, github, *_ = world
    with pytest.raises(ReworkRiskError) as error:
        run(
            service.request_score(
                {"repo": "acme/secret", "pr_number": 5}, caller=Caller(api_key_id="k1")
            )
        )
    assert (error.value.status, error.value.error) == (403, "private_repository")
    assert github.minted == []  # API keys never get an installation token
    with pytest.raises(ReworkRiskError) as error:
        run(
            service.request_score(
                {"repo": "acme/secret", "pr_number": 5},
                caller=Caller(api_key_id="k1"),
                consent=ConsentClaim(uuid4(), VERSION),
            )
        )
    assert error.value.status == 422


def test_api_keys_read_public_repos_with_the_shared_token(world):
    service, github, scorer, _, factory = world
    run(
        service.request_score({"repo": "acme/open", "pr_number": 5}, caller=Caller(api_key_id="k1"))
    )
    run(service.run_score(score_ids(factory)[0]))
    assert github.minted == [] and len(scorer.seen) == 1


# ---------------------------------------------------------------- acceptance 4


def test_a_private_score_keeps_and_logs_no_pr_text(world, caplog):
    service, github, scorer, logger, factory = world
    caplog.set_level(logging.DEBUG)
    consent = consent_for(service)
    _, body = private_score(service, consent=consent)
    run(service.run_score(score_ids(factory)[0]))
    _, polled = run(
        service.read_request(UUID(body["inference_log_id"]), Caller(github_installation_id=1))
    )
    assert polled["status"] == "scored" and scorer.seen  # the text was read, to score it
    kept = caplog.text + everything_stored(factory) + repr(logger.logged) + json.dumps(polled)
    assert not [s for s in SECRETS if s in kept]


def test_a_private_score_that_crashes_keeps_and_logs_no_pr_text(world, caplog):
    service, github, scorer, logger, factory = world
    caplog.set_level(logging.DEBUG)
    scorer.crash = True
    consent = consent_for(service)
    _, body = private_score(service, consent=consent)
    run(service.run_score(score_ids(factory)[0]))
    with factory() as session:
        row = session.query(ReworkRiskScore).one()
        assert (row.status, row.error_code) == ("failed", "score_failed")
    assert "RuntimeError" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    kept = caplog.text + everything_stored(factory) + repr(logger.logged)
    assert not [s for s in SECRETS if s in kept]
    assert PrivateClones.made[0].closed


# ---------------------------------------------------------------- routes


class TestConsentRoutes:
    BASE = "/api/v1/models/rework-risk/installations/1"
    TOKEN = {"Authorization": "Bearer site-token"}

    @pytest.fixture()
    def client(self, world, monkeypatch):
        monkeypatch.setattr(route, "get_rework_risk_service", lambda: world[0])
        monkeypatch.setenv("REWORK_RISK_ENABLED", "true")
        monkeypatch.setenv("REWORK_RISK_SERVICE_TOKEN", "site-token")
        app = FastAPI()
        app.include_router(route.router)
        app.include_router(route.installations)
        app.add_middleware(APIKeyAuthMiddleware)
        return TestClient(app)

    def test_record_score_and_withdraw(self, client, world):
        made = client.post(
            f"{self.BASE}/consents",
            headers=self.TOKEN,
            json={
                "repo": "acme/secret",
                "disclosure_version": VERSION,
                "consented_by": "admin",
                "consented_at": "2026-12-18T10:00:00Z",
            },
        )
        assert made.status_code == 201
        consent_id = made.json()["consent_id"]
        assert made.json()["withdrawn_at"] is None
        scored = client.post(
            f"{self.BASE}/scores",
            headers=self.TOKEN,
            json={
                "inputs": {"repo": "acme/secret", "pr_number": 5},
                "consent": {"id": consent_id, "disclosure_version": VERSION},
            },
        )
        assert scored.status_code == 202
        gone = client.delete(f"{self.BASE}/consents/{consent_id}", headers=self.TOKEN)
        assert gone.status_code == 200 and gone.json()["withdrawn_at"]
        again = client.delete(f"{self.BASE}/consents/{consent_id}", headers=self.TOKEN)
        assert again.status_code == 200
        refused = client.post(
            f"{self.BASE}/scores",
            headers=self.TOKEN,
            json={
                "inputs": {"repo": "acme/secret", "pr_number": 5},
                "consent": {"id": consent_id, "disclosure_version": VERSION},
            },
        )
        assert refused.status_code == 403
        assert refused.json()["error"] == "consent_required"
        assert refused.json()["reason"] == "withdrawn"
        other = client.delete(
            f"/api/v1/models/rework-risk/installations/2/consents/{consent_id}", headers=self.TOKEN
        )
        assert other.status_code == 404 and other.json()["error"] == "consent_not_found"

    def test_only_the_current_disclosure_is_recorded(self, client, world):
        response = client.post(
            f"{self.BASE}/consents",
            headers=self.TOKEN,
            json={
                "repo": "acme/secret",
                "disclosure_version": "2026-01-01",
                "consented_by": "admin",
            },
        )
        assert response.status_code == 409
        assert response.json() == {
            "error": "disclosure_outdated",
            "message": "Consent must be to the current disclosure",
            "disclosure_version": VERSION,
        }
        for bad in (
            {"repo": "not a repo", "disclosure_version": VERSION, "consented_by": "a"},
            {"repo": "acme/secret", "disclosure_version": VERSION},
        ):
            assert (
                client.post(f"{self.BASE}/consents", headers=self.TOKEN, json=bad).status_code
                == 422
            )

    def test_a_customer_key_cannot_record_consent(self, client, world):
        response = client.post(
            f"{self.BASE}/consents",
            json={
                "repo": "acme/secret",
                "disclosure_version": VERSION,
                "consented_by": "admin",
            },
            headers={"Authorization": "Bearer hk_live_customer"},
        )
        assert response.status_code == 401

    def test_consent_can_be_withdrawn_while_scoring_is_off(self, client, world, monkeypatch):
        consent = consent_for(world[0])
        monkeypatch.setenv("REWORK_RISK_ENABLED", "false")
        response = client.delete(f"{self.BASE}/consents/{consent}", headers=self.TOKEN)
        assert response.status_code == 200


# ---------------------------------------------------------------- private clones


def test_a_private_clone_keeps_the_token_off_the_command_line(monkeypatch):
    calls: list[tuple[list[str], dict | None]] = []

    def fake_run(args, timeout, cwd=None, extra_env=None):
        calls.append((args, extra_env))
        if args[0] == "clone":
            git_dir = Path(args[-1])
            git_dir.mkdir(parents=True)
            (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
            (git_dir / "config").write_text("[core]\n\tbare = true\n")
        return b""

    monkeypatch.setattr(clones_module, "_run", fake_run)
    cache = PrivateCloneCache("ghs_secret_token")
    root = cache.root
    assert root.name.startswith("rework-risk-private-")
    with cache.locked("acme/secret") as git_dir:
        cache.refresh("acme/secret", git_dir, ("main",), 5)
        config = (git_dir / "config").read_text()
    assert all("ghs_secret_token" not in " ".join(args) for args, _ in calls)
    basic = base64.b64encode(b"x-access-token:ghs_secret_token").decode()
    assert calls[0][1]["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {basic}"
    assert calls[1][1] is None  # the fetch reads the clone's own config
    assert f"extraheader = Authorization: Basic {basic}" in config
    cache.close()
    assert not root.exists()
