"""HOK-3427: Model 30 serves the native models Wavemill is about to offer.

Wavemill will put certified OpenRouter models in its per-stage pools (HOK-3429).
Serving must resolve every spelling Wavemill sends, for every role, and the price
table baked into a registered model must price each one; an unknown or unpriced
id is dropped from the pool or never surfaces for lowest_cost.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from src.api.endpoints import model_30_adapter
from src.model_30 import model_identity
from src.models import technical_task_router as ttr

# Wavemill spelling -> Model 30 public id.
NATIVE_MODELS = {
    "kimi-k3": "kimi-k3",
    "kimi-k3.1-pro": "kimi-k3.1-pro",
    "kimi-k2.7-code": "kimi-k2.7-code",
    "glm-5.3": "glm-5.3",
    "glm-5.3-flash": "glm-5.3-flash",
    "qwen-3-coder": "qwen3-coder",
    "deepseek-v4-flash": "deepseek-v4-flash",
    "deepseek-v4-pro": "deepseek-v4-pro",
}
PROVIDER_IDS = {
    "moonshotai/kimi-k3": "kimi-k3",
    "moonshotai/kimi-k3.1-pro": "kimi-k3.1-pro",
    "z-ai/glm-5.3": "glm-5.3",
    "z-ai/glm-5.3-flash": "glm-5.3-flash",
    "qwen/qwen3-coder": "qwen3-coder",
}
ROLES = ("planner", "coder", "reviewer")
FRONTIER = "claude-opus-4-7"
# Frontier and direct-provider models already in Wavemill's ladders that the
# allowlist also dropped. They are priced from their eval records' snapshots, so
# they are not in the snapshot-free price-table test below.
WAVEMILL_LADDER_MODELS = {
    "claude-opus-5-5": ROLES,
    "gpt-6-sol": ROLES,
    "gpt-6.1-terra": ROLES,
    "gpt-6-luna": ("coder", "reviewer"),
    "deepseek-chat": ROLES,
    "claude-fable-5-2": ROLES,
    "claude-opus-5-6": ROLES,
    "claude-sonnet-5-6": ROLES,
    "claude-sonnet-5-5": ROLES,
    "claude-haiku-5-5": ("reviewer",),
    "gpt-6.3-astra": ROLES,
    "gpt-6.2-astra": ROLES,
    "gpt-6-astra": ROLES,
    "gpt-6.2-sol": ROLES,
    "gpt-6.1-sol": ROLES,
}
# USD per million input / output tokens, from the providers' pricing pages.
CURRENT_FRONTIER_PRICES = {
    "claude-fable-5-2": (8, 40),
    "claude-opus-5-6": (4, 20),
    "claude-sonnet-5-6": (2, 10),
    "claude-sonnet-5-5": (2, 10),
    "claude-haiku-5-5": (0.1, 0.5),
    "gpt-6.3-astra": (8, 40),
    "gpt-6.2-astra": (8, 40),
    "gpt-6-astra": (10, 50),
    "gpt-6.2-sol": (2, 10),
    "gpt-6.1-sol": (2, 10),
}


def _inputs(pool: list[str], role: str | None = None, objective: str = "lowest_cost") -> dict:
    routing: dict = {"objective": objective, "max_cost_usd": 25}
    if role is None:
        routing["available_models"] = pool
    else:
        routing[f"available_{role}_models"] = pool
    return {
        "task": {"description": "Add retry handling to the webhook worker", "task_type": "feature"},
        "routing": routing,
    }


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    ("spelling", "public_id"), sorted({**NATIVE_MODELS, **PROVIDER_IDS}.items())
)
def test_every_native_spelling_resolves_for_every_role(
    spelling: str, public_id: str, role: str
) -> None:
    validated = model_30_adapter.validate_nested_model_30_inputs(_inputs([spelling], role))
    row = model_30_adapter.model_30_inputs_to_features(validated).iloc[0]

    assert row[f"available_{role}_models"] == [public_id]


@pytest.mark.parametrize(
    ("model_id", "role"),
    [(model, role) for model, roles in WAVEMILL_LADDER_MODELS.items() for role in roles],
)
def test_wavemill_ladder_models_resolve_for_their_roles(model_id: str, role: str) -> None:
    validated = model_30_adapter.validate_nested_model_30_inputs(_inputs([model_id], role))
    row = model_30_adapter.model_30_inputs_to_features(validated).iloc[0]

    assert row[f"available_{role}_models"] == [model_id]


@pytest.mark.parametrize("spelling", ["gpt-5.6-terra", "openai/gpt-5.6-terra", "GPT-5.6-Terra"])
@pytest.mark.parametrize("role", ROLES)
def test_retiring_terra_is_not_served_and_resolves_to_its_successor(
    spelling: str, role: str
) -> None:
    """HOK-3518: OpenAI retires GPT-5.6 Terra on 2026-12-23; route to GPT-6.1 Terra instead."""
    resolution = model_30_adapter._resolve_role_pool([spelling], role=role)

    assert resolution.accepted == ["gpt-6.1-terra"]
    assert resolution.substitutions == {spelling: ["gpt-6.1-terra"]}
    assert resolution.rejected == {}


@pytest.mark.parametrize("model_id", sorted(CURRENT_FRONTIER_PRICES))
def test_current_frontier_models_are_priced_from_the_published_table(model_id: str) -> None:
    price = model_identity.build_price_table([])[model_id]
    input_usd, output_usd = CURRENT_FRONTIER_PRICES[model_id]

    assert price["input_per_token"] == pytest.approx(input_usd / 1e6)
    assert price["output_per_token"] == pytest.approx(output_usd / 1e6)


def test_haiku_5_5_is_not_offered_as_a_coder_before_it_has_evidence() -> None:
    """Its price alone would make it the lowest_cost coder for every task."""
    resolution = model_30_adapter._resolve_role_pool(
        ["claude-haiku-5-5", "claude-sonnet-5-6"], role="coder"
    )

    assert resolution.accepted == ["claude-sonnet-5-6"]
    assert resolution.rejected == {"claude-haiku-5-5": "not_eligible_for_role"}


@pytest.mark.parametrize(
    ("retired", "successor"), [("gpt-5", "gpt-6.2-sol"), ("gpt-5-mini", "gpt-6.1-terra")]
)
def test_shut_down_gpt_5_models_resolve_to_openai_replacements(
    retired: str, successor: str
) -> None:
    for spelling in (retired, f"openai/{retired}"):
        resolution = model_30_adapter._resolve_role_pool([spelling], role="coder")

        assert resolution.accepted == [successor]
        assert resolution.substitutions == {spelling: [successor]}


def test_successor_terra_is_priced_from_the_published_table() -> None:
    price = model_identity.build_price_table([]).get("gpt-6.1-terra")

    assert price is not None
    assert price["input_per_token"] == pytest.approx(1e-06)
    assert price["output_per_token"] == pytest.approx(5e-06)


def test_retiring_terra_evidence_reaches_its_successor_only_as_borrowed() -> None:
    rows = pd.DataFrame({"coder_model": ["gpt-5.6-terra", "gpt-6.1-terra"], "success": [1, 1]})

    evidence = ttr._effective_role_evidence(rows, "coder_model", ["gpt-6.1-terra"])

    by_source = evidence.set_index("_source_model_id")
    assert set(evidence["_effective_model_id"]) == {"gpt-6.1-terra"}
    assert by_source.loc["gpt-5.6-terra", "_evidence_source"] == "borrowed"
    assert by_source.loc["gpt-5.6-terra", "_evidence_weight"] == ttr.BORROWED_EVIDENCE_WEIGHT
    assert by_source.loc["gpt-6.1-terra", "_evidence_source"] == "direct"


@pytest.mark.parametrize("public_id", sorted(set(NATIVE_MODELS.values())))
def test_registration_price_table_prices_every_native_model(public_id: str) -> None:
    # The table ``build_router_corpus.py --prices-output`` writes for ``--router-prices``.
    table = model_identity.build_price_table([])

    price = table.get(public_id)
    assert price is not None, f"{public_id} would have no baked price, so lowest_cost never sees it"
    assert price["input_per_token"] and price["output_per_token"]


def _router(tmp_path: Path) -> ttr.TechnicalTaskRouterModel:
    """A router trained on frontier-only history, priced like a real registration."""
    rows = [
        {
            "task_type": "feature",
            "language": "python",
            "domain": "backend",
            "complexity": 3,
            "max_cost_usd": 25,
            "available_planner_models": json.dumps([FRONTIER]),
            "available_coder_models": json.dumps([FRONTIER]),
            "available_reviewer_models": json.dumps([FRONTIER]),
            "planner_model": FRONTIER,
            "coder_model": FRONTIER,
            "reviewer_model": FRONTIER,
            "completed_successfully": "true" if i % 4 else "false",
            "score": 0.85,
            "under_budget": "true",
            "actual_cost_usd": 12.0 + i,
            "planner_input_tokens": 1000,
            "planner_cache_tokens": 0,
            "planner_output_tokens": 500,
            "coder_input_tokens": 200_000,
            "coder_cache_tokens": 1_000_000,
            "coder_output_tokens": 30_000,
            "reviewer_input_tokens": 100_000,
            "reviewer_cache_tokens": 0,
            "reviewer_output_tokens": 5_000,
            "aux_cost_usd": 0.0,
        }
        for i in range(8)
    ]
    dataset = tmp_path / "router.csv"
    pd.DataFrame(rows).to_csv(dataset, index=False)
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps(
            {
                "schema_version": "model_30_router_model_prices/v1",
                "prices": model_identity.build_price_table([]),
            }
        )
    )
    model = ttr.TechnicalTaskRouterModel(k_neighbors=8)
    model.load_context(
        type(
            "C",
            (),
            {
                "artifacts": {
                    ttr.ROUTER_DATASET_ARTIFACT: str(dataset),
                    ttr.ROUTER_PRICES_ARTIFACT: str(prices),
                }
            },
        )()
    )
    return model


@pytest.mark.parametrize("objective", ["lowest_cost", "highest_reliability"])
def test_pool_of_wavemill_native_models_predicts_end_to_end(tmp_path: Path, objective: str) -> None:
    pool = [FRONTIER, *NATIVE_MODELS]
    validated = model_30_adapter.validate_nested_model_30_inputs(_inputs(pool, objective=objective))
    features = model_30_adapter.model_30_inputs_to_features(validated)

    strategy = _router(tmp_path).predict(None, features).iloc[0]["recommended_strategy"]

    assert strategy["objective"] == objective
    assert strategy["estimated_cost_usd"] > 0
    if objective == "lowest_cost":
        chosen = {strategy["planner_model"], strategy["coder_model"], strategy["reviewer_model"]}
        assert chosen & set(NATIVE_MODELS.values()), chosen
