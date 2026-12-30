"""coder_gated estimator: routes are judged by their coder's full history."""

from __future__ import annotations

import json
import pickle
from pathlib import Path

import pandas as pd
import pytest

from src.models import technical_task_router as ttr

STRONG = "claude-opus-4-7"
CLOSE = "claude-sonnet-4-6"
WEAK = "claude-haiku-4-5-20251001"
UNSEEN = "deepseek-v4-flash"
# Cheapest first: UNSEEN, WEAK, CLOSE, STRONG.
PRICES = {UNSEEN: 1e-7, WEAK: 1e-6, CLOSE: 3e-6, STRONG: 5e-6}


def _rows(coder: str, wins: int, losses: int, **extra: object) -> list[dict]:
    return [
        {
            "task_type": "feature",
            "language": "python",
            "complexity": 3,
            "timestamp": "2026-11-01T00:00:00Z",
            "planner_model": STRONG,
            "coder_model": coder,
            "reviewer_model": STRONG,
            "completed_successfully": "true" if i < wins else "false",
            "score": 0.9,
            "actual_cost_usd": PRICES[coder] * 1e6,
            **{f"{r}_{t}_tokens": 1000 for r in ttr.ROLE_COLUMNS for t in ("input", "output")},
            **{f"{r}_cache_tokens": 0 for r in ttr.ROLE_COLUMNS},
            **extra,
        }
        for i in range(wins + losses)
    ]


def _model(
    tmp_path: Path, rows: list[dict], estimator: str = ttr.ESTIMATOR_CODER_GATED
) -> ttr.TechnicalTaskRouterModel:
    data, prices = tmp_path / "router.csv", tmp_path / "prices.json"
    pd.DataFrame(rows).to_csv(data, index=False)
    prices.write_text(
        json.dumps(
            {
                "prices": {
                    m: {"input_per_token": p, "output_per_token": p} for m, p in PRICES.items()
                }
            }
        )
    )
    model = ttr.TechnicalTaskRouterModel(estimator=estimator)
    artifacts = {
        ttr.ROUTER_DATASET_ARTIFACT: str(data),
        ttr.ROUTER_PRICES_ARTIFACT: str(prices),
    }
    model.load_context(type("C", (), {"artifacts": artifacts})())
    return model


def _route(
    model: ttr.TechnicalTaskRouterModel,
    coders: list[str],
    objective: str = "lowest_cost",
    **extra: object,
) -> dict:
    row = {
        "task_type": "feature",
        "language": "python",
        "complexity": 3,
        "available_planner_models": json.dumps([STRONG]),
        "available_coder_models": json.dumps(coders),
        "available_reviewer_models": json.dumps([STRONG]),
        "workflow_stages": '["plan","code","review"]',
        "routing_objective": objective,
        **extra,
    }
    return model.predict(None, pd.DataFrame([row])).iloc[0]["recommended_strategy"]


def test_strong_planner_and_reviewer_do_not_hide_a_weak_coder(tmp_path: Path) -> None:
    rows = _rows(STRONG, 32, 8) + _rows(WEAK, 8, 32)
    assert _route(_model(tmp_path, rows, ttr.ESTIMATOR_LEGACY), [STRONG, WEAK])["coder_model"] == (
        WEAK
    )
    route = _route(_model(tmp_path, rows), [STRONG, WEAK])
    assert route["coder_model"] == STRONG
    assert "passes the lowest_cost bar" in route["rationale"]


def test_cheapest_coder_near_the_best_wins(tmp_path: Path) -> None:
    rows = _rows(STRONG, 32, 8) + _rows(CLOSE, 31, 9) + _rows(WEAK, 8, 32)
    assert _route(_model(tmp_path, rows), [STRONG, CLOSE, WEAK])["coder_model"] == CLOSE


def test_untested_coder_does_not_pass_or_set_the_bar(tmp_path: Path) -> None:
    rows = _rows(STRONG, 20, 20)
    model = _model(tmp_path, rows)
    for objective in ttr.STRATEGY_OBJECTIVES:
        assert _route(model, [STRONG, UNSEEN], objective)["coder_model"] == STRONG


def test_only_untested_coders_still_returns_a_flagged_route(tmp_path: Path) -> None:
    route = _route(_model(tmp_path, _rows(STRONG, 20, 20)), [UNSEEN])
    assert route["coder_model"] == UNSEEN
    assert route["role_evidence"]["coder"]["exploratory"] is True


def test_cost_is_not_the_first_key_when_no_coder_passes(tmp_path: Path) -> None:
    # Too few outcomes for either to be proven, so nothing clears the bar.
    rows = _rows(STRONG, 6, 0) + _rows(WEAK, 0, 6)
    assert _route(_model(tmp_path, rows), [STRONG, WEAK])["coder_model"] == STRONG


def test_a_few_similar_tasks_do_not_replace_a_models_record(tmp_path: Path) -> None:
    other = {"task_type": "docs", "language": "ruby", "complexity": 9}
    rows = _rows(STRONG, 38, 0) + _rows(WEAK, 2, 0) + _rows(WEAK, 5, 55, **other)
    model = _model(tmp_path, rows)
    assert _route(model, [WEAK])["estimated_success_under_budget"] < 0.5
    assert _route(model, [STRONG, WEAK])["coder_model"] == STRONG


def test_tied_neighbors_are_not_picked_by_outcome(tmp_path: Path) -> None:
    old = {"timestamp": "2026-10-01T00:00:00Z"}
    model = _model(tmp_path, _rows(WEAK, 40, 0, **old) + _rows(WEAK, 0, 40))
    neighbors = model._nearest_neighbors(ttr._normalize_serving_features({"task_type": "feature"}))
    assert not neighbors["completed_successfully"].any()


def test_recent_outcomes_count_more(tmp_path: Path) -> None:
    old = {"timestamp": "2026-03-01T00:00:00Z"}
    declined = _route(_model(tmp_path, _rows(WEAK, 20, 0, **old) + _rows(WEAK, 0, 20)), [WEAK])
    improved = _route(_model(tmp_path, _rows(WEAK, 0, 20, **old) + _rows(WEAK, 20, 0)), [WEAK])
    assert declined["estimated_success_under_budget"] < 0.3
    assert improved["estimated_success_under_budget"] > 0.7


def test_quality_score_does_not_pad_success(tmp_path: Path) -> None:
    # Every row scores 0.9, but none succeeded.
    route = _route(_model(tmp_path, _rows(WEAK, 0, 40)), [WEAK])
    assert route["estimated_success_under_budget"] == pytest.approx(0.0)


def test_route_without_coding_is_judged_by_its_reviewer(tmp_path: Path) -> None:
    rows = _rows(CLOSE, 36, 4) + _rows(CLOSE, 4, 36, reviewer_model=WEAK)
    route = _route(
        _model(tmp_path, rows),
        [CLOSE],
        available_reviewer_models=json.dumps([STRONG, WEAK]),
        workflow_stages='["review"]',
    )
    assert route["coder_model"] is None
    assert route["reviewer_model"] == STRONG


def test_pickled_model_gives_the_same_route(tmp_path: Path) -> None:
    model = _model(tmp_path, _rows(STRONG, 32, 8) + _rows(WEAK, 8, 32))
    restored = pickle.loads(pickle.dumps(model))  # noqa: S301
    assert restored.estimator == ttr.ESTIMATOR_CODER_GATED
    assert _route(restored, [STRONG, WEAK]) == _route(model, [STRONG, WEAK])


def test_public_strategy_shape_is_unchanged(tmp_path: Path) -> None:
    rows = _rows(STRONG, 32, 8)
    legacy = _route(_model(tmp_path, rows, ttr.ESTIMATOR_LEGACY), [STRONG])
    assert _route(_model(tmp_path, rows), [STRONG]).keys() == legacy.keys()
