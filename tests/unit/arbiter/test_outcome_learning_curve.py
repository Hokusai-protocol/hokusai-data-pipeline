"""HOK-3555: the outcome-model learning curve, with the Tinker service stubbed."""

from __future__ import annotations

import stat

import numpy as np
import pandas as pd
import pytest

from scripts.arbiter import outcome_learning_curve as cli
from scripts.arbiter.eval_llm_dev import capture as reference_capture
from src.arbiter import outcome_eval as oe
from src.arbiter import outcome_model as om
from src.arbiter import outcome_tinker as ot
from src.arbiter import rework_risk_v2_arm as v2

REPOS = [f"acme/r{i}" for i in range(12)]


@pytest.fixture
def rows() -> pd.DataFrame:
    """Development rows: 12 repos, 300 PRs each, one in ten positive."""
    n = 300
    rng = np.random.default_rng(0)
    frame = pd.DataFrame(
        {
            "repo": np.repeat(REPOS, n),
            "pr_number": np.tile(np.arange(n), len(REPOS)),
            "merge_sha": "m",
            "as_of": pd.Timestamp("2026-01-01", tz="UTC"),
            "label": np.tile((np.arange(n) % 10 == 0).astype(int), len(REPOS)),
            "sample_weight": 1.0,
            "segment.author.dependency_bot": False,
            "feature.author.is_bot": False,
        }
    )
    frame["feature.x"] = frame["label"] + rng.normal(size=len(frame))
    return frame


@pytest.fixture
def sample(rows, monkeypatch) -> pd.DataFrame:
    monkeypatch.setattr(v2, "NEGATIVE_FRACTION", 0.1)
    out = om.sample_rows(rows)
    return out.assign(text=[f"pr {i}" for i in range(len(out))], tokens=3)


# ------------------------------------------------------------------ design


def test_folds_hold_the_same_number_of_repos():
    folds = om.assign_folds(REPOS)
    assert sorted(folds) == sorted(REPOS)
    assert [list(folds.values()).count(f) for f in range(3)] == [4, 4, 4]
    assert om.assign_folds(reversed(REPOS)) == folds


def test_data_sizes_nest_and_never_hold_the_held_out_fold():
    folds = om.assign_folds(REPOS)
    for fold in range(om.FOLDS):
        for seed in om.SEEDS:
            quarter, half, full = (om.training_repos(folds, fold, p, seed) for p in om.PERCENTS)
            assert (len(quarter), len(half), len(full)) == (2, 4, 8)
            assert half[:2] == quarter and full[:4] == half
            assert all(folds[r] != fold for r in full)


def test_plan_has_27_runs_and_a_stop_leaves_whole_seeds():
    runs = om.all_runs()
    assert len({r.name for r in runs}) == 27
    assert {r.seed for r in runs[:9]} == {0}


def test_row_orders_mix_the_classes(sample):
    """``v2.sample_order`` would put nearly every negative first."""
    run = om.Run(0, 100, 0)
    for frame in (sample, om.training_rows(sample, run)):
        share = frame["label"].mean()
        for part in np.array_split(frame["label"].to_numpy(), 4):
            assert abs(part.mean() - share) < 0.15


def test_training_rows_are_weighted_to_the_population_and_seeded(rows, sample):
    run = om.Run(1, 50, 2)
    train = om.training_rows(sample, run)
    assert train["weight"].mean() == pytest.approx(1.0)
    assert set(train["fold"]) <= {0, 2}
    assert not set(train["repo"]) & set(om.held_out_rows(sample, run)["repo"])
    again = om.training_rows(sample, run)
    pd.testing.assert_frame_equal(train, again)
    total = sample.groupby(["repo", "label"])["weight"].sum()
    assert np.allclose(total, rows.groupby(["repo", "label"]).size())


def test_rendered_text_holds_the_reader_s_content():
    text = om.render_change(
        {
            "change": {
                "title": "Fix it",
                "description": None,
                "files": [
                    {"path": "a.py", "status": "modified", "kind": "source", "size": "tiny",
                     "diff": "in part"}
                ],
                "diff": "=== a.py\n+x",
                "diff_is_partial": True,
            }
        }
    )  # fmt: skip
    assert "Title: Fix it" in text and "[unknown]" in text
    assert "a.py (modified, source, tiny, diff in part)" in text
    assert text.endswith("+x\n[the diff is shown in part]")


def test_private_files_are_owner_only(tmp_path):
    out = om.private_dir(tmp_path / "p")
    om.append_jsonl(out / "a.jsonl", [{"x": 1}])
    with open(out / "a.jsonl", "a") as f:
        f.write('{"x": 2')  # a crash cut this line short
    assert om.read_jsonl(out / "a.jsonl") == [{"x": 1}]
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert stat.S_IMODE((out / "a.jsonl").stat().st_mode) == 0o600


# ------------------------------------------------------------------ guards


def test_paid_and_unknown_models_are_refused():
    ot.check_model(ot.FREE_MODEL)
    with pytest.raises(ot.PaidModelError):
        ot.check_model(ot.PAID_MODEL)
    with pytest.raises(ot.PaidModelError):
        ot.check_model("someone/else", allow_paid=True)
    ot.check_model(ot.PAID_MODEL, allow_paid=True)


def test_ledger_refuses_a_request_that_would_pass_the_cap(tmp_path):
    ledger = ot.Ledger(tmp_path / "spend.jsonl", cap_usd=1.0)
    assert ledger.charge(ot.PAID_MODEL, train=1_000_000) == pytest.approx(0.75)
    with pytest.raises(ot.SpendCapError):
        ledger.charge(ot.PAID_MODEL, train=1_000_000)
    # Another process reads the same file, and the refused request was not recorded.
    other = ot.Ledger(tmp_path / "spend.jsonl", cap_usd=1.0)
    assert other.spent == pytest.approx(0.75)
    other.charge(ot.PAID_MODEL, prefill=1_000_000)
    assert ledger.spent == pytest.approx(0.90)


def test_cap_can_only_be_lowered(tmp_path):
    assert ot.Ledger(tmp_path / "a", cap_usd=1e6).cap == ot.HARD_CAP_USD == 300.0


def test_backend_needs_a_key_from_the_environment(monkeypatch):
    monkeypatch.delenv(ot.KEY_VARIABLE, raising=False)
    with pytest.raises(ValueError, match=ot.KEY_VARIABLE):
        ot.TinkerBackend()


def test_a_checkpoint_served_by_another_model_is_refused():
    backend = object.__new__(ot.TinkerBackend)
    backend.model = ot.FREE_MODEL
    backend._same_model(ot.FREE_MODEL)
    with pytest.raises(ot.PaidModelError):
        backend._same_model(ot.PAID_MODEL)


# ------------------------------------------------------------------ training and scoring


def encode(text: str) -> ot.Prompt:
    return ot.Prompt((1, len(text), 9), yes=7, no=8)


class FakeSession:
    def __init__(self, service: FakeBackend, step: int) -> None:
        self.service, self.at = service, step

    def step(self, batch, lr):
        if len(self.service.steps) == self.service.fail_at:
            self.service.fail_at = None
            raise ConnectionError
        self.service.steps.append((self.at, [(p, y) for p, y, _ in batch], lr))
        self.at += 1
        return lambda: sum(w for _, _, w in batch) * 0.5

    def save_state(self, name):
        self.service.states[f"{name}@{self.at}"] = self.at
        return f"{name}@{self.at}"

    def save_sampler(self, name):
        return f"sampler:{name}"


class FakeBackend:
    model = ot.FREE_MODEL

    def __init__(self, fail_at: int | None = None) -> None:
        self.steps, self.states, self.scored, self.started = [], {}, [], 0
        self.fail_at = fail_at

    def start(self, seed):
        self.started += 1
        return FakeSession(self, 0)

    def resume(self, state):
        return FakeSession(self, self.states[state])

    def yes_logits(self, sampler, prompts):
        self.scored.extend(prompts)
        return [0.25] * len(prompts)


def run_training(backend, rows, tmp_path, **kwargs):
    return ot.train(
        backend, encode, rows, name="r", seed=0, checkpoint_every=2,
        ledger=ot.Ledger(tmp_path / "spend.jsonl"), log=tmp_path / "run.jsonl", **kwargs,
    )  # fmt: skip


def test_only_the_answer_token_is_trained():
    inputs, targets, weights = ot.Prompt((1, 2, 3, 9), yes=7, no=8).training_arrays(1, 0.4)
    assert (inputs, targets, weights) == ([1, 2, 3], [2, 3, 7], [0.0, 0.0, 0.4])
    assert ot.Prompt((1, 9), yes=7, no=8).training_arrays(0, 1.0)[1] == [8]


def test_interrupted_training_resumes_at_the_checkpoint(sample, tmp_path):
    rows = sample.head(ot.BATCH * 5 + 3)
    whole = FakeBackend()
    (tmp_path / "whole").mkdir()
    run_training(whole, rows, tmp_path / "whole")
    assert len(whole.steps) == 6 and whole.steps[0][2] == ot.LEARNING_RATE

    broken = FakeBackend(fail_at=3)
    with pytest.raises(ConnectionError):
        run_training(broken, rows, tmp_path)
    done = run_training(broken, rows, tmp_path)
    assert done.sampler == "sampler:r" and broken.started == 1
    # Step 2 was sent before the failure and is sent again: the last checkpoint is at step 2.
    assert [s[0] for s in broken.steps] == [0, 1, 2, 2, 3, 4, 5]
    assert broken.steps[3:] == whole.steps[2:]
    # A finished run is not trained again.
    assert run_training(broken, rows, tmp_path).sampler == "sampler:r"
    assert len(broken.steps) == 7


def test_resuming_with_other_settings_is_refused(sample, tmp_path):
    run_training(FakeBackend(), sample.head(40), tmp_path, stop_after=1)
    with pytest.raises(ValueError, match="other settings"):
        run_training(FakeBackend(), sample.head(50), tmp_path)


def test_training_stops_at_the_cap_before_sending(sample, tmp_path):
    backend = FakeBackend()
    backend.model = ot.PAID_MODEL
    ledger = ot.Ledger(tmp_path / "spend.jsonl", cap_usd=1e-9)
    with pytest.raises(ot.SpendCapError):
        ot.train(
            backend, encode, sample.head(64), name="r", seed=0, ledger=ledger,
            log=tmp_path / "run.jsonl",
        )  # fmt: skip
    assert backend.steps == []


def test_scoring_resumes_and_keeps_one_answer_per_row(sample, tmp_path):
    backend, out = FakeBackend(), tmp_path / "scores.jsonl"
    common = {"sampler": "s", "ledger": ot.Ledger(tmp_path / "spend.jsonl"), "out": out}
    assert ot.score(backend, encode, sample.head(10), **common) == 10
    assert ot.score(backend, encode, sample.head(30), **common) == 20
    assert len(om.read_jsonl(out)) == 30 == len(backend.scored)


def test_smoke_scores_no_pull_request_and_reports_no_ranking(sample, tmp_path):
    backend = FakeBackend()
    seen = []

    def recording(text):
        seen.append(text)
        return encode(text)

    result = ot.smoke(
        backend, recording, sample, examples=128,
        ledger=ot.Ledger(tmp_path / "spend.jsonl"), log=tmp_path / "smoke.jsonl",
    )  # fmt: skip
    assert backend.started == 1 and [s[0] for s in backend.steps] == [0, 1, 2, 3]
    trained = {t for t in seen if t.startswith("pr ")}
    allowed = om.training_rows(sample, om.Run(0, 100, 0))
    assert trained <= set(allowed["text"]) and len(trained) == 128
    assert len(backend.scored) == len(seen) - 128 == 64  # made-up prompts only
    assert result["steps"] == 4 and result["full_plan"]["free_model_usd"] == 0
    assert {"train_hours", "score_hours", "paid_model_usd"} <= set(result["full_plan"])
    assert "capture" not in str(result)


def test_tinker_requests_match_the_sdk(monkeypatch):
    """Runs where ``tinker`` is installed: the request objects must be ones the SDK accepts."""
    tinker = pytest.importorskip("tinker")

    class Future:
        def __init__(self, value):
            self.value = value

        def result(self):
            return self.value

    class Client:
        def forward_backward(self, data, loss_fn):
            self.data = data
            metrics = type("Output", (), {"metrics": {"loss:sum": 2.0}})
            return Future(metrics)

        def optim_step(self, params):
            assert isinstance(params, tinker.AdamParams)
            return Future(None)

        async def sample(self, prompt, num_samples, sampling_params, target_prompt_logprobs):
            assert target_prompt_logprobs.to_torch()[-1].tolist() == [7, 8]
            import torch

            values = torch.zeros((prompt.length - 1, 2))
            values[-1] = torch.tensor([-1.0, -3.0])
            logprobs = tinker.TensorData.from_torch(values)
            return type("Response", (), {"target_prompt_logprobs": logprobs})

    client = Client()
    assert ot.TinkerSession(client).step([(encode("a"), 1, 0.5)], 1e-4)() == 2.0
    assert client.data[0].loss_fn_inputs["target_tokens"].to_numpy().tolist() == [1, 7]

    backend = object.__new__(ot.TinkerBackend)
    backend._samplers = {"s": client}
    assert backend.yes_logits("s", [encode("a")]) == [2.0]


# ------------------------------------------------------------------ evaluation


def test_capture_matches_the_earlier_evaluations():
    rng = np.random.default_rng(1)
    y, w = (rng.random(400) < 0.3).astype(float), rng.uniform(1, 40, 400)
    for score in (rng.random(400), rng.integers(0, 5, 400).astype(float)):
        repo = oe.RepoScores(y, w, {"s": score})
        assert repo.capture("s") == pytest.approx(reference_capture(y, score, w))
        pick = rng.integers(0, 400, 400)
        counts = np.bincount(pick, minlength=400)
        assert repo.capture("s", counts) == pytest.approx(
            reference_capture(y[pick], score[pick], w[pick])
        )


@pytest.mark.parametrize(
    ("gain", "interval", "full", "expected", "issue_rule"),
    [
        (0.06, (0.01, 0.11), 0.30, "RISING", "RISING"),
        (0.06, (-0.01, 0.13), 0.30, "UNCLEAR", "UNCLEAR"),
        (0.06, (0.01, 0.11), 0.24, "UNCLEAR", "UNCLEAR"),  # not above 50%
        (0.005, (-0.06, 0.07), 0.30, "UNCLEAR", "FLAT"),  # the interval still holds 5 points
        (0.01, (-0.02, 0.04), 0.30, "FLAT", "UNCLEAR"),
        (0.06, (0.01, 0.11), 0.19, "FLAT", "FLAT"),  # the floor
    ],
)
def test_outcome_rule(gain, interval, full, expected, issue_rule):
    facts = {"gain": gain, "interval": interval, "full": full, "half": 0.25, "classical": 0.2}
    assert oe.outcome(**facts) == expected
    assert oe.outcome(**facts, issue_rule=True) == issue_rule


def test_report_finds_a_rising_curve_and_names_no_repo(rows, sample, monkeypatch):
    monkeypatch.setattr(v2, "FEATURE_PARAMS", {"max_iter": 5, "random_state": 0})
    rng = np.random.default_rng(2)
    for percent, signal in zip(om.PERCENTS, (0.2, 1.0, 3.0), strict=True):
        for seed in om.SEEDS:
            noise = rng.normal(size=len(sample))
            sample[oe.own(percent, seed)] = signal * sample["label"] + noise
    answers = np.zeros((len(sample), 2))
    answers[:, 0] = sample["label"] + rng.normal(size=len(sample))
    known = np.ones(len(sample), dtype=bool)
    known[:5] = False
    fitted = oe.fitted_scores(sample, rows[["feature.x"]].to_numpy(), rows, answers, known)
    assert not fitted.isna().any().any()
    scores = pd.concat([sample, fitted], axis=1)
    scores[oe.FRONTIER] = oe.stated_score(answers, known)
    others = [oe.CLASSICAL, oe.FRONTIER, oe.STACKED_V2]
    result = oe.report(scores, others, resamples=200)
    assert result["outcome"] == "RISING"
    assert len(result["gain_by_seed"]) == 3
    assert result["stack_minus_frontier_reader"]["100"]["points"] > 0
    assert "doublings_to_frontier_reader" in result
    assert "acme" not in str(result)


def test_cli_refuses_a_paid_model_without_the_flag(tmp_path, capsys):
    code = cli.main(["smoke", "--private", str(tmp_path), "--model", ot.PAID_MODEL])
    assert code == 1 and "owner must approve" in capsys.readouterr().err


def test_train_command_scores_each_run_on_its_held_out_fold_only(
    sample, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(ot, "TinkerBackend", lambda model, allow_paid: FakeBackend())
    monkeypatch.setattr(ot, "cookbook_encoder", lambda model: encode)
    monkeypatch.setattr(cli, "load_sample", lambda args: sample)
    monkeypatch.setattr(ot, "SPEND_FILE", str(tmp_path / "ledger" / "spend.jsonl"))
    for _ in range(2):  # a second call finds everything done
        assert cli.main(["train", "--private", str(tmp_path), "--runs", "f1-p025-s0"]) == 0
    scored = om.read_jsonl(tmp_path / "scores-f1-p025-s0.jsonl")
    held_out = om.held_out_rows(sample, om.Run(1, 25, 0))
    assert [r["pr_number"] for r in scored] == held_out["pr_number"].tolist()
    assert [r["scored"] for r in om.read_jsonl(tmp_path / "runs.jsonl")] == [len(held_out), 0]
    assert "acme" not in capsys.readouterr().out
    # The ledger does not follow --private, so a new folder cannot reset the cap.
    assert (tmp_path / "ledger" / "spend.jsonl").exists()
