"""Cheaper readers ask arm 3's question unchanged and never pass the spend cap (HOK-3028)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.arbiter import cheaper_readers as cr
from src.arbiter import gate_arms
from src.arbiter import jev_questions as jq
from src.arbiter import llm_arm as la

STATE = {"change": {"title": "t", "description": "d", "files": [], "diff": ""}}


def _answer() -> dict:
    raw: dict = {}
    for name, question in jq.QUESTIONS.items():
        if question["type"] == "choice":
            raw[name] = next(iter(question["criteria"]))
        elif question["type"] == "score":
            raw[name] = 0
        else:
            raw[name] = 10
    raw[la.RISK_FIELD] = 3.5
    return raw


def test_requests_carry_arm_3s_instructions_schema_and_state() -> None:
    params = cr.anthropic_params(cr.HAIKU, STATE)
    assert params["model"] == "claude-haiku-5-5"
    assert params["system"][0]["text"] == la.system_prompt()
    assert params["output_config"] == {
        "effort": la.EFFORT,
        "format": {"type": "json_schema", "schema": la.output_schema()},
    }
    assert params["max_tokens"] == la.MAX_TOKENS
    assert json.loads(params["messages"][0]["content"]) == STATE

    body = cr.openrouter_body(cr.KIMI, STATE)
    assert body["messages"][0] == {"role": "system", "content": la.system_prompt()}
    assert json.loads(body["messages"][1]["content"]) == STATE
    assert body["response_format"]["json_schema"]["schema"] == la.output_schema()
    assert body["max_tokens"] == la.MAX_TOKENS
    # One US endpoint, no fallback to another provider.
    assert body["provider"] == {
        "only": ["wafer/us"],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
    glm = cr.openrouter_body(cr.GLM, STATE)
    assert glm == {**body, "model": "z-ai/glm-5.3-flash-20260826"}


def test_deepseek_pins_particle_without_changing_the_arm_request() -> None:
    body = cr.openrouter_body(cr.DEEPSEEK, STATE)
    assert body == {
        **cr.openrouter_body(cr.GLM, STATE),
        "model": "deepseek/deepseek-v4.1-flash-1017",
        "reasoning": {"effort": "high"},
        "provider": {
            "only": ["particle-ai/us"],
            "allow_fallbacks": False,
            "require_parameters": True,
            "zdr": True,
            "data_collection": "deny",
        },
    }


def test_deepseek_on_sail_changes_only_the_endpoint_and_has_its_own_cache(tmp_path: Path) -> None:
    particle = cr.openrouter_body(cr.DEEPSEEK, STATE)
    sail = cr.openrouter_body(cr.DEEPSEEK_SAIL, STATE)
    assert sail["provider"].pop("only") == ["sail-research/fp4/us"]
    assert particle["provider"].pop("only") == ["particle-ai/us"]
    assert sail == particle
    assert sail["provider"]["zdr"] is True
    assert cr.cache_path(cr.DEEPSEEK_SAIL, tmp_path) != cr.cache_path(cr.DEEPSEEK, tmp_path)


def test_deepseek_retry_and_billing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    client = cr.OpenRouterClient(cr.DEEPSEEK)
    sleep = Mock()
    monkeypatch.setattr(cr.time, "sleep", sleep)
    throttled = Mock(status_code=429)
    completed = Mock(status_code=200)
    completed.json.return_value = {
        "provider": "Particle AI",
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(_answer())}}],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 500},
            "completion_tokens_details": {"reasoning_tokens": 75},
            "cost": 0.000163,
        },
    }
    post = Mock(side_effect=[throttled, completed])
    monkeypatch.setattr(client._http, "post", post)

    result = client.ask(STATE)
    assert post.call_count == 2
    assert post.call_args.kwargs["json"] == cr.openrouter_body(cr.DEEPSEEK, STATE)
    sleep.assert_called_once()
    assert result["served_by"] == "Particle AI"
    assert result["usd"] == 0.000163
    assert result["usage"]["reasoning_tokens"] == 75
    assert cr.settle_answer({}, result["stop_reason"], result["text"]) == {"answers": _answer()}


def test_deepseek_cap_counts_previous_runs_and_reservations(tmp_path: Path) -> None:
    for reader, usd in ((cr.HAIKU, 6.0), (cr.DEEPSEEK, 19.0)):
        cache = cr.cache_path(reader, tmp_path)
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"usd": usd}) + "\n")
    budget = cr.Budget.from_caches(1000.0, tmp_path, reader=cr.DEEPSEEK)
    assert budget.room == 1.0
    assert budget.reserve(0.5)
    assert not budget.reserve(0.75)
    budget.settle(0.5, 0.25)
    assert budget.reserve(0.75)
    assert not budget.reserve(0.01)


def test_answers_are_settled_by_arm_3s_rule() -> None:
    good = cr.settle_answer({}, "end_turn", json.dumps(_answer()))
    assert good["answers"][la.RISK_FIELD] == 3.5
    assert cr.settle_answer({}, "end_turn", "```json\n{}\n```")["error"] == "invalid_answer"
    assert cr.settle_answer({}, "end_turn", "{}")["error"] == "invalid_answer"
    assert cr.settle_answer({}, "refusal", None)["error"] == "stop_refusal"
    assert cr.settle_answer({}, "length", "{")["error"] == "stop_length"


def test_cost_is_what_was_billed() -> None:
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    assert cr.HAIKU.list_usd(usage) == 0.60
    assert cr.cost_usd(cr.HAIKU, {"usage": usage, "price_factor": 0.5}) == 0.30
    assert cr.cost_usd(cr.KIMI, {"usage": usage, "usd": 1.25}) == 1.25


def test_budget_counts_every_readers_cache_and_refuses_past_the_cap(tmp_path: Path) -> None:
    for reader, usd in ((cr.HAIKU, 30.0), (cr.KIMI, 60.0)):
        cache = cr.cache_path(reader, tmp_path)
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"usd": usd, "error": "invalid_answer"}) + "\n")
    budget = cr.Budget.from_caches(1000.0, tmp_path)
    assert budget.cap == cr.HARD_CAP_USD == 100.0  # a caller cannot raise the cap
    assert budget.spent == 90.0
    assert budget.reserve(9.0)
    assert not budget.reserve(2.0)
    budget.settle(9.0, 1.0)
    assert budget.spent == 91.0
    assert budget.reserve(9.0)
    assert not budget.reserve(0.01)


def test_cheaper_readers_are_not_gate_arms() -> None:
    registered = json.dumps(sorted(gate_arms.ARM_FACTORIES))
    assert "cheaper" not in registered
    assert "haiku" not in registered
    assert "kimi" not in registered
    assert "glm" not in registered
    assert "deepseek" not in registered
