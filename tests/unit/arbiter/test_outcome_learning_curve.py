"""HOK-3555: the outcome-model learning curve, with the Tinker service stubbed."""

from __future__ import annotations

import argparse
import json
import os
import stat

import numpy as np
import pandas as pd
import pytest

from scripts.arbiter import outcome_learning_curve as cli
from scripts.arbiter.eval_llm_dev import capture as reference_capture
from src.arbiter import outcome_eval as oe
from src.arbiter import outcome_model as om
from src.arbiter import outcome_remote as remote
from src.arbiter import rework_risk_v2_arm as v2


def make_rows(names: list[str], n: int = 200) -> pd.DataFrame:
    """Return ``n`` PRs per repo over two years, one in ten positive."""
    rng = np.random.default_rng(0)
    number = np.tile(np.arange(n), len(names))
    frame = pd.DataFrame(
        {
            "repo": np.repeat(names, n),
            "pr_number": number,
            "merge_sha": "m",
            "as_of": pd.Timestamp("2024-07-01", tz="UTC") + pd.to_timedelta(number * 3.5, unit="D"),
            "label": (number % 10 == 0).astype(int),
            "sample_weight": 1.0,
            "segment.author.dependency_bot": False,
            "feature.author.is_bot": False,
        }
    )
    frame["feature.x"] = frame["label"] + rng.normal(size=len(frame))
    return frame


@pytest.fixture
def rows() -> pd.DataFrame:
    return make_rows([f"acme/r{i}" for i in range(12)])


@pytest.fixture
def sample(rows, monkeypatch) -> pd.DataFrame:
    monkeypatch.setattr(v2, "NEGATIVE_FRACTION", 0.1)
    monkeypatch.setattr(om, "VALIDATION_POSITIVES", (1, 1000))
    monkeypatch.setattr(om, "OWN_HISTORY_POSITIVES", 5)
    monkeypatch.setattr(om, "SEEDS", (0,))
    return om.sample_rows(rows, make_rows([f"sealed/r{i}" for i in range(6)]))


# ------------------------------------------------------------------ design


def test_training_only_repos_are_never_scored(sample):
    extra = sample["fold"] == -1
    assert set(sample.loc[extra, "repo"]) == {f"sealed/r{i}" for i in range(6)}
    assert sorted(sample.loc[~extra, "fold"].unique()) == list(range(12))
    runs = om.all_runs(sample)
    assert not any(extra.iloc[r.score].any() for r in runs)
    assert any(extra.iloc[r.train].any() for r in runs)


def test_a_run_never_sees_the_repo_it_scores_or_its_validation_repo_in_training(sample):
    repos = sample["repo"].to_numpy()
    for run in om.all_runs(sample):
        if run.stage in ("repos", "rows"):
            parts = [set(repos[getattr(run, p)]) for p in ("train", "validate", "score")]
            assert all(parts) and not parts[0] & parts[1]
            assert not (parts[0] | parts[1]) & parts[2]


def test_data_sizes_nest(sample):
    runs = {r.name: r for r in om.all_runs(sample)}
    for fold in range(12):
        for stage in ("repos", "rows"):
            parts = [set(runs[f"{stage}-f{fold:02d}-p{p:03d}-s0"].train) for p in (25, 50)]
            parts.append(set(runs[f"repos-f{fold:02d}-p100-s0"].train))
            assert parts[0] < parts[1] < parts[2]
        counts = [
            sample["repo"].iloc[runs[f"repos-f{fold:02d}-p{p:03d}-s0"].train].nunique()
            for p in om.PERCENTS
        ]
        assert counts == [4, 8, 16]
        small = runs[f"rows-f{fold:02d}-p025-s0"].train
        assert abs(sample["label"].iloc[small].mean() - sample["label"].mean()) < 0.15


def test_the_secondary_curve_runs_last(sample):
    stages = [r.stage for r in om.all_runs(sample)]
    assert stages == ["base"] * 2 + ["repos"] * 36 + ["own"] * 12 + ["rows"] * 24


def test_own_history_trains_only_on_outcomes_known_before_the_scored_rows(sample):
    own = [r for r in om.all_runs(sample) if r.stage == "own"]
    for run in own:
        seen = sample.iloc[np.concatenate([run.train, run.validate])]
        scored = sample.iloc[run.score]
        assert set(seen["repo"]) == set(scored["repo"])
        assert (seen["as_of"] + om.LABEL_WINDOW).max() <= scored["as_of"].min()


def test_row_orders_mix_the_classes_and_weights_match_the_population(rows, sample):
    """``v2.sample_order`` would put nearly every negative first."""
    scored = sample[sample["fold"] >= 0]
    for part in np.array_split(scored["label"].to_numpy(), 4):
        assert abs(part.mean() - scored["label"].mean()) < 0.15
    total = scored.groupby(["repo", "label"])["weight"].sum()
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
    remote.append_jsonl(out / "a.jsonl", [{"x": 1}])
    with open(out / "a.jsonl", "a") as f:
        f.write('{"x": 2')  # a crash cut this line short
    assert remote.read_jsonl(out / "a.jsonl") == [{"x": 1}]
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert stat.S_IMODE((out / "a.jsonl").stat().st_mode) == 0o600


# ------------------------------------------------------------------ guards


def test_only_the_free_model_runs(tmp_path):
    remote.check_model(remote.MODEL)
    paid = "thinkingmachines/Inkling-2-Mini"
    with pytest.raises(remote.ModelError):
        remote.check_model(paid)
    with pytest.raises(remote.ModelError):
        remote.Ledger(tmp_path / "spend.jsonl").charge(paid, train=1)


def test_ledger_refuses_a_request_that_would_pass_the_cap(tmp_path, monkeypatch):
    monkeypatch.setitem(remote.PRICES, remote.MODEL, (0.75, 0.15))
    ledger = remote.Ledger(tmp_path / "spend.jsonl", cap_usd=1.0)
    ledger.charge(remote.MODEL, train=1_000_000)
    with pytest.raises(remote.SpendCapError):
        ledger.charge(remote.MODEL, train=1_000_000)
    # Another process reads the same file, and the refused request was not recorded.
    other = remote.Ledger(tmp_path / "spend.jsonl", cap_usd=1e6)
    assert other.spent == pytest.approx(0.75) and other.cap == remote.HARD_CAP_USD == 300.0


def test_backend_needs_a_key_from_the_environment(monkeypatch):
    monkeypatch.delenv(remote.KEY_VARIABLE, raising=False)
    with pytest.raises(ValueError, match=remote.KEY_VARIABLE):
        remote.TinkerBackend()


def test_only_transient_errors_are_retried():
    def error(status: int) -> Exception:
        e = Exception()
        e.status_code = status
        return e

    assert all(remote.is_transient(error(s)) for s in (408, 429, 500, 503))
    assert not any(remote.is_transient(error(s)) for s in (400, 401, 402, 403, 404))
    assert remote.is_transient(ConnectionError())
    assert not remote.is_transient(remote.SpendCapError())
    assert not remote.is_transient(remote.ModelError())
    assert not remote.is_transient(KeyError())


# ------------------------------------------------------------------ the service, stubbed


class FakeSession:
    def __init__(self, service: FakeService, at: int = 0) -> None:
        self.service, self.at = service, at

    def step(self, batch, lr):
        self.service.request()
        self.service.steps += 1
        self.at += 1
        return lambda: sum(w for _, _, w in batch) * 0.5

    def logits(self, prompts):
        self.service.request()
        return [float(p.tokens[1]) for p in prompts]

    def save(self, name):
        path = f"tinker://{len(self.service.states)}/{name}"
        self.service.states[path] = self.at
        return path


class FakeService:
    """Answers with the prompt's second token. Raises the queued errors, by request number."""

    def __init__(self, errors: dict[int, Exception] | None = None) -> None:
        self.errors, self.requests, self.steps, self.closed = errors or {}, 0, 0, 0
        self.states: dict[str, int] = {}

    def request(self):
        self.requests += 1
        if self.requests in self.errors:
            raise self.errors.pop(self.requests)

    def start(self, seed):
        return FakeSession(self)

    def resume(self, state):
        return FakeSession(self, self.states[state])

    def delete(self, state):
        del self.states[state]

    def close(self):
        self.closed += 1

    def base_logits(self, prompts):
        return FakeSession(self).logits(prompts)

    def base_answers(self, prompts):
        self.request()
        return [[int(p.tokens[1])] for p in prompts]


def fake_renderer() -> cli.Renderer:
    def question(state):
        return remote.Prompt(np.array([1, state["n"], 5, 9], dtype=np.uint32), 7, 8)

    return cli.Renderer(
        question=question,
        reader=lambda state: np.array([2, state["n"]], dtype=np.uint32),
        empty_question=np.array([1, 5, 9]),
        decode=lambda tokens: f"risk {tokens[0]}",
    )


@pytest.fixture
def args(sample, tmp_path, monkeypatch) -> argparse.Namespace:
    """A bundle built from made-up states. A row's token is its place in the sample."""
    keys = zip(sample["repo"], sample["pr_number"], strict=True)
    states = [(k, {"n": i}) for i, k in enumerate(keys)]
    monkeypatch.setattr(cli, "load_sample", lambda args: sample)
    monkeypatch.setattr(om, "states", lambda cache: iter(reversed(states)))
    monkeypatch.setattr(cli, "reader_risk", lambda text: float(text.split()[1]))
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    args = argparse.Namespace(private=om.private_dir(tmp_path / "private"))
    cli.bundle(args, fake_renderer())
    args.results = args.private / "bundle" / "results"
    return args


def runner(args, service) -> remote.Runner:
    folder = args.private / "bundle"
    args.results.mkdir(exist_ok=True)
    ledger = remote.Ledger(args.results / "spend.jsonl")
    return remote.Runner(lambda: service, remote.Bundle(folder), ledger, args.results)


# ------------------------------------------------------------------ bundle, train, collect


def test_the_bundle_holds_no_repo_no_pr_number_and_no_salt(args, sample):
    folder = args.private / "bundle"
    salt = (args.private / "salt").read_bytes()
    for path in folder.iterdir():
        content = path.read_bytes()
        assert b"acme" not in content and b"sealed/" not in content and salt not in content
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(set(np.load(folder / "ids.npy"))) == len(sample)


def test_bundle_train_and_collect_end_to_end(args, sample):
    class ThrottledError(Exception):
        status_code = 429

    service = FakeService({3: ThrottledError(), 40: ConnectionError(), 90: ThrottledError()})
    waits = []
    job = runner(args, service)
    assert remote.train_all(job, sleep=waits.append) is None
    assert len(waits) == 3 and service.states == {}  # every checkpoint was deleted
    status = (args.results / "status.json").read_text()
    assert status.count("\n") == 1
    runs = om.all_runs(sample)
    assert service.closed == len(runs) + 3  # each run and each retry closed its session
    expected = {"runs_done": len(runs), "runs_left": 0, "last_error": "ThrottledError"}
    assert {k: v for k, v in json.loads(status).items() if k != "at"} == expected

    # A second call finds everything done.
    again = FakeService()
    remote.train_all(runner(args, again))
    assert again.requests == 0

    assert cli.collect(args, fake_renderer().decode)["runs_collected"] == len(runs)
    found = json.loads((args.private / "collected.json").read_text())
    scored, base = cli.add_answers(sample, runs, found)
    place = scored.index.to_numpy(float)
    for column in ("outcome.25.0", "outcome.100.0", "rows.50.0", "base-question", oe.BASE):
        assert np.array_equal(scored[column], place)  # each answer is back on its own row
    assert base["base_model_usable_answers"] == 1.0
    assert 0 < scored["own.0"].notna().sum() < len(scored)

    # A stop before the secondary curve still evaluates, without that curve.
    partial = {k: v for k, v in found.items() if not k.startswith("rows-f11")}
    assert not [c for c in cli.add_answers(sample, runs, partial)[0] if c.startswith("rows.")]


def test_a_restart_resumes_at_the_last_checkpoint(args, sample):
    whole = FakeService()
    job = runner(args, whole)
    run = next(r for r in job.bundle.manifest["runs"] if r["name"] == "repos-f00-p100-s0")
    job.train(run, job.connect())
    states = [r for r in remote.read_jsonl(job.log(run)) if "state" in r]
    job.log(run).unlink()

    broken = FakeService({states[0]["step"] + 12: ConnectionError()})
    job = runner(args, broken)
    with pytest.raises(ConnectionError):
        job.train(run, job.connect())
    assert [r["step"] for r in remote.read_jsonl(job.log(run)) if "state" in r]
    job.train(run, job.connect())
    after = [r for r in remote.read_jsonl(job.log(run)) if "state" in r]
    assert [r["step"] for r in after] == [r["step"] for r in states]


def test_an_error_that_needs_a_person_stops_every_run(args):
    class BillingError(Exception):
        status_code = 402

    service = FakeService({5: BillingError("text of a pull request")})
    assert remote.train_all(runner(args, service), workers=2) == "BillingError"
    status = (args.results / "status.json").read_text()
    assert "BillingError (stopped)" in status and "pull request" not in status


def test_collect_refuses_scores_of_other_rows(args):
    remote.train_all(runner(args, FakeService()))
    path = next(args.results.glob("scores-own-*"))
    path.write_text("".join(path.read_text().splitlines(keepends=True)[1:]))
    with pytest.raises(ValueError, match="exactly its own rows"):
        cli.collect(args, fake_renderer().decode)


def test_smoke_scores_no_pull_request(args):
    seen = []

    class Service(FakeService):
        def base_logits(self, prompts):
            seen.extend(prompts)
            return [0.0] * len(prompts)

    result = remote.smoke(runner(args, Service()), steps=2)
    assert len(result["loss_by_step"]) == 2 and len(seen) == remote.SCORE_ROWS
    assert all(len(p.tokens) == 4003 for p in seen)  # made-up text and the question
    assert set(result["most_hours_by_stage"]) == {"base", "repos", "own", "rows"}


def test_training_stops_once_validation_stops_improving():
    assert not remote.stops_early([3, 2, 1])
    assert not remote.stops_early([1, 2])
    assert not remote.stops_early([2, 3, 1])
    assert remote.stops_early([1, 2, 3])


def test_tinker_requests_match_the_sdk():
    """Runs where ``tinker`` is installed: the request objects must be ones the SDK accepts."""
    tinker = pytest.importorskip("tinker")

    class Future:
        def __init__(self, value):
            self.value = value

        def result(self):
            return self.value

    def pair(prompt_length):
        values = np.zeros((prompt_length - 1, 2), dtype=np.float32)
        values[-1] = (-1.0, -3.0)
        return tinker.TensorData.from_numpy(values)

    class Client:
        def forward_backward(self, data, loss_fn):
            self.data = data
            return Future(type("Output", (), {"metrics": {"loss:sum": 2.0}}))

        def optim_step(self, params):
            assert isinstance(params, tinker.AdamParams)
            return Future(None)

        def forward(self, data, loss_fn):
            assert data[0].loss_fn_inputs["target_tokens"].to_numpy()[-1].tolist() == [7, 8]
            outputs = [{"logprobs": pair(d.model_input.length + 1)} for d in data]
            return Future(type("Output", (), {"loss_fn_outputs": outputs}))

        def sample(self, prompt, num_samples, sampling_params, target_prompt_logprobs=None):
            if target_prompt_logprobs is not None:
                assert target_prompt_logprobs.data == [7, 8]  # the last row's only
                assert target_prompt_logprobs.shape == [prompt.length - 1, 2]
                assert target_prompt_logprobs.sparse_crow_indices == [0, 0, 2]
            sequence = type("Sequence", (), {"tokens": [4, 5]})
            fields = {"target_prompt_logprobs": pair(prompt.length), "sequences": [sequence]}
            return Future(type("Response", (), fields))

    client, prompt = Client(), remote.Prompt(np.array([1, 2, 9], dtype=np.uint32), 7, 8)
    session = remote.TinkerSession(client)
    assert session.step([(prompt, 1, 0.5)], 1e-4)() == 2.0
    assert client.data[0].loss_fn_inputs["target_tokens"].to_numpy().tolist() == [2, 7]
    assert client.data[0].loss_fn_inputs["weights"].to_numpy().tolist() == [0.0, 0.5]
    assert session.logits([prompt]) == [2.0]

    backend = object.__new__(remote.TinkerBackend)
    backend._base = client
    assert backend.base_logits([prompt]) == [2.0]
    assert backend.base_answers([prompt]) == [[4, 5]]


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


def test_report_finds_a_rising_curve_and_names_no_repo(monkeypatch):
    monkeypatch.setattr(v2, "NEGATIVE_FRACTION", 0.1)
    monkeypatch.setattr(v2, "FEATURE_PARAMS", {"max_iter": 5, "random_state": 0})
    rows = make_rows([f"acme/r{i}" for i in range(4)])
    sample = om.sample_rows(rows)
    rng = np.random.default_rng(2)
    label = sample["label"]
    for percent, signal in zip(om.PERCENTS, (0.2, 1.0, 3.0), strict=True):
        for seed in om.SEEDS:
            for stage in ("repos", "rows"):
                name = oe.trained(percent, seed, stage)
                sample[name] = signal * label + rng.normal(size=len(sample))
    for seed in om.SEEDS:
        sample[f"own.{seed}"] = rng.normal(size=len(sample))
    sample[oe.BASE] = rng.normal(size=len(sample))
    answers = np.zeros((len(sample), 2))
    answers[:, 0] = label + rng.normal(size=len(sample))
    known = np.ones(len(sample), dtype=bool)
    known[:5] = False
    fitted = oe.fitted_scores(sample, rows[["feature.x"]].to_numpy(), rows, answers, known)
    assert not fitted.isna().any().any()
    scores = pd.concat([sample, fitted], axis=1)
    scores[oe.FRONTIER] = oe.stated_score(answers, known)
    others = [oe.CLASSICAL, oe.FRONTIER, oe.STACKED_V2]
    result = oe.report(scores, others, resamples=50)
    assert result["outcome"] == result["outcome_under_the_issue_rule"] == "RISING"
    assert result["attributed_to_outcome_training"]
    main = result["curve_by_repos"]
    assert main["per_doubling"]["points"] == pytest.approx(main["gain_100_minus_25"]["points"] / 2)
    assert "curve_by_rows" in result and "doublings_to_frontier_reader" in result
    history = oe.own_history_report(scores, resamples=50)
    assert history["pooled_minus_own"]["points"] > 0 and history["descriptive_only"]
    assert set(cli.calibration(scores)) == {"trained_25", "trained_50", "trained_100", "base_rate"}
    assert "acme" not in str(result) + str(history)
