"""Training grants, from a free score to a training run and back (HOK-3646).

The PR text comes from a fake GitHub and a real git repo. Set
``REWORK_RISK_TEST_DATABASE_URL`` to run on Postgres, which also runs the race.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api.endpoints import rework_risk as route
from src.api.models.rework_risk_score import (
    ReworkRiskConsent,
    ReworkRiskScore,
    ReworkRiskScoreRequest,
    ReworkTrainingContribution,
    ReworkTrainingGrant,
    ReworkTrainingUse,
)
from src.api.services import rework_training as rt
from src.api.services.rework_risk import Caller, ReworkRiskError, ReworkRiskService
from src.api.services.usage_charges import UsageChargeError
from src.arbiter.rework_live.clones import PrivateCloneCache
from src.arbiter.rework_live.github import GitHubClient, GitHubError
from src.arbiter.rework_live.scorer import LiveScore
from src.middleware.auth import APIKeyAuthMiddleware
from tests.unit.test_rework_risk_service import FakeBilling, FakeLogger, FakeModel, run

REPO = "Acme/Secret"
START = datetime(2026, 12, 1, tzinfo=timezone.utc)
SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2"
TABLES = (
    ReworkRiskConsent,
    ReworkTrainingGrant,
    ReworkRiskScore,
    ReworkRiskScoreRequest,
    ReworkTrainingContribution,
    ReworkTrainingUse,
)
POSTGRES = os.getenv("REWORK_RISK_TEST_DATABASE_URL")


def iso(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


class Bucket:
    """The training bucket, in memory."""

    def __init__(self) -> None:
        self.objects = {rt.HELD_OUT_KEY: json.dumps([rt.repo_digest("other/heldout")]).encode()}
        self.broken = False
        self.on_put = lambda: None

    def put(self, key, body):
        self.on_put()
        self.objects[key] = body

    def get(self, key):
        return self.objects.get(key)

    def delete(self, key):
        if self.broken:
            raise ConnectionError("s3 is down")
        self.objects.pop(key, None)

    def contributed(self) -> list[dict]:
        return [json.loads(v) for k, v in self.objects.items() if k.startswith("contributions/")]


class Tokens:
    """Mints a token, unless the App lacks the Issues permission."""

    issues_allowed = True
    asked: list[bool]

    def __init__(self) -> None:
        self.asked = []

    async def token(self, installation_id, repo, *, contents=False, issues=False):
        self.asked.append(issues)
        if issues and not self.issues_allowed:
            raise GitHubError("repository_not_accessible", retryable=False)
        return f"token-{installation_id}"


class World:
    """One repo with PR #5, and everything the service needs around it."""

    def __init__(self, tmp_path, factory) -> None:
        self.now = START
        self.factory = factory
        self.bucket = Bucket()
        self.tokens = Tokens()
        self.git_dir = tmp_path / "origin"
        self.commits = self._make_repo()
        self.pr = {
            "state": "OPEN",
            "mergedAt": None,
            "headRefOid": self.commits["head"],
            "baseRefName": "main",
            "author": {"login": "dev", "__typename": "User"},
        }
        self.later: list[dict] = []
        self.title = "Add login for pat@example.com"
        self.clones: list = []
        world = self

        class Clones(PrivateCloneCache):
            def __init__(self, token):
                super().__init__(token)
                world.clones.append(self)

            def refresh(self, repo, git_dir, branches, pr_number):
                if not git_dir.exists():
                    git("clone", "-q", "--bare", str(world.git_dir), str(git_dir))
                git(
                    "-C",
                    str(git_dir),
                    "fetch",
                    "-q",
                    str(world.git_dir),
                    "+refs/heads/*:refs/heads/*",
                )

        self.billing = ContributingBilling()
        github = GitHubClient("shared", transport=httpx.MockTransport(self.graphql))
        self.service = ReworkRiskService(
            session_factory=factory,
            github=github,
            billing=self.billing,
            clones=object(),
            scorer=self.score,
            model_loader=lambda: FakeModel(),
            contributor_logger=FakeLogger(),
            app_tokens=self.tokens,
            private_clones=Clones,
        )
        self.service.enqueue = lambda score_id: None
        self.training = self.service.training
        self.training._store = self.bucket
        self.training._now = lambda: self.now

    def _make_repo(self) -> dict[str, str]:
        git("init", "-q", "-b", "main", str(self.git_dir))
        base = self.commit({"src/app.py": "one\n"}, "base", START - timedelta(days=1))
        head = self.commit(
            {"src/app.py": f"one\nkey = '{SECRET}'\nlogin(user)\n", ".env": "A=visible-value\n"},
            "Add login (#5)",
            START + timedelta(days=1),
        )
        return {"base": base, "head": head}

    def commit(self, files: dict[str, str], message: str, when: datetime) -> str:
        for path, text in files.items():
            target = self.git_dir / path
            target.parent.mkdir(exist_ok=True)
            target.write_text(text)
        git("-C", str(self.git_dir), "add", "-A")
        dates = {"GIT_AUTHOR_DATE": iso(when), "GIT_COMMITTER_DATE": iso(when)}
        git("-C", str(self.git_dir), "commit", "-q", "--allow-empty", "-m", message, env=dates)
        return git("-C", str(self.git_dir), "rev-parse", "HEAD")

    def score(self, resolved, evidence, *, as_of, clones) -> LiveScore:
        result = {"score_status": "scored", "probability": 0.4, "base_sha": self.commits["base"]}
        return LiveScore(result=result, billable=True, provider_cost_usd=0.01)

    # ---------------------------------------------------------------- GitHub

    def merged(self) -> list[dict]:
        page = lambda nodes: {"nodes": nodes}  # noqa: E731
        first = {
            "number": 5,
            "updatedAt": self.pr["mergedAt"],
            "mergedAt": self.pr["mergedAt"],
            "title": self.title,
            "body": "",
            "headRefOid": self.commits["head"],
            "mergeCommit": {"oid": self.commits["head"]},
            "author": {"login": "dev"},
            "labels": page([]),
            "closingIssuesReferences": page([]),
        }
        return [
            *(
                {**first, "headRefOid": "c" * 40, "mergeCommit": {"oid": "d" * 40}, **pr}
                for pr in self.later
            ),
            first,
        ]

    def graphql(self, request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        done = {"pageInfo": {"hasNextPage": False, "endCursor": None}}
        if "isPrivate" in query:
            data = {
                "isPrivate": False,
                "visibility": "PUBLIC",
                "diskUsage": 1,
                "defaultBranchRef": {"name": "main", "target": {"oid": self.commits["head"]}},
                "pullRequest": {**self.pr, "number": 5, "isDraft": False, "createdAt": iso(START)},
            }
        elif "states:MERGED" in query:
            data = {"pullRequests": {**done, "nodes": self.merged()}}
        elif "timelineItems" in query:
            data = {"pr": {"number": 5, "timelineItems": {**done, "nodes": []}}}
        elif "mergedAt headRefOid" in query:
            data = {"defaultBranchRef": {"name": "main"}, "pullRequest": self.pr}
        else:
            data = {
                "pr": {
                    "number": 5,
                    "createdAt": iso(START),
                    "mergedAt": self.pr["mergedAt"],
                    "title": self.title,
                    "body": f"The password: {SECRET}",
                    "headRefName": "x",
                    "headRefOid": self.commits["head"],
                    "reviews": {**done, "nodes": []},
                    "userContentEdits": {**done, "nodes": []},
                    "commits": {
                        **done,
                        "nodes": [
                            {
                                "commit": {
                                    "oid": self.commits["head"],
                                    "message": "m",
                                    "author": None,
                                }
                            }
                        ],
                    },
                }
            }
        return httpx.Response(200, json={"data": {"repository": data}})

    # ----------------------------------------------------------------- steps

    def grant(self, repo=REPO, installation=1) -> UUID:
        body = run(
            self.training.record_grant(
                installation, repo=repo, terms_version=rt.CURRENT_TERMS_VERSION, granted_by="admin"
            )
        )
        return UUID(body["grant_id"])

    def score_pr(self) -> None:
        run(
            self.service.request_score(
                {"repo": REPO, "pr_number": 5}, caller=Caller(github_installation_id=1)
            )
        )
        with self.factory() as session:
            ids = [r.id for r in session.query(ReworkRiskScore)]
        run(self.service.run_score(ids[-1]))

    def merge(self) -> None:
        self.pr.update(state="MERGED", mergedAt=iso(START + timedelta(days=1)))

    def repair(self) -> None:
        when = iso(START + timedelta(days=9))
        self.later = [
            {
                "number": 8,
                "title": "fix: login",
                "body": "Regression from #5",
                "mergedAt": when,
                "updatedAt": when,
            }
        ]

    def rows(self) -> list[ReworkTrainingContribution]:
        with self.factory() as session:
            return list(session.scalars(select(ReworkTrainingContribution)))

    def stored(self) -> UUID:
        """Take PR #5 all the way to storage, and return its grant."""
        grant = self.grant()
        self.score_pr()
        self.merge()
        self.repair()
        self.now = START + timedelta(days=33)
        assert run(self.training.harvest()).stored == 1
        return grant


class ContributingBilling(FakeBilling):
    """The auth service, for a repo that the training budget pays for."""

    program = "contributing"

    async def authorize(self, **kwargs):
        return {**await super().authorize(**kwargs), "program": self.program}


def git(*args: str, env: dict | None = None) -> str:
    who = {
        f"GIT_{r}_{k}": v
        for r in ("AUTHOR", "COMMITTER")
        for k, v in (("NAME", "d"), ("EMAIL", "d@x"))
    }
    done = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S603, S607
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **who, **(env or {})},
    )
    return done.stdout.strip()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv(rt.ENABLED_VARIABLE, "true")
    engine = (
        create_engine(POSTGRES)
        if POSTGRES
        else create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
    )
    for table in reversed(TABLES):
        table.__table__.drop(engine, checkfirst=True)
    for table in TABLES:
        table.__table__.create(engine)
    return World(tmp_path, sessionmaker(bind=engine))


# ------------------------------------------------------------------- collection


def test_a_free_score_keeps_ids_only_until_the_outcome_is_known(world):
    world.grant()
    world.score_pr()
    [row] = world.rows()
    assert (row.pr_number, row.status) == (5, "waiting")
    assert world.bucket.contributed() == []
    assert rt._utc(row.next_check_at) == START + timedelta(days=30)


def test_a_repaired_pr_is_stored_without_secrets_or_names(world):
    world.stored()
    [row] = world.rows()
    assert row.status == "stored"
    [body] = world.bucket.contributed()
    assert (body["label"], body["weight"], body["label_definition"]) == (1, 1.0, "cr-0.2.0")
    text = json.dumps(body)
    assert "login(user)" in text  # the change itself is there
    for gone in (SECRET, "pat@example.com", "visible-value", "acme", "Acme"):
        assert gone not in text
    # The clone was deleted, and the token could read issues.
    assert world.clones and not any(c.root.exists() for c in world.clones)
    assert True in world.tokens.asked


def test_nothing_is_read_before_thirty_days_have_passed(world):
    world.grant()
    world.score_pr()
    world.merge()  # a day after the score, so the first look comes a day early
    world.repair()
    world.now = START + timedelta(days=30, hours=1)
    assert run(world.training.harvest()).waiting == 1
    assert not world.clones and world.bucket.contributed() == []
    world.now = START + timedelta(days=31, hours=2)
    assert run(world.training.harvest()).stored == 1


@pytest.mark.parametrize("keep", [True, False])
def test_only_a_sample_of_unrepaired_prs_is_stored(world, monkeypatch, keep):
    monkeypatch.setattr(rt, "sampled", lambda _: keep)
    world.grant()
    world.score_pr()
    world.merge()
    world.now = START + timedelta(days=33)
    counts = run(world.training.harvest())
    assert counts.stored == int(keep)
    if keep:
        [body] = world.bucket.contributed()
        assert (body["label"], body["weight"]) == (0, 40.0)
    else:
        assert counts.reasons == {"not_sampled": 1} and world.bucket.contributed() == []


def test_a_direct_revert_counts(world):
    world.commit(
        {"src/app.py": "one\n"},
        f"Revert \"x\"\n\nThis reverts commit {world.commits['head']}.",
        START + timedelta(days=4),
    )
    world.grant()
    world.score_pr()
    world.merge()
    world.now = START + timedelta(days=33)
    assert run(world.training.harvest()).stored == 1
    assert world.bucket.contributed()[0]["label"] == 1


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"state": "CLOSED", "mergedAt": None}, "not_merged"),
        ({"headRefOid": "e" * 40}, "final_commit_not_scored"),
        ({"baseRefName": "develop"}, "not_default_branch"),
        ({"author": {"login": "helper", "__typename": "Bot"}}, "bot_author"),
        ({"author": {"login": "renovate-bot", "__typename": "User"}}, "bot_author"),
    ],
)
def test_prs_the_training_data_excludes_are_dropped(world, change, reason):
    world.grant()
    world.score_pr()
    world.merge()
    world.pr.update(change)
    world.now = START + timedelta(days=33)
    assert run(world.training.harvest()).reasons == {reason: 1}
    assert world.bucket.contributed() == [] and not world.clones


def test_a_held_out_repo_is_never_stored(world):
    world.bucket.objects[rt.HELD_OUT_KEY] = json.dumps([rt.repo_digest(REPO)]).encode()
    world.grant()
    world.score_pr()
    world.merge()
    world.now = START + timedelta(days=33)
    assert run(world.training.harvest()).reasons == {"held_out_repo": 1}


def test_without_the_held_out_list_nothing_is_stored(world):
    del world.bucket.objects[rt.HELD_OUT_KEY]
    world.grant()
    world.score_pr()
    with pytest.raises(rt.TrainingError, match="held-out"):
        run(world.training.harvest())
    assert world.rows()[0].status == "waiting"


def test_without_the_issues_permission_nothing_is_labelled(world):
    world.grant()
    world.score_pr()
    world.merge()
    world.tokens.issues_allowed = False
    world.now = START + timedelta(days=33)
    assert run(world.training.harvest()).reasons == {"issues_permission_missing": 1}
    [row] = world.rows()
    assert (row.status, row.attempts) == ("waiting", 1)
    assert not world.clones


def test_a_crash_logs_no_pr_text(world, caplog):
    world.grant()
    world.score_pr()
    world.merge()
    world.repair()
    world.title = None  # GitHub never sends this; the code must still not log what it holds
    world.now = START + timedelta(days=33)
    assert run(world.training.harvest()).failed == 1
    assert SECRET not in caplog.text and "Acme" not in caplog.text


# --------------------------------------------------------------- free scoring


def test_a_free_score_needs_a_grant_in_force(world):
    grant = world.grant()
    run(world.training.withdraw_grant(1, grant))
    with pytest.raises(ReworkRiskError) as refused:
        world.score_pr()
    assert refused.value.error == "training_grant_required"
    assert ("release", "ch-0") in world.billing.calls
    with world.factory() as session:
        assert session.query(ReworkRiskScoreRequest).count() == 0


@pytest.mark.parametrize("program", [None, "free"])
def test_a_score_someone_else_paid_for_never_trains(world, program):
    world.billing.program = program
    world.grant()
    world.score_pr()
    assert world.rows() == []


def test_with_training_off_grants_are_refused_and_nothing_is_collected(world, monkeypatch):
    world.grant()
    monkeypatch.delenv(rt.ENABLED_VARIABLE)
    world.score_pr()  # the free score still works
    assert world.rows() == []
    with pytest.raises(rt.TrainingError) as refused:
        world.grant(repo="acme/other")
    assert refused.value.code == "training_unavailable"
    world.now = START + timedelta(days=33)
    assert run(world.training.harvest()) == rt.HarvestCounts()


# ----------------------------------------------------------------- withdrawal


def test_withdrawing_deletes_what_no_run_used(world):
    grant = world.stored()
    body = run(world.training.withdraw_grant(1, grant))
    assert (body["deleted"], body["kept_in_training"], body["pending_deletion"]) == (1, 0, 0)
    assert world.rows() == [] and world.bucket.contributed() == []
    assert run(world.training.withdraw_grant(1, grant))["withdrawn_at"] == body["withdrawn_at"]


def test_withdrawing_keeps_what_a_run_used_and_later_runs_may_use_it(world):
    grant = world.stored()
    assert run(world.training.export("run-1")) == {"prs": 1, "corrected": 1, "repos": 1}
    body = run(world.training.withdraw_grant(1, grant))
    assert (body["deleted"], body["kept_in_training"]) == (0, 1)
    assert run(world.training.export("run-2"))["prs"] == 1


def test_withdrawing_while_waiting_leaves_nothing(world):
    grant = world.grant()
    world.score_pr()
    run(world.training.withdraw_grant(1, grant))
    assert world.rows() == []
    world.now = START + timedelta(days=33)
    assert run(world.training.harvest()) == rt.HarvestCounts()


def test_a_failed_delete_is_reported_and_tried_again(world, monkeypatch):
    grant = world.stored()
    world.bucket.broken = True
    monkeypatch.delenv(rt.ENABLED_VARIABLE)  # deletion works with training off
    assert run(world.training.withdraw_grant(1, grant))["pending_deletion"] == 1
    assert len(world.rows()) == 1
    world.bucket.broken = False
    assert run(world.training.purge())["deleted"] == 1
    assert world.rows() == [] and world.bucket.contributed() == []


def test_an_uninstall_withdraws_even_when_billing_fails(world):
    world.stored()
    world.billing.error = UsageChargeError(404, "installation_not_linked")
    with pytest.raises(ReworkRiskError):
        run(world.service.set_sponsorship(1, active=False))
    assert world.rows() == []


def test_another_installation_cannot_withdraw(world):
    grant = world.grant()
    with pytest.raises(rt.TrainingError) as refused:
        run(world.training.withdraw_grant(2, grant))
    assert refused.value.status == 404


def test_a_grant_is_recorded_once_and_can_be_given_again(world):
    first = world.grant()
    assert world.grant(repo=REPO.lower()) == first
    run(world.training.withdraw_grant(1, first))
    assert world.grant() != first
    with pytest.raises(rt.TrainingError) as refused:
        run(world.training.record_grant(1, repo=REPO, terms_version="old", granted_by="a"))
    assert refused.value.code == "terms_outdated"


@pytest.mark.skipif(not POSTGRES, reason="needs row locks")
def test_a_withdrawal_during_storage_still_deletes(world):
    grant = world.grant()
    world.score_pr()
    world.merge()
    world.repair()
    world.now = START + timedelta(days=33)
    results, threads = [], []

    def withdraw_meanwhile():
        thread = threading.Thread(
            target=lambda: results.append(run(world.training.withdraw_grant(1, grant)))
        )
        thread.start()
        threads.append(thread)
        thread.join(0.5)
        assert thread.is_alive()  # it waits for the lock

    world.bucket.on_put = withdraw_meanwhile
    run(world.training.harvest())
    threads[0].join(10)
    assert results[0]["deleted"] == 1
    assert world.rows() == [] and world.bucket.contributed() == []


# -------------------------------------------------------------- training runs


def test_an_export_names_no_repo_and_repeats_exactly(world):
    world.stored()
    run(world.training.export("run-1"))
    first = world.bucket.objects["exports/run-1.jsonl"]
    row = json.loads(first)
    assert row["repo_digest"] == rt.repo_digest(REPO) and "acme" not in first.decode().lower()
    run(world.training.export("run-1"))
    assert world.bucket.objects["exports/run-1.jsonl"] == first


def test_releasing_a_run_that_never_trained_honours_a_withdrawal(world):
    grant = world.stored()
    run(world.training.export("run-1"))
    run(world.training.withdraw_grant(1, grant))
    assert run(world.training.release("run-1")) == {
        "released": 1, "deleted": 1, "pending_deletion": 0, "kept_in_training": 0,
    }  # fmt: skip
    assert world.bucket.contributed() == [] and "exports/run-1.jsonl" not in world.bucket.objects


def test_an_export_leaves_out_a_repo_that_became_held_out(world):
    world.stored()
    world.bucket.objects[rt.HELD_OUT_KEY] = json.dumps([rt.repo_digest(REPO)]).encode()
    assert run(world.training.export("run-1"))["prs"] == 0


def test_the_sampling_share_matches_the_training_code():
    from src.arbiter.rework_model import repo_digest
    from src.arbiter.rework_risk_v2_arm import NEGATIVE_FRACTION

    assert rt.NEGATIVE_FRACTION == NEGATIVE_FRACTION
    assert rt.repo_digest(REPO) == repo_digest(REPO)


# --------------------------------------------------------------------- routes


def test_the_routes_need_the_service_token(world, monkeypatch):
    monkeypatch.setenv("REWORK_RISK_SERVICE_TOKEN", "service")
    monkeypatch.setattr(route, "get_rework_risk_service", lambda: world.service)
    app = FastAPI()
    app.include_router(route.installations)
    app.add_middleware(APIKeyAuthMiddleware, auth_service_url="http://auth.test")
    client = TestClient(app)
    base = "/api/v1/models/rework-risk/installations/1/training-grants"
    payload = {"repo": REPO, "terms_version": rt.CURRENT_TERMS_VERSION, "granted_by": "admin"}
    assert client.post(base, json=payload).status_code == 401
    headers = {"Authorization": "Bearer service"}
    made = client.post(base, json=payload, headers=headers)
    assert made.status_code == 201 and made.json()["repo"] == REPO.lower()
    ended = client.delete(f"{base}/{made.json()['grant_id']}", headers=headers)
    assert ended.status_code == 200 and ended.json()["deleted"] == 0
    bad = client.post(base, json={**payload, "repo": "nope"}, headers=headers)
    assert bad.status_code == 422
