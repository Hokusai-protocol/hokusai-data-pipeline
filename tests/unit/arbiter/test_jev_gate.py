# ruff: noqa: F811, ANN101 - the corpus fixture is imported, then named as an argument
"""HOK-3026: the gate adapter for arm 4, the Jev steelman."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src.arbiter import jev_gate as jg
from src.arbiter import jev_questions as jq
from src.arbiter import jev_state as js
from src.arbiter.gate import ArmContext
from src.arbiter.gate_arms import ARM_FACTORIES
from tests.unit.arbiter.test_jev_arm import answers, corpus  # noqa: F401 - a fixture
from tests.unit.arbiter.test_llm_arm import _row

FACTS = dict.fromkeys(jq.CODE_TERMS, 10.0)


class FakeJev:
    """Answers every state as risky and counts the calls."""

    calls = 0

    def ask(self, *, model: str, state: dict[str, Any], questions: dict[str, Any]) -> dict:
        assert model == jq.MODEL and set(state) == {"change"} and questions is jq.QUESTIONS
        FakeJev.calls += 1
        return {"model": model, "usage": {"input_tokens": 1000}, "answers": answers(True)}


def _train(n: int = 40) -> pd.DataFrame:
    return pd.DataFrame(
        {"repo": "org/r", "pr_number": range(n), "label": [i % 4 == 0 for i in range(n)], **FACTS}
    ).astype({"label": int})


def _calibration(path: Path, train: pd.DataFrame, skip: int = 0) -> None:
    lines = [
        {
            "repo": row["repo"],
            "pr_number": int(row["pr_number"]),
            "question_set_version": jq.QUESTION_SET_VERSION,
            "state_version": js.STATE_VERSION,
            "answers": answers(bool(row["label"])),
        }
        for _, row in train.iloc[skip:].iterrows()
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def test_arm_4_calibrates_on_answered_training_rows_and_scores_every_row(corpus, tmp_path):
    train = _train()
    calibration = tmp_path / "dev.jsonl"
    _calibration(calibration, train, skip=10)  # ten training rows have no answer: not asked
    FakeJev.calls = 0
    arm = jg.JevSteelmanArm(
        FakeJev,
        cache=tmp_path / "gate.jsonl",
        calibration=calibration,
        max_usd=1.0,
        min_calibration_rows=20,
    )
    context = ArmContext(feature_columns=(), categories={}, content_root=corpus["corpus_root"])
    fitted = arm.fit(train, context)
    assert fitted.calibration_rows == 30 and FakeJev.calls == 0

    # One row Jev answers, one row with no state (PR 8 is not in the frozen feature rows).
    rows = pd.DataFrame([{**_row(corpus), **FACTS}, {**_row(corpus), "pr_number": 8, **FACTS}])
    frame = arm.score(fitted, rows, context)[jg.VARIANT]
    assert FakeJev.calls == 1 and frame.index.equals(rows.index)
    risky = jq.steelman_composite(answers(True), FACTS)
    assert frame["score"].iloc[0] == pytest.approx(risky)
    assert frame["probability"].iloc[0] == pytest.approx(1.0)  # risky answers were all positive
    code = jq.code_risk(FACTS)
    fallback = (1 - jq.CODE_WEIGHT) * fitted.median_composite + jq.CODE_WEIGHT * code
    assert frame["score"].iloc[1] == pytest.approx(fallback)
    assert np.isfinite(frame["probability"]).all()
    arm.score(fitted, rows, context)
    assert FakeJev.calls == 1  # both rows are settled in the cache


def test_arm_4_refuses_a_thin_calibration_cache_and_needs_a_spend_cap(
    corpus, tmp_path, monkeypatch
):
    train = _train()
    calibration = tmp_path / "dev.jsonl"
    _calibration(calibration, train)
    context = ArmContext(feature_columns=(), categories={}, content_root=corpus["corpus_root"])
    with pytest.raises(ValueError, match="at least 5000"):
        jg.JevSteelmanArm(FakeJev, calibration=calibration).fit(train, context)

    monkeypatch.delenv(jg.MAX_USD_VARIABLE, raising=False)
    arm = jg.JevSteelmanArm(
        FakeJev, cache=tmp_path / "g.jsonl", calibration=calibration, min_calibration_rows=20
    )
    rows = pd.DataFrame([{**_row(corpus), **FACTS}])
    with pytest.raises(ValueError, match=jg.MAX_USD_VARIABLE):
        arm.score(arm.fit(train, context), rows, context)
    monkeypatch.setenv(jg.MAX_USD_VARIABLE, "0")
    with pytest.raises(RuntimeError, match="stopped early"):
        arm.score(arm.fit(train, context), rows, context)


def test_arm_4_is_registered_at_the_frozen_question_set_version():
    arm = ARM_FACTORIES[jg.ARM_ID]()
    assert dict(arm.variants()) == {"jev_steelman": "arm4"}
    assert arm.version == jq.QUESTION_SET_VERSION == "jev-qs/0.1.0"
