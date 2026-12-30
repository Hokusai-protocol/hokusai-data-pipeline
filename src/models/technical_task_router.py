"""Callable MLflow pyfunc model for the Wavemill Technical Task Router.

Registry authentication is handled outside this artifact by MLflow SDK
environment such as ``MLFLOW_TRACKING_TOKEN``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from itertools import product
from typing import Any

import mlflow.pyfunc
import pandas as pd

ROUTER_DATASET_ARTIFACT = "router_dataset"
# HOK-3401: optional per-model price table (USD per token) shipped with the artifact.
ROUTER_PRICES_ARTIFACT = "router_model_prices"
# lowest_cost recommends the cheapest route whose estimated success clears this
# floor (decided 2026-11-02). Below it, cost is no longer the primary sort key.
LOWEST_COST_SUCCESS_FLOOR = 0.60
# Catalog models with fewer than this many direct outcomes are exploratory: their
# success estimate is shrunk toward EXPLORATION_SUCCESS_PRIOR and flagged.
EXPLORATION_MIN_DIRECT_SUPPORT = 3
EXPLORATION_SUCCESS_PRIOR = 0.62
CHEAP_CANDIDATES_PER_ROLE = 2
# Routes with fewer exact historical matches than this use the token x price cost.
PRICE_COST_MIN_EXACT_SUPPORT = 3
# Token profiles need this many rows before a
# neighborhood is trusted over the dataset-wide median.
MIN_TOKEN_PROFILE_ROWS = 3
ROLE_TOKEN_COLUMNS = ("input_tokens", "cache_tokens", "output_tokens")
MODEL_NAME = "Technical Task Router"
BORROWED_EVIDENCE_WEIGHT = 0.75
# HOK-3400: how a route's success estimate is formed. Stored with each model version;
# artifacts without the setting keep the original estimator.
#   legacy: exact-route rate when any exact match exists, else a role-level average
#           on a different success definition (two scales for one comparison).
#   shrunk: one estimator for every route. The exact-route rate is shrunk toward the
#           role-level prior by its support; the prior uses the same success definition.
ESTIMATOR_LEGACY = "legacy"
ESTIMATOR_SHRUNK = "shrunk"
#   coder_gated: a route is as good as its coder (or its last stage when nothing is
#           coded). Uses the plain success rate over the model's whole recency-weighted
#           history, and lowest_cost only accepts coders close to the best proven one.
ESTIMATOR_CODER_GATED = "coder_gated"
ESTIMATORS = (ESTIMATOR_LEGACY, ESTIMATOR_SHRUNK, ESTIMATOR_CODER_GATED)
# coder_gated: lowest_cost accepts coders within this many success points of the best
# proven coder in the allowed pool. Relative, because absolute success rates drift.
CODER_GATE_MARGIN = 0.10
# Outcomes needed before a coder is proven. Unproven coders neither pass nor set the bar.
CODER_GATE_MIN_EVIDENCE = 10.0
# An outcome this many days older than the newest one counts half.
HISTORY_HALF_LIFE_DAYS = 45.0
# Pseudo-counts: a model's history is shrunk toward the overall success rate, and its
# results on similar tasks are shrunk toward its history.
HISTORY_PRIOR_STRENGTH = 10.0
NEIGHBOR_PRIOR_STRENGTH = 5.0
# Pseudo-count for the role-level prior; the same evidence threshold as exploration.
ROUTE_PRIOR_STRENGTH = float(EXPLORATION_MIN_DIRECT_SUPPORT)
# Exact-route success blends outcome and quality score with these weights; the shrunk
# estimator's role-level prior uses the same blend so both sides share one scale.
ROUTE_SUCCESS_WEIGHT = 0.7
ROUTE_QUALITY_WEIGHT = 0.3

ROLE_COLUMNS = {
    "planner": "planner_model",
    "coder": "coder_model",
    "reviewer": "reviewer_model",
}

AVAILABLE_COLUMNS = {
    "planner": ("available_planner_models", "planner_models", "allowed_models"),
    "coder": ("available_coder_models", "coder_models", "allowed_models"),
    "reviewer": ("available_reviewer_models", "reviewer_models", "allowed_models"),
}

ROLE_STAGES = {
    "planner": "plan",
    "coder": "code",
    "reviewer": "review",
}

STRATEGY_OBJECTIVES = ("lowest_cost", "fastest_completion", "highest_reliability")

MODEL_SUCCESSOR_MAP = {
    "claude-sonnet-4-5-20250929": (
        "claude-sonnet-4-6",
        "anthropic/claude-sonnet-4.6",
    ),
    "claude-sonnet-4-5-20251001": (
        "claude-sonnet-4-6",
        "anthropic/claude-sonnet-4.6",
    ),
    "claude-sonnet-4.5": (
        "claude-sonnet-4-6",
        "anthropic/claude-sonnet-4.6",
    ),
    "gpt-5.3-codex": (
        "gpt-5.4",
        "openai/gpt-5.4",
        "gpt-5.2-codex",
        "openai/gpt-5.2-codex",
    ),
    "gpt-5.1-codex": (
        "gpt-5.2-codex",
        "openai/gpt-5.2-codex",
        "gpt-5.4",
        "openai/gpt-5.4",
    ),
    "gpt-5.6-terra": (
        "gpt-6.1-terra",
        "openai/gpt-6.1-terra",
    ),
    "openai/gpt-5.6-terra": (
        "gpt-6.1-terra",
        "openai/gpt-6.1-terra",
    ),
    "gpt-5": (
        "gpt-6.2-sol",
        "openai/gpt-6.2-sol",
    ),
    "openai/gpt-5": (
        "gpt-6.2-sol",
        "openai/gpt-6.2-sol",
    ),
    "gpt-5-mini": (
        "gpt-6.1-terra",
        "openai/gpt-6.1-terra",
    ),
    "openai/gpt-5-mini": (
        "gpt-6.1-terra",
        "openai/gpt-6.1-terra",
    ),
}

FEATURE_DEFAULTS = {
    "task_type": "unknown",
    "language": "unknown",
    "domain": "backend",
    "repo_size_bucket": "medium",
    "files_touched_bucket": "2_5",
    "description_length_bucket": "medium",
    "risk_level": "low",
}


@dataclass(frozen=True)
class NormalizedServingFeatures:
    """Serving features plus counts of defaults applied while producing them."""

    features: dict[str, Any]
    default_counts: dict[str, dict[str, int]]


@dataclass
class _FeatureDefaultTracker:
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    emit_metrics: bool = True

    def record(self: _FeatureDefaultTracker, feature: str, reason: str) -> None:
        feature_counts = self.counts.setdefault(feature, {})
        feature_counts[reason] = feature_counts.get(reason, 0) + 1
        if self.emit_metrics:
            _record_feature_default_metric(feature, reason)

    def merge(self: _FeatureDefaultTracker, other: _FeatureDefaultTracker) -> None:
        for feature, reason_counts in other.counts.items():
            feature_counts = self.counts.setdefault(feature, {})
            for reason, count in reason_counts.items():
                feature_counts[reason] = feature_counts.get(reason, 0) + count

    def as_dict(self: _FeatureDefaultTracker) -> dict[str, dict[str, int]]:
        return {
            feature: dict(reason_counts) for feature, reason_counts in sorted(self.counts.items())
        }


@dataclass(frozen=True)
class RoleChoice:
    """Selected model and quality estimates for one workflow role."""

    model_id: str
    score: float
    support: int
    expected_success: float
    estimated_cost_usd: float | None
    direct_support: int = 0
    borrowed_support: int = 0
    borrowed_from: dict[str, int] | None = None
    exploratory: bool = False
    # HOK-3400: role-level success on the exact-route definition (success under
    # budget blended with quality). None for choices built without outcome rows.
    route_success: float | None = None


@dataclass(frozen=True)
class StrategyCandidate:
    """Estimated workflow route for one candidate strategy."""

    objective: str
    planner_model: str | None
    coder_model: str | None
    reviewer_model: str | None
    stages: list[str]
    estimated_success_under_budget: float
    estimated_cost_usd: float
    estimated_duration_seconds: float | None
    confidence: float
    support: int
    rationale: str
    role_evidence: dict[str, dict[str, Any]]
    # coder_gated only: whether the route's coder is close enough to the best proven
    # coder for lowest_cost. None under the other estimators.
    passes_coder_gate: bool | None = None

    def to_dict(self: StrategyCandidate) -> dict[str, Any]:
        """Return a public response-friendly strategy mapping."""
        return {
            "objective": self.objective,
            "planner_model": self.planner_model,
            "coder_model": self.coder_model,
            "reviewer_model": self.reviewer_model,
            "stages": self.stages,
            "estimated_success_under_budget": self.estimated_success_under_budget,
            "estimated_cost_usd": self.estimated_cost_usd,
            "estimated_duration_seconds": self.estimated_duration_seconds,
            "confidence": self.confidence,
            "support": self.support,
            "rationale": self.rationale,
            "role_evidence": self.role_evidence,
        }


@dataclass(frozen=True)
class _ModelHistory:
    """One model's success estimate for a role, from all of its outcomes."""

    model_id: str
    success: float
    evidence: float

    @property
    def proven(self: _ModelHistory) -> bool:
        """Return whether there are enough outcomes to trust the estimate."""
        return self.evidence >= CODER_GATE_MIN_EVIDENCE


@dataclass(frozen=True)
class _CoderGate:
    """Success estimates for the role that decides a route, and the lowest_cost bar."""

    role: str
    histories: dict[str, _ModelHistory]
    best: _ModelHistory | None

    def passes(self: _CoderGate, model_id: str) -> bool:
        """Return whether *model_id* is proven and close enough to the best proven model."""
        history = self.histories.get(model_id)
        if self.best is None or history is None or not history.proven:
            return False
        return history.success >= self.best.success - CODER_GATE_MARGIN

    def explain(self: _CoderGate, model_id: str) -> str:
        """Return a rationale sentence for *model_id*."""
        history = self.histories[model_id]
        text = (
            f" {self.role.capitalize()} {model_id} succeeds an estimated "
            f"{history.success:.0%} of the time ({history.evidence:g} outcomes)"
        )
        if self.best is None:
            return f"{text}; no allowed {self.role} has enough outcomes to compare with."
        verdict = "passes" if self.passes(model_id) else "misses"
        return (
            f"{text} and {verdict} the lowest_cost bar of "
            f"{self.best.success - CODER_GATE_MARGIN:.0%} "
            f"(best proven: {self.best.model_id}, {self.best.success:.0%})."
        )


@dataclass(frozen=True)
class _StrategyRanking:
    """Ranked feasible routes plus diagnostics for the generated candidate set."""

    strategies: dict[str, list[StrategyCandidate]]
    diagnostics: dict[str, Any]


class TechnicalTaskRouterModel(mlflow.pyfunc.PythonModel):
    """Route technical tasks to the historically best Wavemill model set.

    The model is intentionally artifact-backed: ``load_context`` reads the
    Wavemill router dataset CSV and ``predict`` performs deterministic
    nearest-neighbor ranking over that learned history. This makes the MLflow
    artifact a callable inference model rather than a wrapper around raw data.
    Internal evaluation paths also consume per-neighbor provenance that is not
    exposed through the public Model 30 adapter response.
    """

    def __init__(
        self: TechnicalTaskRouterModel,
        *,
        k_neighbors: int = 40,
        estimator: str = ESTIMATOR_LEGACY,
    ) -> None:
        if estimator not in ESTIMATORS:
            raise ValueError(f"Unknown estimator {estimator!r}; expected one of {ESTIMATORS}")
        self.k_neighbors = k_neighbors
        self.estimator = estimator
        self._dataset: pd.DataFrame | None = None
        self._prices: dict[str, dict[str, float | None]] = {}
        self._dataset_role_profiles: dict[str, tuple[float, float, float] | None] = {}
        self._profile_cache: tuple[pd.DataFrame, dict[str, Any]] | None = None
        self._outcome_cache: tuple[pd.DataFrame, pd.DataFrame] | None = None
        self._global_defaults: dict[str, RoleChoice] = {}

    def __getstate__(self: TechnicalTaskRouterModel) -> dict[str, Any]:
        """Return a deterministic serializer state for cloudpickle round-trips."""
        dataset_state: dict[str, Any] | None = None
        if self._dataset is not None:
            dataset_state = {
                "columns": list(self._dataset.columns),
                "data": self._dataset.to_dict(orient="split")["data"],
            }

        defaults_state = {
            role: {
                "model_id": choice.model_id,
                "score": choice.score,
                "support": choice.support,
                "expected_success": choice.expected_success,
                "estimated_cost_usd": choice.estimated_cost_usd,
                "direct_support": choice.direct_support,
                "borrowed_support": choice.borrowed_support,
                "borrowed_from": choice.borrowed_from,
            }
            for role, choice in self._global_defaults.items()
        }

        state = {
            "k_neighbors": self.k_neighbors,
            "dataset_state": dataset_state,
            "global_defaults_state": defaults_state,
            "prices_state": dict(sorted(getattr(self, "_prices", {}).items())),
        }
        # Written only when not legacy, so legacy artifacts keep byte-identical state
        # (and therefore their commitment).
        estimator = getattr(self, "estimator", ESTIMATOR_LEGACY)
        if estimator != ESTIMATOR_LEGACY:
            state["estimator"] = estimator
        return state

    def __setstate__(self: TechnicalTaskRouterModel, state: dict[str, Any]) -> None:
        """Restore the deterministic serializer state from cloudpickle."""
        self.k_neighbors = int(state.get("k_neighbors", 40))
        self.estimator = str(state.get("estimator", ESTIMATOR_LEGACY))
        if self.estimator not in ESTIMATORS:
            raise ValueError(f"Unknown estimator {self.estimator!r} in model state")
        self._prices = dict(state.get("prices_state") or {})
        self._dataset_role_profiles = {}
        self._profile_cache = None
        self._outcome_cache = None

        if "dataset_state" in state:
            dataset_state = state["dataset_state"]
            if dataset_state is None:
                self._dataset = None
            else:
                self._dataset = pd.DataFrame(
                    data=dataset_state["data"],
                    columns=dataset_state["columns"],
                )
        else:
            # Older MLflow artifacts were pickled before the deterministic
            # serializer existed. Preserve any embedded dataset if present;
            # otherwise MLflow will populate it via load_context().
            self._dataset = state.get("_dataset")

        if "global_defaults_state" in state:
            self._global_defaults = {
                role: RoleChoice(**choice_state)
                for role, choice_state in state["global_defaults_state"].items()
            }
        else:
            self._global_defaults = state.get("_global_defaults") or {}

    def load_context(
        self: TechnicalTaskRouterModel,
        context: mlflow.pyfunc.PythonModelContext,
    ) -> None:
        """Load the Wavemill router CSV artifact required for inference."""
        dataset_path = context.artifacts.get(ROUTER_DATASET_ARTIFACT)
        if not dataset_path:
            raise ValueError(f"Missing required MLflow artifact: {ROUTER_DATASET_ARTIFACT}")

        dataset = pd.read_csv(dataset_path)
        self._dataset = _prepare_dataset(dataset)
        prices_path = context.artifacts.get(ROUTER_PRICES_ARTIFACT)
        self._prices = _load_prices(prices_path) if prices_path else {}
        self._dataset_role_profiles = {
            role: _token_profile(self._dataset, role) for role in ROLE_COLUMNS
        }
        self._profile_cache = None
        self._global_defaults = {
            role: self._rank_role(role, self._dataset, {}, [])[0] for role in ROLE_COLUMNS
        }

    def predict(
        self: TechnicalTaskRouterModel,
        context: Any,
        model_input: Any,
        params: dict[str, Any] | None = None,
    ) -> pd.DataFrame:
        """Return route predictions for the serving feature frame."""
        del context, params
        if self._dataset is None:
            raise RuntimeError("TechnicalTaskRouterModel.load_context() has not been called")

        frame = _coerce_input_frame(model_input)
        batch_defaults = _FeatureDefaultTracker(emit_metrics=False)
        predictions = [
            self._predict_row(row.to_dict(), default_tracker=batch_defaults)
            for _, row in frame.iterrows()
        ]
        result = pd.DataFrame(predictions)
        result.attrs["feature_default_counts"] = batch_defaults.as_dict()
        return result

    def _predict_row(
        self: TechnicalTaskRouterModel,
        raw_row: dict[str, Any],
        *,
        default_tracker: _FeatureDefaultTracker | None = None,
    ) -> dict[str, Any]:
        normalized = _normalize_serving_features_with_counts(raw_row)
        features = normalized.features
        if default_tracker is not None:
            default_tracker.merge(
                _FeatureDefaultTracker(counts=normalized.default_counts, emit_metrics=False)
            )
        neighbors = self._nearest_neighbors(features)
        ranking = self._rank_strategies_with_diagnostics(neighbors, features)
        strategies = ranking.strategies
        recommended_strategy = _recommended_strategy(strategies, features["routing_objective"])
        alternatives = _strategy_alternatives(strategies, recommended_strategy)
        tradeoffs = {
            objective: strategies[objective][0].to_dict() if strategies[objective] else None
            for objective in STRATEGY_OBJECTIVES
        }
        nearest_neighbors = _nearest_neighbors_summary(neighbors)

        role_choices = {
            role: self._strategy_role_choice(recommended_strategy, role, neighbors, features)
            for role in ROLE_COLUMNS
        }
        selected_models = _unique_ordered(
            [role_choices[role].model_id for role in ROLE_COLUMNS if role_choices[role] is not None]
        )
        selected_model = recommended_strategy.coder_model or _first_nonempty(selected_models)
        estimated_cost = recommended_strategy.estimated_cost_usd
        confidence = recommended_strategy.confidence

        rationale = (
            f"Selected coder {selected_model} from {len(neighbors)} nearest Wavemill "
            f"router row(s); planner={recommended_strategy.planner_model}, "
            f"reviewer={recommended_strategy.reviewer_model}, estimated_cost_usd="
            f"{estimated_cost:.6f}."
        )
        if ranking.diagnostics.get("budget_exceeded"):
            cheapest = strategies["lowest_cost"][0]
            rationale += (
                f" No route fits max_cost_usd={ranking.diagnostics['max_cost_usd']:.6f}; "
                f"returning the best {recommended_strategy.objective} route. The lowest-cost "
                f"route (estimated_cost_usd={cheapest.estimated_cost_usd:.6f}) is in "
                "tradeoffs.lowest_cost."
            )

        return {
            "selected_model": selected_model,
            "selected_models": selected_models,
            "confidence": confidence,
            "rationale": rationale,
            "estimated_cost_usd": estimated_cost,
            "recommended_strategy": recommended_strategy.to_dict(),
            "alternatives": [strategy.to_dict() for strategy in alternatives],
            "tradeoffs": tradeoffs,
            "diagnostics": ranking.diagnostics,
            "nearest_neighbors": nearest_neighbors,
            "neighbor_provenance": _neighbor_provenance(neighbors),
        }

    def _rank_strategies(
        self: TechnicalTaskRouterModel,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> dict[str, list[StrategyCandidate]]:
        """Return feasible objective rankings for internal evaluation callers."""
        return self._rank_strategies_with_diagnostics(neighbors, features).strategies

    def _rank_strategies_with_diagnostics(
        self: TechnicalTaskRouterModel,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> _StrategyRanking:
        candidates = self._strategy_candidates(neighbors, features)
        route_candidates = [
            candidate for candidate in candidates if candidate.objective == "highest_reliability"
        ]
        max_cost = _feature_float(features, "max_cost_usd")
        feasible_candidates = [
            candidate
            for candidate in candidates
            if max_cost is None or candidate.estimated_cost_usd <= max_cost
        ]
        feasible_routes = [
            candidate
            for candidate in feasible_candidates
            if candidate.objective == "highest_reliability"
        ]
        budget_exceeded = False
        if not feasible_routes:
            if max_cost is None or not route_candidates:
                raise ValueError("No routing strategies could be generated")
            # Nothing fits the budget: still answer with the best route for each
            # objective, ranked as usual, and flag it so callers and the
            # benchmark scorers can treat the recommendation as over budget.
            budget_exceeded = True
            feasible_candidates = candidates

        strategies = {
            objective: sorted(
                (
                    candidate
                    for candidate in feasible_candidates
                    if candidate.objective == objective
                ),
                key=lambda candidate: _strategy_sort_key(candidate, objective),
            )
            for objective in STRATEGY_OBJECTIVES
        }
        return _StrategyRanking(
            strategies=strategies,
            diagnostics=_strategy_diagnostics(
                route_candidates,
                feasible_routes,
                strategies,
                max_cost=max_cost,
                budget_exceeded=budget_exceeded,
            ),
        )

    def _strategy_candidates(
        self: TechnicalTaskRouterModel,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> list[StrategyCandidate]:
        stages = features["workflow_stages"]
        gate = self._coder_gate(neighbors, features)
        role_options: dict[str, list[RoleChoice | None]] = {}
        for role in ROLE_COLUMNS:
            if ROLE_STAGES[role] not in stages:
                role_options[role] = [None]
                continue
            allowed_models = _role_allowed_models(role, features)
            if gate is not None and role == gate.role:
                role_options[role] = self._gated_shortlist(gate, neighbors, features)
                continue
            ranked = self._rank_role(role, neighbors, features, allowed_models)
            if not ranked:
                ranked = self._rank_role(role, self._dataset, features, allowed_models)
            if not ranked:
                ranked = [self._fallback_role_choice(role, features, allowed_models)]
            role_options[role] = _apply_preference_bonus(
                ranked,
                _parse_json_list(features.get("preferred_models")),
            )[:3]

        candidates: list[StrategyCandidate] = []
        combinations = product(
            role_options["planner"],
            role_options["coder"],
            role_options["reviewer"],
        )
        seen: set[tuple[str | None, str | None, str | None]] = set()
        for planner_choice, coder_choice, reviewer_choice in combinations:
            key = _strategy_key(planner_choice, coder_choice, reviewer_choice)
            if key in seen:
                continue
            seen.add(key)
            price_cost = self._price_route_cost(
                {"planner": planner_choice, "coder": coder_choice, "reviewer": reviewer_choice},
                neighbors,
            )
            for objective in STRATEGY_OBJECTIVES:
                candidates.append(
                    _estimate_strategy(
                        objective,
                        stages,
                        neighbors,
                        features,
                        planner_choice,
                        coder_choice,
                        reviewer_choice,
                        price_cost=price_cost,
                        estimator=self.estimator,
                        gate=gate,
                    )
                )
        candidates.extend(
            self._cheap_strategy_candidates(neighbors, features, role_options, seen, gate)
        )
        return candidates

    def _outcomes(self: TechnicalTaskRouterModel) -> pd.DataFrame:
        """Per-row ``success`` and recency ``weight`` for the whole dataset, memoized.

        Age is measured from the newest outcome, not the clock, so a model version
        always gives the same answer.
        """
        dataset = self._dataset
        if dataset is None:
            raise RuntimeError("TechnicalTaskRouterModel.load_context() has not been called")
        cache = getattr(self, "_outcome_cache", None)
        if cache is None or cache[0] is not dataset:
            weight = pd.Series(1.0, index=dataset.index)
            if "timestamp" in dataset.columns:
                observed = pd.to_datetime(
                    dataset["timestamp"], utc=True, errors="coerce", format="ISO8601"
                )
                if observed.notna().any():
                    # An undated row is treated as old as the oldest dated one.
                    age = observed.max() - observed.fillna(observed.min())
                    weight = 0.5 ** (age.dt.total_seconds() / 86400.0 / HISTORY_HALF_LIFE_DAYS)
            success = dataset["completed_successfully"].map(_coerce_bool).astype(float)
            cache = (dataset, pd.DataFrame({"success": success, "weight": weight}))
            self._outcome_cache = cache
        return cache[1]

    def _coder_gate(
        self: TechnicalTaskRouterModel,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> _CoderGate | None:
        """Estimate every allowed coder from its full history; None for other estimators.

        Estimates go overall rate -> model history -> model on similar tasks, each step
        shrunk toward the one before, so one or two similar tasks can't replace a
        model's record.
        """
        if getattr(self, "estimator", ESTIMATOR_LEGACY) != ESTIMATOR_CODER_GATED:
            return None
        stages = features["workflow_stages"]
        role = next(r for r in ("coder", "reviewer", "planner") if ROLE_STAGES[r] in stages)
        outcomes = self._outcomes()
        success, recency = outcomes["success"], outcomes["weight"]
        used = self._dataset[ROLE_COLUMNS[role]].astype(str)
        allowed = _unique_ordered(_role_allowed_models(role, features)) or sorted(set(used) - {""})
        overall = float((success * recency).sum() / recency.sum())
        is_neighbor = outcomes.index.isin(neighbors.index)
        histories: dict[str, _ModelHistory] = {}
        for model_id in allowed:
            # Same borrowing rule as _effective_role_evidence: a retired model's rows
            # count for its successor, unless the retired model is itself allowed.
            relevance = {
                source: 1.0
                if source == model_id
                else BORROWED_EVIDENCE_WEIGHT
                if source not in allowed and model_id in _successor_candidates(source)
                else 0.0
                for source in used.unique()
            }
            evidence = used.map(relevance)
            weight = evidence * recency
            wins = weight * success
            history = (wins.sum() + HISTORY_PRIOR_STRENGTH * overall) / (
                weight.sum() + HISTORY_PRIOR_STRENGTH
            )
            estimate = (wins[is_neighbor].sum() + NEIGHBOR_PRIOR_STRENGTH * history) / (
                weight[is_neighbor].sum() + NEIGHBOR_PRIOR_STRENGTH
            )
            histories[model_id] = _ModelHistory(
                model_id, round(float(estimate), 6), float(evidence.sum())
            )
        proven = [history for history in histories.values() if history.proven]
        best = max(proven, key=lambda h: (h.success, h.evidence, h.model_id), default=None)
        return _CoderGate(role, histories, best)

    def _gated_choice(
        self: TechnicalTaskRouterModel,
        gate: _CoderGate,
        model_id: str,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> RoleChoice:
        """Role choice for *model_id* carrying the gate's estimate."""
        history = gate.histories[model_id]
        return replace(
            self._evidence_or_prior_choice(gate.role, model_id, neighbors, features),
            score=history.success,
            expected_success=history.success,
            route_success=history.success,
            exploratory=not history.proven,
        )

    def _gated_shortlist(
        self: TechnicalTaskRouterModel,
        gate: _CoderGate,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> list[RoleChoice | None]:
        """Return the three most successful coders; unproven ones only when none is proven."""
        proven = [history for history in gate.histories.values() if history.proven]
        ranked = sorted(
            proven or gate.histories.values(), key=lambda h: (-h.success, -h.evidence, h.model_id)
        )
        preferred = _parse_json_list(features.get("preferred_models"))
        top = {h.model_id for h in ranked[:3]} | {
            h.model_id for h in ranked if h.model_id in preferred
        }
        choices = [
            self._gated_choice(gate, h.model_id, neighbors, features)
            for h in ranked
            if h.model_id in top
        ]
        return list(_apply_preference_bonus(choices, preferred)[:3])

    def _cheap_strategy_candidates(
        self: TechnicalTaskRouterModel,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
        role_options: dict[str, list[RoleChoice | None]],
        seen: set[tuple[str | None, str | None, str | None]],
        gate: _CoderGate | None = None,
    ) -> list[StrategyCandidate]:
        """lowest_cost candidates built from the cheapest priced models per role (HOK-3401).

        The quality shortlist alone never surfaces cheap models, even when the
        caller allows them. For each role this adds the CHEAP_CANDIDATES_PER_ROLE
        lowest token-cost models from the allowed pool, combined with the top
        quality choice, and scores those routes for lowest_cost only. Under
        coder_gated the added coders are the cheapest ones that pass the bar.
        """
        if not self._prices:
            return []
        stages = features["workflow_stages"]
        options: dict[str, list[RoleChoice | None]] = {}
        for role in ROLE_COLUMNS:
            quality = role_options.get(role) or [None]
            if quality == [None]:
                options[role] = [None]
                continue
            allowed = _role_allowed_models(role, features)
            already = {choice.model_id for choice in quality if choice is not None}
            priced = []
            gated = gate is not None and role == gate.role
            for model_id in allowed:
                if model_id in already or (gated and not gate.passes(model_id)):
                    continue
                cost = self._price_role_cost(role, model_id, neighbors)
                if cost is not None:
                    priced.append((cost, model_id))
            cheap = [
                self._gated_choice(gate, model_id, neighbors, features)
                if gated
                else self._evidence_or_prior_choice(role, model_id, neighbors, features)
                for _, model_id in sorted(priced)[:CHEAP_CANDIDATES_PER_ROLE]
            ]
            options[role] = [quality[0], *cheap]
        candidates: list[StrategyCandidate] = []
        for planner_choice, coder_choice, reviewer_choice in product(
            options["planner"], options["coder"], options["reviewer"]
        ):
            key = _strategy_key(planner_choice, coder_choice, reviewer_choice)
            if key in seen:
                continue
            seen.add(key)
            choices = {
                "planner": planner_choice,
                "coder": coder_choice,
                "reviewer": reviewer_choice,
            }
            candidates.append(
                _estimate_strategy(
                    "lowest_cost",
                    stages,
                    neighbors,
                    features,
                    planner_choice,
                    coder_choice,
                    reviewer_choice,
                    price_cost=self._price_route_cost(choices, neighbors),
                    estimator=self.estimator,
                    gate=gate,
                )
            )
        return candidates

    def _evidence_or_prior_choice(
        self: TechnicalTaskRouterModel,
        role: str,
        model_id: str,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> RoleChoice:
        """Role choice for *model_id*, shrunk toward the exploration prior when evidence is thin."""
        ranked = self._rank_role(role, neighbors, features, [model_id]) or self._rank_role(
            role, self._dataset, features, [model_id]
        )
        cost = self._price_role_cost(role, model_id, neighbors)
        if ranked and ranked[0].direct_support >= EXPLORATION_MIN_DIRECT_SUPPORT:
            return ranked[0]
        observed = ranked[0] if ranked else None
        n = float(observed.direct_support) if observed else 0.0
        k = float(EXPLORATION_MIN_DIRECT_SUPPORT)
        observed_success = observed.expected_success if observed else EXPLORATION_SUCCESS_PRIOR
        success = (n * observed_success + k * EXPLORATION_SUCCESS_PRIOR) / (n + k)
        observed_route = (
            observed.route_success
            if observed and observed.route_success is not None
            else observed_success
        )
        route_success = (n * observed_route + k * EXPLORATION_SUCCESS_PRIOR) / (n + k)
        return RoleChoice(
            model_id=model_id,
            score=round(0.5 * success, 6),
            support=observed.support if observed else 0,
            expected_success=round(_clamp(success, 0.0, 1.0), 6),
            estimated_cost_usd=cost,
            direct_support=observed.direct_support if observed else 0,
            borrowed_support=observed.borrowed_support if observed else 0,
            borrowed_from=(observed.borrowed_from if observed else {}) or {},
            exploratory=True,
            route_success=round(_clamp(route_success, 0.0, 1.0), 6),
        )

    def _neighbor_cache(self: TechnicalTaskRouterModel, neighbors: pd.DataFrame) -> dict[str, Any]:
        """Per-request memo for token profiles, keyed on the neighbors object.

        Holds a reference to *neighbors* and compares by identity: keying on
        ``id(neighbors)`` alone let a later request reuse a freed frame's id and
        read another task's profile. Callers keep the returned dict, so a
        concurrent request replacing the memo cannot mix results.
        """
        cache = getattr(self, "_profile_cache", None)
        if cache is None or cache[0] is not neighbors:
            cache = (neighbors, {})
            self._profile_cache = cache
        return cache[1]

    def _role_token_profile(
        self: TechnicalTaskRouterModel,
        role: str,
        neighbors: pd.DataFrame,
    ) -> tuple[float, float, float] | None:
        """Median (input, cache, output) tokens for *role* on similar tasks, model-agnostic."""
        memo = self._neighbor_cache(neighbors)
        if role not in memo:
            profile = _token_profile(neighbors, role)
            if profile is None:
                if not getattr(self, "_dataset_role_profiles", None) and self._dataset is not None:
                    self._dataset_role_profiles = {
                        r: _token_profile(self._dataset, r) for r in ROLE_COLUMNS
                    }
                profile = self._dataset_role_profiles.get(role)
            memo[role] = profile
        return memo[role]

    def _price_role_cost(
        self: TechnicalTaskRouterModel,
        role: str,
        model_id: str | None,
        neighbors: pd.DataFrame,
    ) -> float | None:
        """Typical role tokens for this task x the model's price; None when unpriced."""
        if not model_id:
            return 0.0
        price = self._prices.get(model_id)
        profile = self._role_token_profile(role, neighbors)
        if not price or profile is None:
            return None
        input_price = price.get("input_per_token")
        output_price = price.get("output_per_token")
        if input_price is None or output_price is None:
            return None
        cache_price = price.get("cache_read_per_token")
        if cache_price is None:
            cache_price = 0.1 * input_price
        input_tokens, cache_tokens, output_tokens = profile
        return (
            input_tokens * input_price + cache_tokens * cache_price + output_tokens * output_price
        )

    def _price_route_cost(
        self: TechnicalTaskRouterModel,
        role_choices: dict[str, RoleChoice | None],
        neighbors: pd.DataFrame,
    ) -> float | None:
        """Sum of per-role token costs; None if any role is unpriced.

        Auxiliary (non-route) spend is deliberately excluded. In the data it is
        the other arm of a challenge pair or frontier sub-agents inside a
        Claude/Codex session (e.g. $21.83 of gpt-5.5 on a gpt-5.4 route), none of
        which a token-priced cheap route would incur. Adding its median put ~$22
        on every priced route and pushed routes against the budget cap.
        """
        if not self._prices:
            return None
        total = 0.0
        for role, choice in role_choices.items():
            if choice is None:
                continue
            cost = self._price_role_cost(role, choice.model_id, neighbors)
            if cost is None:
                return None
            total += cost
        return round(total, 6)

    def _fallback_role_choice(
        self: TechnicalTaskRouterModel,
        role: str,
        features: dict[str, Any],
        allowed_models: list[str],
    ) -> RoleChoice:
        preferred_models = _parse_json_list(features.get("preferred_models"))
        preferred_allowed = [model for model in preferred_models if model in set(allowed_models)]
        fallback_model = _first_nonempty(preferred_allowed + allowed_models + preferred_models)
        if fallback_model:
            return RoleChoice(
                model_id=fallback_model,
                score=0.35,
                support=0,
                expected_success=0.35,
                estimated_cost_usd=_feature_float(features, "expected_cost_usd"),
                direct_support=0,
                borrowed_support=0,
                borrowed_from={},
            )
        return self._global_defaults[role]

    def _strategy_role_choice(
        self: TechnicalTaskRouterModel,
        strategy: StrategyCandidate,
        role: str,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> RoleChoice | None:
        model_id = getattr(strategy, f"{role}_model")
        if model_id is None:
            return None
        ranked = self._rank_role(role, neighbors, features, [model_id])
        if ranked:
            return ranked[0]
        return RoleChoice(
            model_id=model_id,
            score=strategy.confidence,
            support=strategy.support,
            expected_success=strategy.estimated_success_under_budget,
            estimated_cost_usd=strategy.estimated_cost_usd,
            direct_support=0,
            borrowed_support=0,
            borrowed_from={},
        )

    def _nearest_neighbors(
        self: TechnicalTaskRouterModel,
        features: dict[str, Any],
    ) -> pd.DataFrame:
        if self._dataset is None:
            raise RuntimeError("TechnicalTaskRouterModel.load_context() has not been called")

        dataset = self._dataset.copy()
        dataset["_similarity"] = dataset.apply(
            lambda row: _similarity(features, row.to_dict()),
            axis=1,
        )
        if getattr(self, "estimator", ESTIMATOR_LEGACY) == ESTIMATOR_CODER_GATED:
            # Ties are common, and breaking them by outcome fills the neighborhood with
            # successes. Newest first instead.
            dataset["_recency"] = self._outcomes()["weight"]
            order = dataset.sort_values(
                by=["_similarity", "_recency"], ascending=[False, False], kind="stable"
            )
            return order.head(max(1, self.k_neighbors)).drop(columns="_recency")
        neighbors = dataset.sort_values(
            by=["_similarity", "completed_successfully", "score"],
            ascending=[False, False, False],
        ).head(max(1, self.k_neighbors))
        return neighbors

    def _choose_role(
        self: TechnicalTaskRouterModel,
        role: str,
        neighbors: pd.DataFrame,
        features: dict[str, Any],
    ) -> RoleChoice:
        allowed_models = _role_allowed_models(role, features)
        preferred_models = _parse_json_list(features.get("preferred_models"))
        ranked = self._rank_role(role, neighbors, features, allowed_models)
        if not ranked:
            ranked = self._rank_role(role, self._dataset, features, allowed_models)

        if ranked:
            return _apply_preference_bonus(ranked, preferred_models)[0]

        preferred_allowed = [model for model in preferred_models if model in set(allowed_models)]
        fallback_model = _first_nonempty(preferred_allowed + allowed_models + preferred_models)
        if fallback_model:
            return RoleChoice(
                model_id=fallback_model,
                score=0.35,
                support=0,
                expected_success=0.35,
                estimated_cost_usd=_feature_float(features, "expected_cost_usd"),
                direct_support=0,
                borrowed_support=0,
                borrowed_from={},
            )

        return self._global_defaults[role]

    def _rank_role(
        self: TechnicalTaskRouterModel,
        role: str,
        rows: pd.DataFrame | None,
        features: dict[str, Any],
        allowed_models: list[str],
    ) -> list[RoleChoice]:
        if rows is None or rows.empty:
            return []

        role_column = ROLE_COLUMNS[role]
        candidates = rows.dropna(subset=[role_column]).copy()
        candidates = candidates[candidates[role_column].astype(str).str.len() > 0]
        candidates = _effective_role_evidence(candidates, role_column, allowed_models)
        if candidates.empty:
            return []

        max_cost = _feature_float(features, "max_cost_usd")
        choices: list[RoleChoice] = []
        for model_id, group in candidates.groupby("_effective_model_id"):
            weights = group["_evidence_weight"]
            success = _weighted_mean_bool(group["completed_successfully"], weights, default=0.5)
            quality = _weighted_mean_number(group["score"], weights, default=success)
            success_under_budget = _weighted_mean_bool(
                _success_under_budget_values(group), weights, default=0.5
            )
            route_success = _clamp(
                ROUTE_SUCCESS_WEIGHT * success_under_budget
                + ROUTE_QUALITY_WEIGHT
                * _weighted_mean_number(group["score"], weights, default=success_under_budget),
                0.0,
                1.0,
            )
            cost = _median_number(group["actual_cost_usd"])
            if cost is None:
                cost = _median_number(group["expected_cost_usd"])

            direct_support = int((group["_evidence_source"] == "direct").sum())
            borrowed = group[group["_evidence_source"] == "borrowed"]
            borrowed_support = int(len(borrowed))
            borrowed_from = {
                str(source): int(count)
                for source, count in borrowed["_source_model_id"]
                .value_counts()
                .sort_index()
                .items()
            }
            weighted_support = float(weights.sum())
            support = int(math.ceil(weighted_support))
            support_bonus = min(math.log1p(weighted_support) / 10.0, 0.2)
            cost_penalty = _cost_penalty(cost, max_cost)
            route_score = 0.55 * success + 0.30 * quality + support_bonus - cost_penalty
            choices.append(
                RoleChoice(
                    model_id=str(model_id),
                    score=_clamp(route_score, 0.0, 1.0),
                    support=support,
                    expected_success=_clamp((success + quality) / 2.0, 0.0, 1.0),
                    estimated_cost_usd=cost,
                    direct_support=direct_support,
                    borrowed_support=borrowed_support,
                    borrowed_from=borrowed_from,
                    route_success=round(route_success, 6),
                )
            )

        return sorted(choices, key=lambda choice: choice.score, reverse=True)


def _prepare_dataset(dataset: pd.DataFrame) -> pd.DataFrame:
    required_columns = {"task_type", "completed_successfully", "score", *ROLE_COLUMNS.values()}
    missing = sorted(required_columns - set(dataset.columns))
    if missing:
        raise ValueError(f"Router dataset is missing required columns: {missing}")
    if dataset.empty:
        raise ValueError("Router dataset must contain at least one row")

    normalized = dataset.copy()
    for column, default in FEATURE_DEFAULTS.items():
        if column not in normalized.columns:
            normalized[column] = default
        normalized[column] = normalized[column].fillna(default).astype(str)

    for column in [
        "complexity",
        "max_cost_usd",
        "expected_cost_usd",
        "actual_cost_usd",
        "actual_time_seconds",
        "score",
        "intervention_count",
    ]:
        if column in normalized.columns:
            normalized[column] = pd.to_numeric(normalized[column], errors="coerce")

    normalized["completed_successfully"] = normalized["completed_successfully"].map(_coerce_bool)
    for role_column in ROLE_COLUMNS.values():
        normalized[role_column] = normalized[role_column].fillna("").astype(str)

    return normalized


def _coerce_input_frame(model_input: Any) -> pd.DataFrame:
    if isinstance(model_input, pd.DataFrame):
        return model_input
    if isinstance(model_input, pd.Series):
        return pd.DataFrame([model_input.to_dict()])
    if isinstance(model_input, Mapping):
        return pd.DataFrame([dict(model_input)])
    if isinstance(model_input, list):
        return pd.DataFrame(model_input)
    raise ValueError(f"Unsupported model input type: {type(model_input).__name__}")


def _normalize_serving_features(row: dict[str, Any]) -> dict[str, Any]:
    return _normalize_serving_features_with_counts(row).features


def _normalize_serving_features_with_counts(
    row: dict[str, Any],
    *,
    emit_metrics: bool = True,
) -> NormalizedServingFeatures:
    tracker = _FeatureDefaultTracker(emit_metrics=emit_metrics)
    descriptor = _parse_json_object(row.get("task_descriptor"))
    context = _parse_json_object(descriptor.get("context"))
    workflow = _parse_json_object(descriptor.get("workflow"))

    task_description = str(row.get("task_description") or descriptor.get("description") or "")
    has_task_description = (
        _first_present([row.get("task_description"), descriptor.get("description")]) is not None
    )
    task_type = _feature_value_or_default(
        "task_type",
        [row.get("task_type"), descriptor.get("task_type")],
        FEATURE_DEFAULTS["task_type"],
        tracker,
    )
    language_source = _feature_value_or_default(
        "language",
        [row.get("language"), descriptor.get("language")],
        FEATURE_DEFAULTS["language"],
        tracker,
    )
    language = _normalize_language(language_source)
    if language_source != FEATURE_DEFAULTS["language"] and _language_unmapped(language_source):
        tracker.record("language", "unmapped")
    files_touched_bucket = _first_nonempty([row.get("files_touched_bucket")])
    if not files_touched_bucket:
        files_touched_bucket, reason = _files_bucket_with_reason(row.get("file_count"))
        if reason is not None:
            tracker.record("files_touched_bucket", reason)
    description_length_bucket = _first_nonempty([row.get("description_length_bucket")])
    if not description_length_bucket:
        description_length_bucket, reason = _description_bucket_with_reason(
            task_description,
            has_task_description,
        )
        if reason is not None:
            tracker.record("description_length_bucket", reason)
    requires_tests, reason = _coerce_bool_with_reason(row.get("requires_tests"))
    if reason is not None:
        tracker.record("requires_tests", reason)

    normalized = {
        "task_type": task_type,
        "language": language,
        "domain": _feature_value_or_default(
            "domain",
            [row.get("domain"), descriptor.get("domain"), context.get("domain")],
            FEATURE_DEFAULTS["domain"],
            tracker,
        ),
        "repo_size_bucket": _feature_value_or_default(
            "repo_size_bucket",
            [
                row.get("repo_size_bucket"),
                descriptor.get("repo_size_bucket"),
                context.get("repo_size_bucket"),
            ],
            FEATURE_DEFAULTS["repo_size_bucket"],
            tracker,
        ),
        "files_touched_bucket": files_touched_bucket,
        "description_length_bucket": description_length_bucket,
        "risk_level": _feature_value_or_default(
            "risk_level",
            [row.get("risk_level"), descriptor.get("risk_level"), context.get("risk_level")],
            FEATURE_DEFAULTS["risk_level"],
            tracker,
        ),
        "requires_tests": requires_tests,
        "is_migration": _serving_bool_feature(
            "is_migration",
            row,
            tracker,
            fallback=_contains_any(task_description, ["migration", "schema", "alembic"]),
        ),
        "ui_heavy": _serving_bool_feature(
            "ui_heavy",
            row,
            tracker,
            fallback=_contains_any(task_description, ["ui", "frontend", "component"]),
        ),
        "cross_service": _serving_bool_feature(
            "cross_service",
            row,
            tracker,
            fallback=_contains_any(task_description, ["service", "integration", "api"]),
        ),
        "allowed_models": row.get("allowed_models"),
        "preferred_models": row.get("preferred_models"),
        "available_planner_models": row.get("available_planner_models"),
        "available_coder_models": row.get("available_coder_models"),
        "available_reviewer_models": row.get("available_reviewer_models"),
        "planner_models": workflow.get("planner_models"),
        "coder_models": workflow.get("coder_models"),
        "reviewer_models": workflow.get("reviewer_models"),
        "workflow_stages": row.get("workflow_stages") or workflow.get("stages"),
        "routing_objective": row.get("routing_objective"),
        "max_cost_usd": row.get("max_cost_usd"),
        "expected_cost_usd": row.get("expected_cost_usd"),
    }

    complexity_value = (
        row.get("complexity")
        or row.get("estimated_complexity")
        or descriptor.get("complexity")
        or context.get("estimated_complexity")
    )
    normalized["complexity"], reason = _complexity_number_with_reason(complexity_value)
    if reason is not None:
        tracker.record("complexity", reason)
    normalized["workflow_stages"], reason = _normalize_workflow_stages_with_reason(
        normalized["workflow_stages"]
    )
    if reason is not None:
        tracker.record("workflow_stages", reason)
    normalized["routing_objective"], reason = _normalize_objective_with_reason(
        normalized["routing_objective"]
    )
    if reason is not None:
        tracker.record("routing_objective", reason)
    return NormalizedServingFeatures(features=normalized, default_counts=tracker.as_dict())


def _similarity(features: dict[str, Any], row: dict[str, Any]) -> float:
    score = 0.0
    total = 0.0

    categorical_weights = {
        "task_type": 2.0,
        "language": 1.0,
        "domain": 1.2,
        "repo_size_bucket": 0.7,
        "files_touched_bucket": 0.5,
        "description_length_bucket": 0.4,
        "risk_level": 0.8,
    }
    for key, weight in categorical_weights.items():
        total += weight
        if str(features.get(key, "")).lower() == str(row.get(key, "")).lower():
            score += weight

    for key, weight in {
        "requires_tests": 0.5,
        "is_migration": 0.5,
        "ui_heavy": 0.5,
        "cross_service": 0.4,
    }.items():
        total += weight
        if _coerce_bool(features.get(key)) == _coerce_bool(row.get(key)):
            score += weight

    total += 1.0
    feature_complexity = _feature_float(features, "complexity", default=5.0)
    row_complexity = _feature_float(row, "complexity", default=5.0)
    score += 1.0 - min(abs(feature_complexity - row_complexity) / 10.0, 1.0)

    return score / total if total else 0.0


def _role_allowed_models(role: str, features: dict[str, Any]) -> list[str]:
    for column in AVAILABLE_COLUMNS[role]:
        values = _parse_json_list(features.get(column))
        if values:
            return values
    return []


def _parse_json_list(value: Any) -> list[str]:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item]
    if isinstance(value, (tuple, set)):
        return [str(item) for item in value if item]
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return [stripped]
        return _parse_json_list(parsed)
    return [str(value)]


def _parse_json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _apply_preference_bonus(
    ranked: list[RoleChoice],
    preferred_models: list[str],
) -> list[RoleChoice]:
    if not preferred_models:
        return ranked
    preferred = set(preferred_models)
    return sorted(
        ranked,
        key=lambda choice: choice.score + (0.08 if choice.model_id in preferred else 0.0),
        reverse=True,
    )


def _normalize_workflow_stages(raw_value: Any) -> list[str]:
    values = _parse_json_list(raw_value)
    stages = [stage for stage in values if stage in set(ROLE_STAGES.values())]
    return stages or list(ROLE_STAGES.values())


def _normalize_objective(raw_value: Any) -> str:
    value = str(raw_value or "").strip()
    return value if value in STRATEGY_OBJECTIVES else "highest_reliability"


def _strategy_key(
    planner_choice: RoleChoice | None,
    coder_choice: RoleChoice | None,
    reviewer_choice: RoleChoice | None,
) -> tuple[str | None, str | None, str | None]:
    return (
        planner_choice.model_id if planner_choice else None,
        coder_choice.model_id if coder_choice else None,
        reviewer_choice.model_id if reviewer_choice else None,
    )


def _estimate_strategy(
    objective: str,
    stages: list[str],
    neighbors: pd.DataFrame,
    features: dict[str, Any],
    planner_choice: RoleChoice | None,
    coder_choice: RoleChoice | None,
    reviewer_choice: RoleChoice | None,
    *,
    price_cost: float | None = None,
    estimator: str = ESTIMATOR_LEGACY,
    gate: _CoderGate | None = None,
) -> StrategyCandidate:
    role_choices = {
        "planner": planner_choice,
        "coder": coder_choice,
        "reviewer": reviewer_choice,
    }
    matched = _matching_strategy_rows(neighbors, role_choices)
    support = int(len(matched))
    gate_model = role_choices[gate.role].model_id if gate and role_choices[gate.role] else None
    if gate is not None and gate_model is not None:
        success = gate.histories[gate_model].success
    else:
        success = _estimate_success_under_budget(matched, role_choices, estimator=estimator)
    cost = _estimate_strategy_cost(matched, role_choices, features)
    cost_basis = "observed"
    if price_cost is not None and support < PRICE_COST_MIN_EXACT_SUPPORT:
        cost = price_cost
        cost_basis = "token-price"
    duration = _estimate_strategy_duration(matched)
    confidence = _estimate_strategy_confidence(neighbors, role_choices, support)
    if gate_model is not None:
        evidence_kind = f"the {gate.role}'s full outcome history"
    elif estimator == ESTIMATOR_SHRUNK:
        evidence_kind = "exact-route evidence shrunk toward the role-level prior"
    else:
        evidence_kind = "exact-route evidence" if support else "role-level fallback evidence"
    rationale = (
        f"Estimated {objective} strategy from {evidence_kind} with "
        f"{support} exact route match(es) across {len(neighbors)} nearest "
        "Wavemill router row(s)."
    )
    if cost_basis == "token-price":
        rationale += " Cost estimated from typical role token usage x model price."
    if gate is not None and gate_model is not None:
        rationale += gate.explain(gate_model)
    exploratory = sorted(
        choice.model_id
        for choice in role_choices.values()
        if choice is not None and choice.exploratory
    )
    if exploratory:
        rationale += (
            " Exploratory: little or no observed outcome data for "
            f"{', '.join(exploratory)}; its success estimate is a prior."
        )
    return StrategyCandidate(
        objective=objective,
        planner_model=planner_choice.model_id if planner_choice else None,
        coder_model=coder_choice.model_id if coder_choice else None,
        reviewer_model=reviewer_choice.model_id if reviewer_choice else None,
        stages=stages,
        estimated_success_under_budget=success,
        estimated_cost_usd=cost,
        estimated_duration_seconds=duration,
        confidence=confidence,
        support=support,
        rationale=rationale,
        role_evidence=_strategy_role_evidence(role_choices),
        passes_coder_gate=gate.passes(gate_model) if gate and gate_model else None,
    )


def _matching_strategy_rows(
    rows: pd.DataFrame,
    role_choices: dict[str, RoleChoice | None],
) -> pd.DataFrame:
    if rows.empty:
        return rows
    mask = pd.Series(True, index=rows.index)
    for role, choice in role_choices.items():
        if choice is None:
            continue
        selected_model_id = choice.model_id
        mask &= rows[ROLE_COLUMNS[role]].map(
            lambda model_id, selected_model_id=selected_model_id: _role_row_matches_choice(
                model_id,
                selected_model_id,
            )
        )
    return rows[mask]


def _strategy_role_evidence(
    role_choices: dict[str, RoleChoice | None],
) -> dict[str, dict[str, Any]]:
    evidence: dict[str, dict[str, Any]] = {}
    for role, choice in role_choices.items():
        if choice is None:
            continue
        evidence[role] = {
            "model_id": choice.model_id,
            "support": choice.support,
            "direct_support": choice.direct_support,
            "borrowed_support": choice.borrowed_support,
            "borrowed_from": choice.borrowed_from or {},
            "exploratory": choice.exploratory,
        }
    return evidence


def _role_row_matches_choice(value: Any, selected_model_id: str) -> bool:
    source_model_id = str(value or "")
    if source_model_id == selected_model_id:
        return True
    return selected_model_id in _successor_candidates(source_model_id)


def _success_under_budget_values(rows: pd.DataFrame) -> pd.Series:
    """Per-row success under budget; an unknown budget outcome is not a miss."""
    success_values = rows["completed_successfully"].map(_coerce_bool)
    if "under_budget" in rows.columns:
        # Unknown budget outcome (cost not trustworthy) must not count as a miss.
        budget_values = rows["under_budget"].map(
            lambda value: True if _is_absent_value(value) else _coerce_bool(value)
        )
        success_values = success_values & budget_values
    return success_values


def _exact_route_success(rows: pd.DataFrame) -> float:
    success_values = _success_under_budget_values(rows)
    success = float(success_values.mean()) if len(success_values) else 0.5
    quality = _mean_number(rows["score"], default=success)
    return _clamp(ROUTE_SUCCESS_WEIGHT * success + ROUTE_QUALITY_WEIGHT * quality, 0.0, 1.0)


def _estimate_success_under_budget(
    rows: pd.DataFrame,
    role_choices: dict[str, RoleChoice | None],
    *,
    estimator: str = ESTIMATOR_LEGACY,
) -> float:
    choices = [choice for choice in role_choices.values() if choice is not None]
    if estimator == ESTIMATOR_SHRUNK:
        return _shrunk_route_success(rows, choices)

    if not rows.empty:
        return round(_exact_route_success(rows), 6)
    if not choices:
        return 0.35
    success = sum(choice.expected_success for choice in choices) / len(choices)
    return round(_clamp(success, 0.0, 1.0), 6)


def _shrunk_route_success(rows: pd.DataFrame, choices: list[RoleChoice]) -> float:
    """One estimator for every route (HOK-3400).

    The role-level prior is the mean of the roles' success on the exact-route
    definition. Exact-route evidence moves the estimate away from the prior in
    proportion to its support: (n * exact + k * prior) / (n + k). With no exact
    match the estimate is the prior, on the same scale as a matched route.
    """
    if choices:
        prior = sum(
            choice.route_success if choice.route_success is not None else choice.expected_success
            for choice in choices
        ) / len(choices)
    else:
        prior = 0.35
    n = float(len(rows))
    if n == 0:
        return round(_clamp(prior, 0.0, 1.0), 6)
    exact = _exact_route_success(rows)
    k = ROUTE_PRIOR_STRENGTH
    return round(_clamp((n * exact + k * prior) / (n + k), 0.0, 1.0), 6)


def _estimate_strategy_cost(
    rows: pd.DataFrame,
    role_choices: dict[str, RoleChoice | None],
    features: dict[str, Any],
) -> float:
    if not rows.empty:
        cost = _median_number(rows["actual_cost_usd"])
        if cost is None:
            cost = _median_number(rows["expected_cost_usd"])
        if cost is not None:
            return round(max(0.0, float(cost)), 6)

    costs = [
        choice.estimated_cost_usd
        for choice in role_choices.values()
        if choice is not None and choice.estimated_cost_usd is not None
    ]
    cost = sum(costs) / len(costs) if costs else _feature_float(features, "expected_cost_usd")
    return round(max(0.0, float(cost or 0.0)), 6)


def _estimate_strategy_duration(rows: pd.DataFrame) -> float | None:
    if rows.empty or "actual_time_seconds" not in rows.columns:
        return None
    positives = _positive_duration_values(rows["actual_time_seconds"])
    if not positives:
        return None
    median = _median_number(positives)
    return round(median, 6) if median is not None else None


def _estimate_strategy_confidence(
    neighbors: pd.DataFrame,
    role_choices: dict[str, RoleChoice | None],
    support: int,
) -> float:
    active_choices = [choice for choice in role_choices.values() if choice is not None]
    if not active_choices:
        return 0.35
    support_ratio = min(support / max(len(neighbors), 1), 1.0)
    role_support = sum(choice.support for choice in active_choices)
    role_support_ratio = min(role_support / max(len(neighbors) * len(active_choices), 1), 1.0)
    mean_score = sum(choice.score for choice in active_choices) / len(active_choices)
    confidence = 0.20 + 0.35 * support_ratio + 0.25 * role_support_ratio + 0.20 * mean_score
    return round(_clamp(confidence, 0.0, 0.99), 6)


def _strategy_sort_key(
    candidate: StrategyCandidate,
    objective: str,
) -> tuple[float | bool | str, ...]:
    duration = candidate.estimated_duration_seconds
    duration_sort = duration if duration is not None else float("inf")
    route_tie_breaker = _strategy_tie_breaker(candidate)
    if objective == "lowest_cost" and candidate.passes_coder_gate is not None:
        # When no coder passes, cost stops being the primary key: best success first.
        passes = candidate.passes_coder_gate
        return (
            not passes,
            0.0 if passes else -candidate.estimated_success_under_budget,
            candidate.estimated_cost_usd,
            -candidate.estimated_success_under_budget,
            -candidate.confidence,
            *route_tie_breaker,
        )
    if objective == "lowest_cost":
        return (
            candidate.estimated_success_under_budget < LOWEST_COST_SUCCESS_FLOOR,
            candidate.estimated_cost_usd,
            -candidate.estimated_success_under_budget,
            -candidate.confidence,
            *route_tie_breaker,
        )
    if objective == "fastest_completion":
        return (
            duration is None,
            duration_sort,
            candidate.estimated_cost_usd,
            -candidate.estimated_success_under_budget,
            -candidate.confidence,
            *route_tie_breaker,
        )
    return (
        -candidate.estimated_success_under_budget,
        -candidate.confidence,
        candidate.estimated_cost_usd,
        *route_tie_breaker,
    )


def _strategy_tie_breaker(strategy: StrategyCandidate) -> tuple[str, str, str, str]:
    """Return a comparable canonical route identity for deterministic ties."""
    return (
        strategy.planner_model or "",
        strategy.coder_model or "",
        strategy.reviewer_model or "",
        ",".join(strategy.stages),
    )


def _strategy_diagnostics(
    candidates: list[StrategyCandidate],
    feasible_candidates: list[StrategyCandidate],
    strategies: dict[str, list[StrategyCandidate]],
    *,
    max_cost: float | None,
    budget_exceeded: bool = False,
) -> dict[str, Any]:
    """Summarize route spread and flag objective winners that share a route."""
    costs = [candidate.estimated_cost_usd for candidate in candidates]
    successes = [candidate.estimated_success_under_budget for candidate in candidates]
    candidate_spread = {
        "min_cost": round(min(costs), 6),
        "max_cost": round(max(costs), 6),
        "min_success": round(min(successes), 6),
        "max_success": round(max(successes), 6),
    }

    objectives_by_route: dict[
        tuple[str | None, str | None, str | None, tuple[str, ...]], list[str]
    ] = {}
    for objective in STRATEGY_OBJECTIVES:
        ranked = strategies.get(objective) or []
        if ranked:
            objectives_by_route.setdefault(_public_strategy_key(ranked[0]), []).append(objective)

    collapsed_groups = [
        objectives for objectives in objectives_by_route.values() if len(objectives) > 1
    ]
    degenerate_objectives = max(collapsed_groups, key=len, default=[])
    warnings = (
        ["objective_routes_collapsed"]
        if len(degenerate_objectives) == len(STRATEGY_OBJECTIVES)
        else []
    )
    if budget_exceeded:
        warnings.append("max_cost_exceeded")
    return {
        "warnings": warnings,
        "degenerate_objectives": degenerate_objectives,
        "candidate_spread": candidate_spread,
        "candidate_count": len(candidates),
        "feasible_candidate_count": 0 if budget_exceeded else len(feasible_candidates),
        "max_cost_usd": max_cost,
        "budget_exceeded": budget_exceeded,
        "min_route_cost_usd": candidate_spread["min_cost"],
    }


def _recommended_strategy(
    strategies: dict[str, list[StrategyCandidate]],
    objective: str,
) -> StrategyCandidate:
    selected = strategies.get(objective) or strategies["highest_reliability"]
    if selected:
        return selected[0]
    raise ValueError("No feasible routing strategies could be generated")


def _strategy_alternatives(
    strategies: dict[str, list[StrategyCandidate]],
    recommended: StrategyCandidate,
) -> list[StrategyCandidate]:
    alternatives: list[StrategyCandidate] = []
    seen = {_public_strategy_key(recommended)}
    for objective in STRATEGY_OBJECTIVES:
        for candidate in strategies[objective][:3]:
            key = _public_strategy_key(candidate)
            if key in seen:
                continue
            alternatives.append(candidate)
            seen.add(key)
            break
    return alternatives[:3]


def _public_strategy_key(
    strategy: StrategyCandidate,
) -> tuple[str | None, str | None, str | None, tuple[str, ...]]:
    return (
        strategy.planner_model,
        strategy.coder_model,
        strategy.reviewer_model,
        tuple(strategy.stages),
    )


def _nearest_neighbors_summary(neighbors: pd.DataFrame) -> dict[str, Any]:
    success_rate = _mean_bool(neighbors["completed_successfully"], default=0.0)
    if "under_budget" in neighbors.columns:
        known_budget = [v for v in neighbors["under_budget"] if not _is_absent_value(v)]
        if known_budget:
            budget_rate = _mean_bool(known_budget, default=0.0)
            success_rate = (success_rate + budget_rate) / 2.0
    mean_cost = _mean_number(neighbors["actual_cost_usd"], default=0.0)
    if "actual_time_seconds" in neighbors.columns:
        duration_positives = _positive_duration_values(neighbors["actual_time_seconds"])
        mean_duration = (
            sum(duration_positives) / len(duration_positives) if duration_positives else None
        )
    else:
        mean_duration = None
    return {
        "count": int(len(neighbors)),
        "success_under_budget_rate": round(_clamp(success_rate, 0.0, 1.0), 6),
        "mean_cost_usd": round(max(0.0, mean_cost), 6),
        "mean_duration_seconds": round(mean_duration, 6) if mean_duration is not None else None,
    }


def _neighbor_provenance(neighbors: pd.DataFrame) -> list[dict[str, Any]]:
    """Return deterministic per-neighbor attribution metadata."""
    provenance: list[dict[str, Any]] = []
    for training_row_index, neighbor in neighbors.iterrows():
        similarity = float(neighbor.get("_similarity", 0.0) or 0.0)
        provenance.append(
            {
                "training_row_index": int(training_row_index),
                "distance": float(1.0 - similarity),
                "weight": similarity,
            }
        )
    provenance.sort(key=lambda item: (item["distance"], item["training_row_index"]))
    return provenance


def _estimate_route_cost(
    neighbors: pd.DataFrame,
    role_choices: dict[str, RoleChoice],
    features: dict[str, Any],
) -> float:
    selected = {choice.model_id for choice in role_choices.values()}
    matched = neighbors[neighbors[list(ROLE_COLUMNS.values())].isin(selected).any(axis=1)]
    cost = _median_number(matched["actual_cost_usd"]) if not matched.empty else None
    if cost is None:
        costs = [
            choice.estimated_cost_usd
            for choice in role_choices.values()
            if choice.estimated_cost_usd is not None
        ]
        cost = sum(costs) / len(costs) if costs else _feature_float(features, "expected_cost_usd")
    if cost is None:
        cost = 0.0
    return round(max(0.0, float(cost)), 6)


def _estimate_confidence(
    neighbors: pd.DataFrame,
    role_choices: dict[str, RoleChoice],
) -> float:
    if neighbors.empty:
        return 0.35
    support = sum(choice.support for choice in role_choices.values())
    support_ratio = min(support / max(len(neighbors) * len(role_choices), 1), 1.0)
    mean_score = sum(choice.score for choice in role_choices.values()) / len(role_choices)
    return round(_clamp(0.25 + 0.45 * support_ratio + 0.30 * mean_score, 0.0, 0.99), 6)


def _cost_penalty(cost: float | None, max_cost: float | None) -> float:
    if cost is None:
        return 0.0
    if max_cost is not None and max_cost > 0 and cost > max_cost:
        return min((cost - max_cost) / max(max_cost, 1.0), 0.35)
    return min(cost / 100.0, 0.1)


def _positive_duration_values(values: Iterable[Any]) -> list[float]:
    """Return finite numeric values that are strictly positive from a duration iterable."""
    return [float(v) for v in values if _is_finite_number(v) and float(v) > 0.0]


def _effective_role_evidence(
    rows: pd.DataFrame,
    role_column: str,
    allowed_models: list[str],
) -> pd.DataFrame:
    """Expand retired role labels into weighted evidence for allowed successors."""
    if rows.empty:
        return _empty_effective_evidence(rows)

    allowed = set(allowed_models)
    if not allowed:
        direct = rows.copy()
        direct["_effective_model_id"] = direct[role_column].astype(str)
        direct["_source_model_id"] = direct[role_column].astype(str)
        direct["_evidence_source"] = "direct"
        direct["_evidence_weight"] = 1.0
        return direct

    frames: list[pd.DataFrame] = []
    direct_mask = rows[role_column].isin(allowed)
    if direct_mask.any():
        direct = rows[direct_mask].copy()
        direct["_effective_model_id"] = direct[role_column].astype(str)
        direct["_source_model_id"] = direct[role_column].astype(str)
        direct["_evidence_source"] = "direct"
        direct["_evidence_weight"] = 1.0
        frames.append(direct)

    for source_model_id, group in rows[~direct_mask].groupby(role_column):
        successors = [
            successor
            for successor in _successor_candidates(str(source_model_id))
            if successor in allowed
        ]
        for successor in successors:
            borrowed = group.copy()
            borrowed["_effective_model_id"] = successor
            borrowed["_source_model_id"] = str(source_model_id)
            borrowed["_evidence_source"] = "borrowed"
            borrowed["_evidence_weight"] = BORROWED_EVIDENCE_WEIGHT
            frames.append(borrowed)

    if not frames:
        return _empty_effective_evidence(rows)
    return pd.concat(frames, ignore_index=True)


def _empty_effective_evidence(rows: pd.DataFrame) -> pd.DataFrame:
    empty = rows.iloc[0:0].copy()
    empty["_effective_model_id"] = pd.Series(dtype="object")
    empty["_source_model_id"] = pd.Series(dtype="object")
    empty["_evidence_source"] = pd.Series(dtype="object")
    empty["_evidence_weight"] = pd.Series(dtype="float64")
    return empty


def _successor_candidates(model_id: str) -> tuple[str, ...]:
    return MODEL_SUCCESSOR_MAP.get(str(model_id or ""), ())


def _mean_bool(values: Iterable[Any], *, default: float) -> float:
    coerced = [_coerce_bool(value) for value in values]
    return sum(coerced) / len(coerced) if coerced else default


def _mean_number(values: Iterable[Any], *, default: float) -> float:
    numbers = [float(value) for value in values if _is_finite_number(value)]
    return sum(numbers) / len(numbers) if numbers else default


def _weighted_mean_bool(
    values: Iterable[Any],
    weights: Iterable[Any],
    *,
    default: float,
) -> float:
    weighted_values = [
        (1.0 if _coerce_bool(value) else 0.0, float(weight))
        for value, weight in zip(values, weights)
        if _is_finite_number(weight) and float(weight) > 0
    ]
    total_weight = sum(weight for _, weight in weighted_values)
    if total_weight <= 0:
        return default
    return sum(value * weight for value, weight in weighted_values) / total_weight


def _weighted_mean_number(
    values: Iterable[Any],
    weights: Iterable[Any],
    *,
    default: float,
) -> float:
    weighted_values = [
        (float(value), float(weight))
        for value, weight in zip(values, weights)
        if _is_finite_number(value) and _is_finite_number(weight) and float(weight) > 0
    ]
    total_weight = sum(weight for _, weight in weighted_values)
    if total_weight <= 0:
        return default
    return sum(value * weight for value, weight in weighted_values) / total_weight


def _median_number(values: Iterable[Any]) -> float | None:
    numbers = sorted(float(value) for value in values if _is_finite_number(value))
    if not numbers:
        return None
    midpoint = len(numbers) // 2
    if len(numbers) % 2:
        return numbers[midpoint]
    return (numbers[midpoint - 1] + numbers[midpoint]) / 2.0


def _feature_float(
    values: Mapping[str, Any],
    key: str,
    default: float | None = None,
) -> float | None:
    value = values.get(key)
    if _is_finite_number(value):
        return float(value)
    return default


def _is_finite_number(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number)


def _coerce_bool(value: Any) -> bool:
    coerced, _ = _coerce_bool_with_reason(value)
    return coerced


def _coerce_bool_with_reason(value: Any) -> tuple[bool, str | None]:
    if _is_absent_value(value):
        return False, "absent"
    if isinstance(value, bool):
        return value, None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "y"}:
            return True, None
        if text in {"0", "false", "no", "n"}:
            return False, None
        return False, "unrecognized"
    if _is_finite_number(value):
        return bool(float(value)), None
    return False, "unrecognized"


def _complexity_number(value: Any) -> float:
    number, _ = _complexity_number_with_reason(value)
    return number


def _complexity_number_with_reason(value: Any) -> tuple[float, str | None]:
    if _is_finite_number(value):
        return float(value), None
    if _is_absent_value(value):
        return 5.0, "absent"
    text = str(value or "").strip().lower()
    words = {
        "low": 3.0,
        "small": 3.0,
        "medium": 5.0,
        "moderate": 5.0,
        "high": 8.0,
        "large": 8.0,
        "very_high": 10.0,
        # Reasoning-depth spellings emitted by the Hokusai SDK's
        # deriveTaskDescriptor before it was corrected to send a numeric score.
        # Without these, every such row fell through to the 5.0 default and the
        # complexity feature was a constant. Kept so already-ingested rows and
        # any harness still on an older SDK carry their real signal.
        "shallow": 3.0,
        "standard": 5.0,
        "deep": 8.0,
    }
    if text in words:
        return words[text], None
    return 5.0, "unrecognized_word"


def _files_bucket(value: Any) -> str:
    bucket, _ = _files_bucket_with_reason(value)
    return bucket


def _files_bucket_with_reason(value: Any) -> tuple[str, str | None]:
    if _is_absent_value(value):
        return FEATURE_DEFAULTS["files_touched_bucket"], "absent"
    if not _is_finite_number(value):
        return FEATURE_DEFAULTS["files_touched_bucket"], "unrecognized"
    count = int(float(value))
    if count <= 1:
        return "1", None
    if count <= 5:
        return "2_5", None
    if count <= 15:
        return "6_15", None
    return "16_plus", None


def _description_bucket(description: str) -> str:
    bucket, _ = _description_bucket_with_reason(description, True)
    return bucket


def _description_bucket_with_reason(
    description: str,
    has_description: bool,
) -> tuple[str, str | None]:
    words = len(description.split())
    reason = None if has_description else "absent"
    if words < 25:
        return "short", reason
    if words < 120:
        return "medium", reason
    return "long", reason


def _normalize_language(value: Any) -> str:
    language = str(value or "").lower()
    if language in {"typescript", "javascript", "python"}:
        return {"typescript": "ts", "javascript": "js", "python": "py"}[language]
    return language or "unknown"


def _language_unmapped(value: Any) -> bool:
    language = str(value or "").strip().lower()
    return bool(language) and language not in {
        "typescript",
        "javascript",
        "python",
        "ts",
        "js",
        "py",
        "unknown",
    }


def _serving_bool_feature(
    feature: str,
    row: dict[str, Any],
    tracker: _FeatureDefaultTracker,
    *,
    fallback: bool,
) -> bool:
    if feature not in row:
        return fallback
    value, reason = _coerce_bool_with_reason(row[feature])
    if reason is not None:
        tracker.record(feature, reason)
    return value


def _feature_value_or_default(
    feature: str,
    values: Iterable[Any],
    default: str,
    tracker: _FeatureDefaultTracker,
) -> str:
    value = _first_present(values)
    if value is None:
        tracker.record(feature, "absent")
        return default
    return str(value).strip()


def _first_present(values: Iterable[Any]) -> Any | None:
    for value in values:
        if _is_absent_value(value):
            continue
        return value
    return None


def _is_absent_value(value: Any) -> bool:
    if value is None:
        return True
    return isinstance(value, str) and not value.strip()


def _normalize_workflow_stages_with_reason(raw_value: Any) -> tuple[list[str], str | None]:
    values = _parse_json_list(raw_value)
    stages = [stage for stage in values if stage in set(ROLE_STAGES.values())]
    if stages:
        return stages, None
    if _is_absent_value(raw_value):
        return list(ROLE_STAGES.values()), "absent"
    return list(ROLE_STAGES.values()), "unrecognized"


def _normalize_objective_with_reason(raw_value: Any) -> tuple[str, str | None]:
    value = str(raw_value or "").strip()
    if value in STRATEGY_OBJECTIVES:
        return value, None
    if _is_absent_value(raw_value):
        return "highest_reliability", "absent"
    return "highest_reliability", "unrecognized"


def _record_feature_default_metric(feature: str, reason: str) -> None:
    try:
        from src.utils.prometheus_metrics import record_feature_default_applied
    except ImportError:
        return

    record_feature_default_applied(feature, reason)


def _contains_any(value: str, needles: Iterable[str]) -> bool:
    lower = value.lower()
    return any(needle in lower for needle in needles)


def _first_nonempty(values: Iterable[Any]) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _unique_ordered(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            result.append(value)
            seen.add(value)
    return result


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _load_prices(path: str) -> dict[str, dict[str, float | None]]:
    """Load the router price table artifact (HOK-3401)."""
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    prices = payload.get("prices", payload)
    if not isinstance(prices, dict):
        raise ValueError("Router price artifact must map model ids to prices")
    return {
        str(model_id): {
            key: (float(value) if isinstance(value, (int, float)) else None)
            for key, value in price.items()
            if key.endswith("_per_token")
        }
        for model_id, price in prices.items()
        if isinstance(price, dict)
    }


def _token_profile(rows: pd.DataFrame | None, role: str) -> tuple[float, float, float] | None:
    """Median (input, cache, output) tokens for *role* across *rows*; None if too few rows."""
    columns = [f"{role}_{suffix}" for suffix in ROLE_TOKEN_COLUMNS]
    if rows is None or rows.empty or not set(columns) <= set(rows.columns):
        return None
    values = rows[columns].apply(pd.to_numeric, errors="coerce").dropna()
    if len(values) < MIN_TOKEN_PROFILE_ROWS:
        return None
    medians = values.median()
    return (float(medians[columns[0]]), float(medians[columns[1]]), float(medians[columns[2]]))
