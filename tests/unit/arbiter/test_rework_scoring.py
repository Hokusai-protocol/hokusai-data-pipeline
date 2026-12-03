"""Scoring resumes from exact-merge cached readings after hitting the reservation."""

import gzip
import hashlib
import json
from types import SimpleNamespace

import numpy as np
import pytest

from src.arbiter import jev_state, llm_arm, llm_batch, rework_scoring
from src.arbiter.rework_dataset import FEATURE_MANIFEST_VERSION
from tests.unit.arbiter.test_llm_arm import raw_answers


def test_cap_resume_and_cached_rerun(tmp_path, monkeypatch):
    repo = "example/repo"
    corpus = tmp_path / "example__repo"
    corpus.mkdir()
    with gzip.open(corpus / "features.jsonl.gz", "wt") as stream:
        for number in (1, 2):
            record = {
                "repo": repo,
                "pr_number": number,
                "merge_sha": str(number) * 40,
                "base_sha": "a" * 40,
                "as_of": "2026-01-10T00:00:00Z",
                "manifest_version": FEATURE_MANIFEST_VERSION,
                "features": {"feature.a": number},
            }
            stream.write(json.dumps(record) + "\n")
    fitted = SimpleNamespace(
        columns=("feature.a",),
        log_odds=lambda numeric, readings, known: np.where(known, numeric[:, 0], -1),
    )
    artifact = {
        "training_repositories": [],
        "fitted": fitted,
        "categories": {},
        "provenance": {"threshold": {"probability": 0.7}},
    }
    monkeypatch.setattr(rework_scoring, "load_model", lambda path: artifact)
    (tmp_path / "artifact").write_bytes(b"model bytes")
    requests = []

    def batch(rows, corpus, cache, cap_usd):
        assert cap_usd == llm_batch.RESERVED_USD_PER_ROW
        row = rows.iloc[0]
        requests.append(row.pr_number)
        record = {
            "repo": repo,
            "pr_number": int(row.pr_number),
            "merge_sha": row.merge_sha,
            "arm_version": llm_arm.ARM_VERSION,
            "state_version": jev_state.STATE_VERSION,
            "answers": raw_answers(True),
            "price_factor": 0.5,
            "usage": {"input_tokens": 100},
        }
        with cache.open("a") as out:
            out.write(json.dumps(record) + "\n")
        return {"usd": llm_batch.cost_usd(record)}

    monkeypatch.setattr(rework_scoring, "_request_batches", batch)
    out = tmp_path / "scores.json"
    options = dict(  # noqa: C408
        repo=repo,
        visibility="public",
        consent=None,
        corpus=tmp_path,
        model=tmp_path / "artifact",
        start="2026-01-01",
        end="2026-02-01",
        cache_dir=tmp_path / "cache",
        out=out,
        cap_usd=llm_batch.RESERVED_USD_PER_ROW,
    )
    assert not rework_scoring.score_repository(**options)
    incomplete = json.loads(out.read_text())
    assert incomplete["header"]["unresolved_readings"] == 1
    assert rework_scoring.score_repository(**options)
    complete = json.loads(out.read_text())
    assert complete["header"]["spend"]["actual_usd"] > 0
    assert complete["header"]["schema_version"] == "rework_risk_scores/1.1.0"
    assert complete["header"]["model_file_sha256"] == hashlib.sha256(b"model bytes").hexdigest()
    assert complete["header"]["training_repository_count"] == 0
    assert {r["as_of"] for r in complete["rows"]} == {"2026-01-10T00:00:00Z"}
    assert [(r["pr_number"], r["within_repo_rank"], r["flagged"]) for r in complete["rows"]] == [
        (2, 1, True),
        (1, 2, True),
    ]
    assert rework_scoring.score_repository(**options)
    rerun = json.loads(out.read_text())
    assert rerun["rows"] == complete["rows"]
    assert rerun["header"]["spend"]["actual_usd"] == 0
    assert requests == [1, 2]


def test_a_provider_failure_names_its_cause_without_a_traceback(monkeypatch, tmp_path):
    anthropic = pytest.importorskip("anthropic")

    class OutOfCredit(anthropic.APIError):
        def __init__(self):
            Exception.__init__(self, "low balance")
            self.status_code = 400
            self.body = {"error": {"message": "credit balance is too low"}}

    def run(*args, **kwargs):
        raise OutOfCredit()

    monkeypatch.setattr(rework_scoring.llm_batch, "run", run)
    with pytest.raises(ValueError) as caught:
        rework_scoring._request_batches(None, tmp_path, tmp_path, 1.0)
    assert "OutOfCredit 400: credit balance is too low" in str(caught.value)
    assert "same cache" in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
