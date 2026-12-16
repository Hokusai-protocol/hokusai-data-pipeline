"""Exercise the hosted pipeline routes, service authentication and S3 keys."""

import json
import os
from hashlib import md5
from io import BytesIO
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.routes import arbiter_reports
from src.api.services.arbiter_report_store import S3ArbiterReportStore
from src.middleware.auth import ARBITER_REPORT_PRS_PATH, ARBITER_REPORTS_PATH

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "arbiter" / "hosted"
V1 = FIXTURES / "sparse.v1.json"
V2 = FIXTURES / "retrospective.v2.json"
READ = {"Authorization": "Bearer reader"}
WRITE = {"Authorization": "Bearer ingester", "Content-Type": "application/json"}


class MemoryS3:
    """Implement the two S3 calls made by the report store."""

    def __init__(self):
        self.objects = {}
        self.metadata = {}
        self.reads = []

    def put_object(self, *, Bucket, Key, Body, ContentType, Metadata=None):
        assert ContentType == "application/json"
        self.objects[Bucket, Key] = Body
        self.metadata[Bucket, Key] = Metadata or {}

    def head_object(self, *, Bucket, Key):
        try:
            body = self.objects[Bucket, Key]
        except KeyError as exc:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject") from exc
        return {
            "ETag": md5(body, usedforsecurity=False).hexdigest(),
            "Metadata": self.metadata.get((Bucket, Key), {}),
        }

    def get_object(self, *, Bucket, Key, IfMatch=None):
        self.reads.append(Key)
        try:
            body = self.objects[Bucket, Key]
        except KeyError as exc:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject") from exc
        if IfMatch is not None and self.head_object(Bucket=Bucket, Key=Key)["ETag"] != IfMatch:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "GetObject")
        return {"Body": BytesIO(body)}


@pytest.fixture
def hosted(monkeypatch):
    s3 = MemoryS3()
    bucket = "report-test"
    monkeypatch.setenv("ARBITER_UPSTREAM_TOKEN", "reader")
    monkeypatch.setenv("ARBITER_INGEST_TOKEN", "ingester")
    monkeypatch.setenv("ARBITER_REPORTS_BUCKET", bucket)

    async def titles(_org, _repo, numbers):
        return {number: f"PR {number}" for number in numbers}

    monkeypatch.setattr(arbiter_reports, "get_public_pr_titles", titles)
    monkeypatch.setattr(
        arbiter_reports,
        "_store_for_bucket",
        lambda name: S3ArbiterReportStore(bucket=name, client=s3),
    )
    return TestClient(app), s3, bucket


def lookup(body):
    repo = json.loads(body)["repo"]
    return {"org": repo["owner"].upper(), "repo": repo["name"].upper()}


@pytest.mark.parametrize("path", [V1, V2])
def test_sdk_fixture_round_trip(hosted, path):
    client, s3, bucket = hosted
    body = path.read_bytes()
    slug = lookup(body)
    if path == V2:
        assert "scored_not_reported" in json.loads(body)["retrospective"]
    assert client.put(ARBITER_REPORTS_PATH, content=body, headers=WRITE).status_code == 204
    response = client.post(ARBITER_REPORTS_PATH, json=slug, headers=READ)
    assert response.status_code == 200
    assert response.content == body
    assert response.headers["cache-control"] == "no-store"
    assert (
        bucket,
        f"arbiter/reports/{path.stem[-2:]}/{slug['org'].lower()}/{slug['repo'].lower()}.json",
    ) in s3.objects


@pytest.mark.skipif(not os.getenv("ARBITER_REAL_REPORT"), reason="local scored report path")
def test_regenerated_real_report_round_trip(hosted):
    client, _, _ = hosted
    body = Path(os.environ["ARBITER_REAL_REPORT"]).read_bytes()
    report = json.loads(body)
    assert report["data_origin"] == "scan"
    assert report["retrospective"]["scored_not_reported"]["periods"]
    assert client.put(ARBITER_REPORTS_PATH, content=body, headers=WRITE).status_code == 204
    response = client.post(ARBITER_REPORTS_PATH, json=lookup(body), headers=READ)
    assert response.status_code == 200
    assert response.content == body


@pytest.mark.parametrize("invalid_field", ["scored_not_reported", "title", "body", "diff"])
def test_rejects_invalid_v2_without_persisting_or_echoing_input(hosted, invalid_field):
    client, s3, _ = hosted
    report = json.loads(V2.read_bytes())
    if invalid_field == "scored_not_reported":
        del report["retrospective"][invalid_field]
    else:
        report["prs"][0][invalid_field] = "private source content"
    response = client.put(ARBITER_REPORTS_PATH, json=report, headers=WRITE)
    assert response.status_code == 422
    assert "private source content" not in response.text
    assert s3.objects == {}


def test_service_tokens_are_required_and_have_distinct_permissions(hosted, monkeypatch):
    client, s3, _ = hosted
    body = V2.read_bytes()
    slug = lookup(body)
    assert client.post(ARBITER_REPORTS_PATH, json=slug).status_code == 401
    assert client.post(ARBITER_REPORTS_PATH, json=slug, headers=WRITE).status_code == 401
    assert client.put(ARBITER_REPORTS_PATH, content=body, headers=READ).status_code == 401
    assert client.put(ARBITER_REPORTS_PATH, content=body).status_code == 401
    assert client.post(ARBITER_REPORTS_PATH, json=slug, headers=READ).status_code == 404
    monkeypatch.delenv("ARBITER_UPSTREAM_TOKEN")
    assert client.post(ARBITER_REPORTS_PATH, json=slug, headers=READ).status_code == 503
    assert s3.objects == {}


def test_withdraw_v2_and_fall_back_to_existing_v1(hosted):
    client, s3, bucket = hosted
    v1 = V1.read_bytes()
    v2_report = json.loads(V2.read_bytes())
    v2_report["repo"] = json.loads(v1)["repo"]
    v2 = json.dumps(v2_report).encode()
    slug = lookup(v1)
    for body in (v1, v2):
        assert client.put(ARBITER_REPORTS_PATH, content=body, headers=WRITE).status_code == 204
    assert client.post(ARBITER_REPORTS_PATH, json=slug, headers=READ).content == v2
    del s3.objects[bucket, f"arbiter/reports/v2/{slug['org'].lower()}/{slug['repo'].lower()}.json"]
    assert client.post(ARBITER_REPORTS_PATH, json=slug, headers=READ).content == v1


def test_accepts_a_large_corpus_report_and_rejects_one_over_the_limit(hosted):
    client, s3, _ = hosted
    from src.api.services.arbiter_report_store import MAX_REPORT_BYTES

    body = V2.read_bytes()
    # The largest corpus report (HOK-3656) is 33 MiB of compact JSON.
    large = body + b" " * (33 * 1024 * 1024 - len(body))
    assert client.put(ARBITER_REPORTS_PATH, content=large, headers=WRITE).status_code == 204
    s3.objects.clear()
    over = body + b" " * (MAX_REPORT_BYTES + 1 - len(body))
    assert client.put(ARBITER_REPORTS_PATH, content=over, headers=WRITE).status_code == 413
    assert s3.objects == {}


def test_pr_browser_pages_without_reading_the_original_report(hosted):
    client, s3, _ = hosted
    body = V2.read_bytes()
    slug = lookup(body)
    assert client.put(ARBITER_REPORTS_PATH, content=body, headers=WRITE).status_code == 204
    args = {**slug, "query": {"page": "2"}}
    assert client.post(ARBITER_REPORT_PRS_PATH, json=args).status_code == 401
    assert client.post(ARBITER_REPORT_PRS_PATH, json=args, headers=WRITE).status_code == 401
    response = client.post(ARBITER_REPORT_PRS_PATH, json=args, headers=READ)
    assert response.status_code == 200
    page = response.json()
    assert page["view"] == "all"
    assert page["page"] == 2
    assert page["total"] == len(json.loads(body)["prs"])
    assert len(page["rows"]) == 20
    assert page["counts"]["reworked"] is None
    assert all(row["title"] == f"PR {row['number']}" for row in page["rows"])
    assert all(row["score"] is None for row in page["rows"])
    assert len(s3.reads) == 1 and ".pr-index-v1/" in s3.reads[0]


def test_pr_browser_backfills_an_existing_report_and_follows_replacement(hosted):
    client, s3, bucket = hosted
    body = V1.read_bytes()
    slug = lookup(body)
    key = f"arbiter/reports/v1/{slug['org'].lower()}/{slug['repo'].lower()}.json"
    s3.objects[bucket, key] = body
    args = {**slug, "query": {}}
    first = client.post(ARBITER_REPORT_PRS_PATH, json=args, headers=READ)
    assert first.status_code == 200
    assert first.json()["total"] == len(json.loads(body)["prs"])
    assert key in s3.reads

    updated = json.loads(V2.read_bytes())
    updated["repo"] = json.loads(body)["repo"]
    assert client.put(ARBITER_REPORTS_PATH, json=updated, headers=WRITE).status_code == 204
    s3.reads.clear()
    next_page = client.post(ARBITER_REPORT_PRS_PATH, json=args, headers=READ)
    assert next_page.json()["total"] == len(updated["prs"])
    assert len(s3.reads) == 1 and ".pr-index-v1/" in s3.reads[0]


def test_pr_index_honors_backtest_suppression_and_filters():
    from src.api.services.arbiter_pr_index import build_pr_index, query_pr_index

    report = json.loads(V2.read_bytes())
    report["data_origin"] = "scan"
    head = report["retrospective"]["heads"][0]
    head["head_id"] = "rework-risk"
    head["reader"] = {"knowledge_cutoff": "2026-05-01T00:00:00Z"}
    result = next(
        r for r in report["retrospective"]["results"] if r["period"] == r["segment"] == "all"
    )
    page = query_pr_index(build_pr_index(report), {"view": "reworked", "page": "2"})
    assert page["counts"]["reworked"] == 32
    assert len(page["rows"]) == 12
    assert all(row["outcome"] == "reworked" for row in page["rows"])

    result["base_rate"]["suppressed"] = True
    page = query_pr_index(build_pr_index(report), {"author": "agent", "outcome": "unknown"})
    assert page["counts"]["reworked"] is None
    assert page["counts"]["caught"] is None
    assert page["counts"]["flagged"] > 0
    assert all(row["author"] == "agent" and row["outcome"] == "unknown" for row in page["rows"])
