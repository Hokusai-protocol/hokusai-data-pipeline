"""The held-out Jev comparison (HOK-3473): the cap, the version check and the frozen scores."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd
import pytest

from scripts.arbiter import jev_held_out as jh
from src.arbiter import jev_arm
from src.arbiter import jev_questions as jq
from src.arbiter import jev_state as js


def _answers() -> dict:
    out = {}
    for name, q in jq.QUESTIONS.items():
        if q["type"] == "noul":
            out[name] = {"type": "noul", "noul": 0.3}
        else:
            n = len(q["criteria"])
            keys = list(q["criteria"]) if q["type"] == "choice" else [str(i) for i in range(n)]
            out[name] = {"type": q["type"], "probabilities": dict.fromkeys(keys, 1 / n)}
            if q["type"] == "score":
                out[name]["score"] = (n - 1) / 2
    return out


def _rows(n: int) -> pd.DataFrame:
    facts = dict.fromkeys(jq.CODE_TERMS, 10.0)
    return pd.DataFrame([{"repo": "o/r", "pr_number": i, **facts} for i in range(n)])


class _Client:
    tokens = 60_000
    answered_by: str | None = None
    calls = 0

    def ask(self, *, model: str, state: object, questions: object) -> dict:  # noqa: ANN101
        type(self).calls += 1
        return {
            "model": self.answered_by or model,
            "usage": {"input_tokens": self.tokens},
            "answers": _answers(),
        }


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> type[_Client]:
    """Replace the network, the rows and the state builder."""

    class Client(_Client):
        pass

    monkeypatch.setattr(jh, "JevClient", Client)
    monkeypatch.setattr(jh, "held_out", lambda: _rows(5000))
    monkeypatch.setattr(
        jh,
        "work",
        lambda rows, corpus: [
            ({**r, "merge_sha": "m", "as_of": pd.Timestamp("2026-01-01")}, "b")
            for r in rows[["repo", "pr_number"]].to_dict("records")
        ],
    )
    monkeypatch.setattr(
        jev_arm.js, "state_for_row", lambda **_: js.BuiltState({"change": {}}, {"state_chars": 1})
    )
    return Client


def _args(private: Path, model: str) -> argparse.Namespace:
    return argparse.Namespace(private=private, corpus=private, model=model)


def test_cap_covers_both_models_and_reruns(tmp_path: Path, client: type[_Client]) -> None:
    for model in (*jh.MODELS, *jh.MODELS):
        try:
            stats = jh.score(_args(tmp_path, model))
            assert "cap" in stats["stopped"]
            assert not stats["complete"]
        except ValueError as error:
            assert "cap is reached" in str(error)
    assert 4.5 < jh.spent_usd(tmp_path) <= jh.CAP_USD
    assert client.calls * jh.cost_usd(client.tokens) <= jh.CAP_USD


def test_each_model_is_asked_by_name_and_resumes(
    tmp_path: Path, client: type[_Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    client.tokens = 100
    monkeypatch.setattr(jh, "held_out", lambda: _rows(20))
    for model in jh.MODELS:
        assert jh.score(_args(tmp_path, model))["scored"] == 20
        assert jh.score(_args(tmp_path, model))["to_score"] == 0
        _, facts = jh.jev_scores(_rows(20), jh.cache_of(tmp_path, model))
        assert facts["versions_returned"] == {model: 20}


def test_stops_when_another_version_answers(tmp_path: Path, client: type[_Client]) -> None:
    client.answered_by = "jev-9.9.9"
    stats = jh.score(_args(tmp_path, jh.MODELS[0]))
    assert "answered by jev-9.9.9" in stats["stopped"]
    assert client.calls <= 2 * jh.WORKERS + 1


def test_scores_are_the_frozen_composites(tmp_path: Path) -> None:
    rows = _rows(3)
    path = tmp_path / "c.jsonl"
    base = {
        "repo": "o/r",
        "question_set_version": jq.QUESTION_SET_VERSION,
        "state_version": js.STATE_VERSION,
    }
    done = {"model": "m", "usage": {"input_tokens": 1}, "answers": _answers()}
    records = [{**base, "pr_number": 0, **done}, {**base, "pr_number": 1, **done}]
    records.append({**base, "pr_number": 2, "error": "context_exceeded"})
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    scores, facts = jh.jev_scores(rows, path)
    features = rows.iloc[0].to_dict()
    assert scores["steelman"][0] == pytest.approx(jq.steelman_composite(_answers(), features))
    assert scores["sensitivity"][0] == pytest.approx(jq.sensitivity_composite(_answers(), features))
    assert scores["steelman"][2] == pytest.approx(scores["steelman"][0])  # the median stands in
    assert facts["unscorable_rows"] == 1
