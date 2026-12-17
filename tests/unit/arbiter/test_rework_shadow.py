"""Tests for the HOK-2833 shadow pilot: no network, a local store, fake GitHub and API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.arbiter import rework_shadow as rs

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
SHA = "a" * 40


def _config(**changes: Any) -> dict[str, Any]:
    base = {
        "api_base": "https://api.example",
        "start_at": "2026-12-13T00:00:00Z",
        "end_at": "2026-12-20T00:00:00Z",
        "targets": [
            {"repo": "Org/ours", "arm": "hokusai"},
            {"repo": "Other/held", "arm": "holdout", "sample": 1.0},
        ],
    }
    return {**base, **changes}


def _store(tmp_path: Path, **changes: Any) -> rs.LocalStore:
    store = rs.LocalStore(tmp_path)
    store.write("config.json", json.dumps(_config(**changes)).encode())
    return store


def _node(number: int, sha: str = SHA, **changes: Any) -> dict[str, Any]:
    node = {
        "number": number,
        "isDraft": False,
        "updatedAt": "2026-12-14T10:00:00Z",
        "headRefOid": sha,
        "author": {"login": "someone", "__typename": "User"},
    }
    return {**node, **changes}


def _graphql(by_repo: dict[str, list[dict[str, Any]]]) -> rs.GraphQL:
    def run(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        nodes = by_repo.get(f"{variables['owner']}/{variables['name']}", [])
        return {
            "data": {
                "repository": {"pullRequests": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}
            }
        }

    return run


def _api(handler: Any) -> rs.Scorer:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    ticks = iter(range(0, 10_000, 2))
    return rs.Scorer(
        client=client,
        api_base="https://api.example",
        api_key="test-key",
        sleep=lambda _s: None,
        clock=lambda: float(next(ticks)),
    )


def _scored(probability: float = 0.03, flagged: bool = False) -> dict[str, Any]:
    return {
        "inference_log_id": "log-1",
        "model_version": "rework-risk/0.2.0",
        "status": "scored",
        "result": {
            "score_status": "scored",
            "probability": probability,
            "risk_band": "top_decile" if flagged else "below_top_decile",
            "flagged": flagged,
            "threshold": 0.05,
            "reader_answer_obtained": True,
        },
    }


def _scores_everything(request: httpx.Request) -> httpx.Response:
    assert request.headers["Authorization"] == "Bearer test-key"
    return httpx.Response(200, json=_scored())


def _run(store: rs.Store, graphql: rs.GraphQL, scorer: rs.Scorer, logs: list[str]) -> dict:
    return rs.run_once(store, graphql, scorer, now=lambda: NOW, log=logs.append, workers=1)


# --------------------------------------------------------------------------- selection


def test_scores_open_prs_once_per_head(tmp_path: Path) -> None:
    store = _store(tmp_path)
    graphql = _graphql({"Org/ours": [_node(1)], "Other/held": [_node(7)]})
    logs: list[str] = []
    first = _run(store, graphql, _api(_scores_everything), logs)
    assert first["requested"] == 2
    second = _run(store, graphql, _api(_scores_everything), logs)
    assert second["requested"] == 0
    assert second["skipped"] == {"already_requested": 2}


def test_a_new_head_is_scored_again_up_to_the_limit(tmp_path: Path) -> None:
    store = _store(tmp_path, max_heads_per_pr=2)
    for i, sha in enumerate(["a" * 40, "b" * 40, "c" * 40]):
        summary = _run(
            store, _graphql({"Org/ours": [_node(1, sha=sha)]}), _api(_scores_everything), []
        )
        assert summary["requested"] == (1 if i < 2 else 0)
    assert summary["skipped"] == {"head_limit": 1}


def test_skips_drafts_bots_and_unsampled_prs(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        targets=[
            {"repo": "Org/ours", "arm": "hokusai"},
            {"repo": "Other/held", "arm": "holdout", "sample": 1e-9},
        ],
    )
    graphql = _graphql(
        {
            "Org/ours": [
                _node(1, isDraft=True),
                _node(2, author={"login": "dependabot[bot]", "__typename": "Bot"}),
                _node(3),
            ],
            "Other/held": [_node(4)],
        }
    )
    summary = _run(store, graphql, _api(_scores_everything), [])
    assert summary["requested"] == 1
    assert summary["skipped"] == {"draft": 1, "bot": 1, "not_sampled": 1}


def test_stops_listing_at_prs_idle_longer_than_the_active_window(tmp_path: Path) -> None:
    store = _store(tmp_path)
    old = (NOW - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    graphql = _graphql({"Org/ours": [_node(1), _node(2, updatedAt=old)]})
    assert _run(store, graphql, _api(_scores_everything), [])["open_prs"] == 1


def test_our_repos_are_scored_before_held_out_repos() -> None:
    held = rs.OpenPr("Other/held", "holdout", 1, SHA, False, False, NOW)
    ours = rs.OpenPr("Org/ours", "hokusai", 2, SHA, False, False, NOW)
    config = rs.Config.parse(_config())
    targets = {t.repo: t for t in config.targets}
    chosen, _ = rs.candidates([held, ours], targets, rs.State(), config)
    assert [p.arm for p in chosen] == ["hokusai", "holdout"]


# --------------------------------------------------------------------------- budget and window


def test_the_spend_cap_stops_requests_per_arm(tmp_path: Path) -> None:
    store = _store(
        tmp_path,
        max_provider_usd={"hokusai": 0.13, "holdout": 0.06},
        estimated_usd_per_request=0.06,
    )
    graphql = _graphql(
        {"Org/ours": [_node(n) for n in range(1, 6)], "Other/held": [_node(n) for n in range(1, 4)]}
    )
    summary = _run(store, graphql, _api(_scores_everything), [])
    assert summary["requested"] == 3  # two of ours, one held-out
    assert summary["skipped"] == {"over_budget": 5}
    assert summary["estimated_usd"] == {"hokusai": 0.12, "holdout": 0.06}
    assert _run(store, graphql, _api(_scores_everything), [])["requested"] == 0


def test_a_held_out_backlog_cannot_use_our_budget(tmp_path: Path) -> None:
    store = _store(tmp_path, max_provider_usd={"hokusai": 1.0, "holdout": 0.0})
    graphql = _graphql({"Other/held": [_node(n) for n in range(1, 4)]})
    assert _run(store, graphql, _api(_scores_everything), [])["requested"] == 0
    later = _graphql({"Org/ours": [_node(1)], "Other/held": [_node(n) for n in range(1, 4)]})
    assert _run(store, later, _api(_scores_everything), [])["requested"] == 1


def test_the_per_run_limit(tmp_path: Path) -> None:
    store = _store(tmp_path, max_requests_per_run=2)
    graphql = _graphql({"Org/ours": [_node(n) for n in range(1, 6)]})
    summary = _run(store, graphql, _api(_scores_everything), [])
    assert summary["requested"] == 2
    assert summary["skipped"] == {"run_limit": 3}


def test_nothing_runs_outside_the_pilot_window(tmp_path: Path) -> None:
    store = _store(tmp_path, end_at="2026-12-14T00:00:00Z")

    def never(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request outside the window")

    summary = _run(store, _graphql({"Org/ours": [_node(1)]}), _api(never), [])
    assert summary["skipped"] == "outside_pilot_window"


def test_unknown_config_keys_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown config keys"):
        rs.Config.parse(_config(max_usd=5))


# --------------------------------------------------------------------------- outcomes


def _one_row(tmp_path: Path, handler: Any) -> dict[str, Any]:
    store = _store(tmp_path)
    _run(store, _graphql({"Org/ours": [_node(1)]}), _api(handler), [])
    return rs.read_rows(store)[0]


def test_polls_until_scored(tmp_path: Path) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "POST":
            assert json.loads(request.content)["inputs"]["expected_head_sha"] == SHA
            return httpx.Response(
                202,
                json={
                    "inference_log_id": "log-1",
                    "poll_url": "/api/v1/models/rework-risk/scores/log-1",
                },
            )
        if len(calls) < 3:
            return httpx.Response(202, json={"poll_url": "/api/v1/models/rework-risk/scores/log-1"})
        return httpx.Response(200, json=_scored(0.08, flagged=True))

    row = _one_row(tmp_path, handler)
    assert calls == ["POST", "GET", "GET"]
    assert row["outcome"] == "scored"
    assert row["probability"] == 0.08 and row["flagged"] is True
    assert row["inference_log_id"] == "log-1"


def test_records_an_abstention(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"result": {"score_status": "abstained", "abstention_reason": "empty_diff"}},
        )

    row = _one_row(tmp_path, handler)
    assert (row["outcome"], row["abstention_reason"]) == ("abstained", "empty_diff")


def test_records_a_refusal_and_a_failed_score(tmp_path: Path) -> None:
    refused = _one_row(
        tmp_path / "a",
        lambda _r: httpx.Response(409, json={"error": "head_moved", "message": "x"}),
    )
    assert (refused["outcome"], refused["error"], refused["accepted"]) == (
        "refused",
        "head_moved",
        False,
    )
    failed = _one_row(
        tmp_path / "b",
        lambda _r: httpx.Response(200, json={"status": "failed", "error": "reader_unavailable"}),
    )
    assert (failed["outcome"], failed["error"]) == ("failed", "reader_unavailable")


def test_a_transport_error_is_recorded_not_raised(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    row = _one_row(tmp_path, handler)
    assert row["outcome"] == "failed" and row["error"] == "transport:ConnectError"


def test_a_slow_score_times_out(tmp_path: Path) -> None:
    row = _one_row(
        tmp_path,
        lambda _r: httpx.Response(202, json={"poll_url": "/api/v1/models/rework-risk/scores/x"}),
    )
    assert row["outcome"] == "timed_out"


# --------------------------------------------------------------------------- privacy


def test_logs_name_no_repo_pr_or_head(tmp_path: Path) -> None:
    store = _store(tmp_path)
    logs: list[str] = []
    _run(
        store,
        _graphql({"Org/ours": [_node(1)], "Other/held": [_node(77)]}),
        _api(_scores_everything),
        logs,
    )
    text = "\n".join(logs).casefold()
    for secret in ("org/ours", "other/held", "held", SHA, "#77", '"77"'):
        assert secret.casefold() not in text


def test_main_never_raises_and_prints_only_the_error_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.delenv("REWORK_RISK_GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("REWORK_SHADOW_API_KEY", "k")
    _store(tmp_path)
    assert rs.main(["run", "--store", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"error": "KeyError"}


# --------------------------------------------------------------------------- report


def test_summarize_pools_per_arm() -> None:
    rows = [
        {
            "arm": "holdout",
            "repo": "A/a",
            "pr_number": 1,
            "outcome": "scored",
            "probability": 0.1,
            "flagged": True,
            "reader_answer_obtained": True,
            "latency_ms": 10_000,
        },
        {
            "arm": "holdout",
            "repo": "A/a",
            "pr_number": 2,
            "outcome": "scored",
            "probability": 0.02,
            "flagged": False,
            "reader_answer_obtained": False,
            "latency_ms": 20_000,
        },
        {
            "arm": "holdout",
            "repo": "B/b",
            "pr_number": 1,
            "outcome": "abstained",
            "abstention_reason": "empty_diff",
            "latency_ms": 1_000,
        },
        {
            "arm": "holdout",
            "repo": "B/b",
            "pr_number": 2,
            "outcome": "refused",
            "error": "not_found",
            "latency_ms": 500,
        },
    ]
    out = rs.summarize(rows)["holdout"]
    assert out["requests"] == 4 and out["repos"] == 2 and out["prs"] == 4
    assert out["flag_rate"] == 0.5
    assert out["abstention_rate"] == 0.25 and out["error_rate"] == 0.25
    assert out["reader_answer_rate"] == 0.5
    assert out["latency_ms_terminal"]["max"] == 20_000


def test_windowed_report_reconciles_reasons_without_naming_repos(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    store = _store(tmp_path)
    base = {
        "arm": "holdout",
        "repo": "private/holdout-repo",
        "pr_number": 47,
        "requested_at": "2026-12-17T00:00:00Z",
        "outcome": "refused",
        "post_status": 422,
        "accepted": False,
        "latency_ms": 200,
    }
    rows = [
        dict(base, error="repository_too_large"),
        dict(base, error="repository_too_large"),
        dict(base, pr_number=48, error="pr_not_open"),
        dict(base, error="http_422"),
        dict(base, post_status=503, final_status=503, error="model_unavailable"),
        dict(
            base,
            outcome="scored",
            accepted=True,
            post_status=202,
            final_status=200,
            probability=0.1,
            pr_number=49,
        ),
        dict(base, error="pr_not_open", requested_at="2026-12-18T00:00:00Z"),
    ]
    rows.append({key: value for key, value in base.items() if key != "requested_at"})
    store.write("rows/window.jsonl", "\n".join(json.dumps(row) for row in rows).encode())
    assert (
        rs.main(
            [
                "report",
                "--store",
                str(tmp_path),
                "--from",
                "2026-12-16T19:00:00-05:00",
                "--until",
                "2026-12-18T00:00:00Z",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert base["repo"] not in output
    report = json.loads(output)
    assert report["window"]["start_inclusive"] == "2026-12-17T00:00:00+00:00"
    assert report["window"]["excluded_without_timestamp"] == 1
    arm = report["holdout"]
    assert arm["requests"] == 6
    assert arm["successful_scores"] == arm["eligible_attempts"] == 1
    assert arm["eligible_score_rate"] == 1
    assert arm["rejected_attempts"] == 5 and arm["rejected_prs"] == 2
    assert arm["failure_counts"] == {
        "eligibility_rejection": 3,
        "operational_failure": 1,
        "other_refusal": 1,
    }
    groups = {row["reason"]: row for row in arm["failure_breakdown"]}
    assert sum(row["requests"] for row in groups.values()) + arm["successful_scores"] == 6
    assert groups["repository_too_large"]["requests"] == 2
    assert groups["repository_too_large"]["prs"] == 1
    assert groups["model_unavailable"]["http_status"] == 503
    assert groups["unknown"]["http_status"] == 422


def test_init_writes_a_valid_config_and_prints_no_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    import pandas as pd

    view = tmp_path / "view.parquet"
    pd.DataFrame({"repo": ["Held/one", "Held/one", "Held/two"]}).to_parquet(view)
    store = tmp_path / "store"
    args = ["init", "--store", str(store), "--holdout-view", str(view)]
    assert rs.main([*args, "--start-at", "2026-12-14T00:00:00Z"]) == 0
    out = capsys.readouterr().out
    assert "held" not in out.casefold()
    config = rs.Config.parse(json.loads((store / "config.json").read_text()))
    assert [t.arm for t in config.targets].count("holdout") == 2
    assert config.end_at - config.start_at == timedelta(days=7)
