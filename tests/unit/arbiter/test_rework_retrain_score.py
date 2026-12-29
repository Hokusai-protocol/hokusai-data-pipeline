import asyncio
import sqlite3
import sys
from types import SimpleNamespace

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


def test_paid_sampler_submits_once_per_reserved_prompt(monkeypatch):
    requests = []

    class Poll:
        def __init__(self, response, holder, pending, **kwargs):
            self.pending = pending

        async def result_async(self):
            return self.pending

    class Client:
        _cloned_sampler_id = None
        _request_id_counter = 0
        holder = SimpleNamespace(
            run_coroutine_threadsafe=lambda coro: SimpleNamespace(result=lambda: asyncio.run(coro))
        )

        def get_base_model(self):
            return scoring.PAID_MODEL

        async def _join_sampling_session(self):
            self._cloned_sampler_id = 1

        async def _send_asample_request(self, **kwargs):
            requests.append(kwargs["request_id"])
            return None if len(requests) == 1 else 0.4

        def _get_futures_poller(self):
            return None

    monkeypatch.setattr(scoring, "version", lambda _: "0.41.0")
    monkeypatch.setitem(
        sys.modules, "tinker", SimpleNamespace(types=SimpleNamespace(SampleResponse=object))
    )
    monkeypatch.setitem(sys.modules, "tinker.lib.api_future_impl", SimpleNamespace(_APIFuture=Poll))
    monkeypatch.setitem(
        sys.modules,
        "tinker.lib.public_interfaces.sampling_client",
        SimpleNamespace(_tensor_data_to_model=lambda x: x),
    )
    monkeypatch.setattr(
        scoring.fine_tuned,
        "_request",
        lambda prompt: {
            "prompt": prompt,
            "sampling_params": None,
            "target_prompt_logprobs": None,
        },
    )
    monkeypatch.setattr(scoring.fine_tuned, "_answer", lambda response: response)
    service = SimpleNamespace(create_sampling_client=lambda **kw: SimpleNamespace(result=Client))
    (ask,) = scoring.paid_samplers(service, ["sampler"])
    assert ask([Bundle().prompt(0), Bundle().prompt(1)]) == [None, 0.4]
    assert requests == [0, 1]


def test_paid_rate_change_blocks_comparison():
    current = {"tinker_id": scoring.PAID_MODEL, "prefill": "$0.15", "sample": "$0.50"}
    scoring.check_rates([current])
    with pytest.raises(remote.SpendCapError, match="published Tinker rates|Published Tinker rates"):
        scoring.check_rates([{**current, "prefill": "$0.16"}])
    with pytest.raises(ValueError, match="unique published rate"):
        scoring.check_rates([current, current])
