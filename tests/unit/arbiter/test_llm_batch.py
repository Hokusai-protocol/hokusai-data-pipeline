# ruff: noqa: F811, ANN101 - the corpus fixture is imported, then named as an argument
"""HOK-3028: arm 3's request through the Message Batches API."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from src.arbiter import llm_arm as la
from src.arbiter import llm_batch as lb
from src.arbiter import rework_risk_v2_arm as v2
from tests.unit.arbiter.test_jev_arm import corpus  # noqa: F401 - a fixture
from tests.unit.arbiter.test_llm_arm import _row, raw_answers


class FakeBatches:
    """Answers a batch on the second poll and records what was submitted."""

    def __init__(self, result_type: str = "succeeded") -> None:
        self.created: list[list[dict[str, Any]]] = []
        self.polls = 0
        self.result_type = result_type

    def create(self, requests: list[dict[str, Any]]) -> Any:
        self.created.append(requests)
        return SimpleNamespace(id=f"batch_{len(self.created)}")

    def retrieve(self, batch_id: str) -> Any:
        self.polls += 1
        return SimpleNamespace(processing_status="ended" if self.polls % 2 == 0 else "in_progress")

    def results(self, batch_id: str) -> list[Any]:
        message = SimpleNamespace(
            model=la.MODEL,
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=1000, output_tokens=500),
            content=[SimpleNamespace(type="text", text=json.dumps(raw_answers(True)))],
        )
        requests = self.created[int(batch_id.split("_")[1]) - 1]
        return [
            SimpleNamespace(
                custom_id=r["custom_id"],
                result=SimpleNamespace(type=self.result_type, message=message),
            )
            for r in requests
        ]


class FakeLlm:
    """Stands in for ``LlmClient``: the same private parts, a fake transport."""

    batches = FakeBatches()

    def __init__(self) -> None:
        self._system = [{"type": "text", "text": la.system_prompt()}]
        self._format = {"format": {"type": "json_schema", "schema": la.output_schema()}}
        self._client = SimpleNamespace(messages=SimpleNamespace(batches=FakeLlm.batches))


@pytest.fixture
def batches() -> FakeBatches:
    FakeLlm.batches = FakeBatches()
    return FakeLlm.batches


def test_a_batch_sends_arm_3s_request_and_caches_answers_at_half_price(corpus, tmp_path, batches):
    rows = pd.DataFrame([_row(corpus)])
    cache = tmp_path / "c.jsonl"
    kwargs = {"corpus_root": corpus["corpus_root"], "cache": cache, "client_factory": FakeLlm}
    stats = lb.run(rows, max_usd=1.0, poll_seconds=0, **kwargs)
    assert stats["scored"] == 1 and stats["stopped"] is None and stats["failed"] == 0
    (request,) = batches.created[0]
    params = request["params"]
    assert params["model"] == la.MODEL and params["max_tokens"] == la.MAX_TOKENS
    assert params["output_config"]["effort"] == la.EFFORT
    assert params["output_config"]["format"]["schema"] == la.output_schema()
    assert set(json.loads(params["messages"][0]["content"])) == {"change"}

    (record,) = (json.loads(line) for line in cache.read_text().splitlines())
    assert la.is_current(record) and record["answers"] == raw_answers(True)
    # The record holds the state's size and hash, never its text.
    assert record["price_factor"] == 0.5 and "change" not in record
    assert set(record["state"]) >= {"state_sha256", "diff_truncated"}
    full = la.cost_usd({"input_tokens": 1000, "output_tokens": 500})
    assert stats["usd"] == pytest.approx(full / 2) == pytest.approx(v2.spent_usd(cache))
    assert la.load_scores(cache)["probability"].tolist() == [0.05]

    # A second run asks nothing, and no batch is left pending.
    again = lb.run(rows, max_usd=1.0, poll_seconds=0, **kwargs)
    assert again["to_score"] == 0 and len(batches.created) == 1
    assert lb._read_pending(cache) == []


def test_a_batch_left_waiting_is_collected_by_the_next_run_and_not_paid_twice(
    corpus, tmp_path, batches
):
    rows = pd.DataFrame([_row(corpus)])
    cache = tmp_path / "c.jsonl"
    kwargs = {"corpus_root": corpus["corpus_root"], "cache": cache, "client_factory": FakeLlm}

    def crash(seconds: float) -> None:
        raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lb.time, "sleep", crash)
        with pytest.raises(KeyboardInterrupt):
            lb.run(rows, max_usd=1.0, **kwargs)
    assert len(lb._read_pending(cache)) == 1 and not cache.read_text()
    stats = lb.run(rows, max_usd=1.0, poll_seconds=0, **kwargs)
    assert stats["scored"] == 1 and stats["to_score"] == 0 and len(batches.created) == 1


def test_rows_over_the_cap_are_not_submitted_and_failed_rows_are_asked_again(
    corpus, tmp_path, batches, monkeypatch
):
    # The reader polls at the real interval; don't wait on the fake batch.
    monkeypatch.setattr(lb.time, "sleep", lambda seconds: None)
    rows = pd.DataFrame([_row(corpus)])
    cache = tmp_path / "c.jsonl"
    kwargs = {"corpus_root": corpus["corpus_root"], "cache": cache, "client_factory": FakeLlm}
    stats = lb.run(rows, max_usd=lb.RESERVED_USD_PER_ROW / 2, poll_seconds=0, **kwargs)
    assert "cap" in stats["stopped"] and batches.created == []

    batches.result_type = "errored"
    stats = lb.run(rows, max_usd=1.0, poll_seconds=0, **kwargs)
    assert stats["failed"] == 1 and stats["scored"] == 0
    reader = v2.Reader(cache=cache, max_usd=1.0, batch=True, client_factory=FakeLlm)
    with pytest.raises(RuntimeError, match="stopped early"):
        reader.read(rows, corpus["corpus_root"])
    batches.result_type = "succeeded"
    assert reader.read(rows, corpus["corpus_root"])[1].tolist() == [True]
