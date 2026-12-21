import sqlite3

import numpy as np
import pytest

from scripts.arbiter import rework_retrain_score as scoring
from src.arbiter import outcome_remote as remote


class Bundle:
    def prompt(self, index):
        return remote.Prompt(np.array([1, index + 1, 9], dtype=np.uint32), 7, 8)


def test_resumes_only_missing_scores_and_retains_uncertain_charge(tmp_path):
    file = tmp_path / "ledger"
    positions = {"one": 0}
    cap = 3 * (3 * scoring.PREFILL + scoring.OUTPUT)
    calls = []

    def broken(_):
        raise TimeoutError

    def success(prompts):
        calls.append(len(prompts))
        return [0.5 for _ in prompts]

    db = sqlite3.connect(file)
    scoring.open_ledger(db, "fixed-plan", cap)
    with pytest.raises(TimeoutError):
        scoring.score_batches(
            db, Bundle(), positions, {"incumbent": [success], "candidate": [broken]}, cap
        )
    db.close()
    with sqlite3.connect(file) as reopened:
        scoring.open_ledger(reopened, "fixed-plan", cap)
        scoring.score_batches(
            reopened,
            Bundle(),
            positions,
            {"incumbent": [success], "candidate": [success]},
            cap,
        )
        assert reopened.execute("SELECT SUM(cost) FROM reservations").fetchone() == (cap,)
        assert calls == [1, 1]
        with pytest.raises(remote.SpendCapError):
            scoring.charge(reopened, "candidate", 1, cap)
        with pytest.raises(ValueError, match="cap changed"):
            scoring.open_ledger(reopened, "fixed-plan", cap + 1)


def test_prompt_hash_changes_with_binding_of_row_to_tokens():
    assert scoring.prompts_digest(Bundle(), {"one": 0}) != scoring.prompts_digest(
        Bundle(), {"one": 1}
    )
