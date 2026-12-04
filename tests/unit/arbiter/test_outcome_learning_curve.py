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
    assert sample[~extra].groupby("fold")["repo"].nunique().tolist() == [4, 4, 4]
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
    for fold in range(om.FOLDS):
        full = runs[f"fold{fold}-p100-s0"].train
        for stage in ("fold", "rows"):
            parts = [set(runs[f"{stage}{fold}-p{p:03d}-s0"].train) for p in (25, 50)]
            assert parts[0] < parts[1] < set(full)
        trained = [runs[f"fold{fold}-p{p:03d}-s0"].train for p in om.PERCENTS]
        assert [sample["repo"].iloc[t].nunique() for t in trained] == [3, 6, 13]


def test_each_seed_is_whole_before_the_next_and_deferred_stages_come_last(sample, monkeypatch):
    monkeypatch.setattr(om, "SEEDS", (0, 1))
    runs = om.all_runs(sample)
    stages = [r.stage for r in runs]
    assert stages == ["base"] * 2 + ["repos"] * 18 + ["own"] * 24 + ["rows"] * 12
    assert [r.seed for r in runs if r.stage == "repos"] == [0] * 9 + [1] * 9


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


def error(name: str = "Exception", **fields) -> Exception:
    return type(name, (Exception,), fields)()


def test_only_transient_errors_are_retried_without_limit():
    assert all(remote.is_transient(error(status_code=s)) for s in (408, 410, 429, 500, 503))
    assert not any(remote.is_transient(error(status_code=s)) for s in (400, 401, 402, 403, 404))
    assert remote.is_transient(ConnectionError())
    assert remote.is_transient(error("RetryableException"))  # a request expired in a long pause
    assert not remote.is_transient(remote.SpendCapError())
    assert not remote.is_transient(remote.ModelError())
    assert not remote.is_transient(KeyError())


def test_an_http_status_behind_a_value_error_counts():
    """The SDK raises some HTTP errors as a ValueError from the original."""
    for status, transient, lost in ((402, False, False), (404, False, True), (503, True, False)):
        hidden = ValueError()
        hidden.__cause__ = error(status_code=status)
        assert remote.is_transient(hidden) is transient
        assert remote.may_be_lost_session(hidden) is lost


def test_a_pause_past_the_sdk_s_own_timeout_is_retried():
    """Runs the SDK's retry handler with a request that never gets an answer."""
    asyncio = pytest.importorskip("asyncio")
    pytest.importorskip("tinker")
    from tinker.lib.retry_handler import RetryConfig, RetryHandler

    async def paused() -> None:
        await asyncio.sleep(60)

    async def run() -> None:
        assert RetryConfig().progress_timeout == 120 * 60
        await RetryHandler(RetryConfig(progress_timeout=0.05)).execute(paused)

    with pytest.raises(Exception, match="No progress made") as caught:
        asyncio.run(run())
    assert remote.is_transient(caught.value)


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
        self.service.saves += 1
        path = f"tinker://{self.service.saves}/{name}"
        self.service.states[path] = self.at
        return path

    save_sampler = save


class FakeService:
    """Answers with the prompt's second token. Raises the queued errors, by request number."""

    def __init__(self, errors: dict[int, Exception] | None = None) -> None:
        self.errors, self.requests, self.steps, self.saves = errors or {}, 0, 0, 0
        self.states: dict[str, int] = {}
        self.training_clients = self.most_clients = self.most_states = self.closed = 0
        self.resumed: list[int] = []

    def request(self):
        self.requests += 1
        self.most_states = max(self.most_states, len(self.states))
        if self.requests in self.errors:
            raise self.errors.pop(self.requests)

    def start(self, seed, at=0):
        self.training_clients += 1
        self.most_clients = max(self.most_clients, self.training_clients)
        return FakeSession(self, at)

    def resume(self, state):
        self.resumed.append(self.states[state])
        return self.start(0, self.states[state])

    def delete(self, state):
        del self.states[state]

    def close(self):
        self.closed += 1
        self.training_clients = 0

    def logits(self, prompts, sampler=None):
        assert sampler is None or sampler in self.states
        assert self.training_clients == 0  # the trained model's client was closed first
        return FakeSession(self).logits(prompts)


def fake_renderer() -> cli.Renderer:
    def question(state):
        return remote.Prompt(np.array([1, state["n"], 5, 9], dtype=np.uint32), 7, 8)

    return cli.Renderer(
        question=question,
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
    args.results = [args.private / cli.BUNDLE / "results"]
    return args


def runner(args, service) -> remote.Runner:
    folder = args.private / cli.BUNDLE
    out = args.results[0]
    out.mkdir(exist_ok=True)
    return remote.Runner(
        lambda: service, remote.Bundle(folder), remote.Ledger(out / "spend.jsonl"), out
    )


# ------------------------------------------------------------------ bundle, train, collect


def test_the_bundle_holds_no_repo_no_pr_number_and_no_salt(args, sample):
    folder = args.private / cli.BUNDLE
    salt = (args.private / "salt").read_bytes()
    for path in folder.iterdir():
        content = path.read_bytes()
        assert b"acme" not in content and b"sealed/" not in content and salt not in content
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(set(np.load(folder / "ids.npy"))) == len(sample)


def first_bundle_results(args, sample):
    """Write the first bundle's results: the reader's answers, and others that must not be used."""
    old = args.private / "old"
    old.mkdir()
    ids = cli.row_ids(sample, args.private)
    scored = np.flatnonzero(sample["fold"] >= 0)
    for name in ("base-reader", "base-question", "repos-f00-p025-s0"):
        records = [{"id": ids[i], "answer": [int(i)]} for i in scored]
        remote.append_jsonl(old / f"scores-{name}.jsonl", records)
        remote.append_jsonl(old / f"log-{name}.jsonl", [{"done": True, "seconds": 1}])
    return old


def test_bundle_train_and_collect_end_to_end(args, sample):
    errors = {3: error("Throttled", status_code=429), 40: ConnectionError()}
    service = FakeService({**errors, 90: error("RetryableException")})
    waits = []
    job = runner(args, service)
    names = [r["name"] for r in job.bundle.manifest["runs"]]
    assert len(names) == 10 and names[0] == "base-capped"
    assert remote.train_all(job, sleep=waits.append) is None
    assert len(waits) == 3 and service.states == {}  # every checkpoint was deleted
    assert service.most_clients == 1 and service.most_states <= 3
    status = (args.results[0] / "status.json").read_text()
    assert status.count("\n") == 1
    expected = {"runs_done": 10, "runs_left": 0, "last_error": "RetryableException"}
    assert {k: v for k, v in json.loads(status).items() if k != "at"} == expected

    # A second call finds everything done.
    again = FakeService()
    remote.train_all(runner(args, again))
    assert again.requests == 0

    args.results.append(first_bundle_results(args, sample))
    counts = cli.collect(args, fake_renderer().decode)
    assert counts == {"runs_collected": 11, "runs_unfinished": 0}
    found = json.loads((args.private / "collected.json").read_text())
    scored, base = cli.add_answers(sample, om.all_runs(sample), found)
    place = scored.index.to_numpy(float)
    for column in ("outcome.25.0", "outcome.100.0", oe.BASE, oe.BASE_READER):
        assert np.array_equal(scored[column], place)  # each answer is back on its own row
    assert base["base_reader_usable_answers"] == 1.0


def test_a_restart_resumes_at_the_last_checkpoint(args, monkeypatch):
    monkeypatch.setattr(remote, "SAVE_EVERY", 2)
    monkeypatch.setattr(remote, "PATIENCE", 99)  # the stub's loss never improves
    service = FakeService()
    job = runner(args, service)
    run = next(r for r in job.bundle.manifest["runs"] if r["name"] == "fold0-p100-s0")
    steps = remote.step_count(len(job.bundle.part(run, "train")))
    assert steps > 8
    whole = job.train(run, service)
    saved = [r["step"] for r in remote.read_jsonl(job.log(run)) if "state" in r]
    assert service.steps == steps and whole in service.states
    job.log(run).unlink()

    broken = FakeService({service.requests - 4: ConnectionError()})
    with pytest.raises(ConnectionError):
        job.train(run, broken)
    before = broken.steps
    job.train(run, broken)
    assert len(broken.resumed) == 1 and broken.resumed[0] > 0
    assert before - broken.resumed[0] <= 3  # at most the steps since the last checkpoint
    assert [r["step"] for r in remote.read_jsonl(job.log(run)) if "state" in r] == saved


def test_a_lost_session_is_replaced_but_a_lasting_error_stops(args):
    lost = {n: error("NotFound", status_code=404) for n in (6, 7)}
    assert remote.train_all(runner(args, FakeService(lost)), sleep=lambda s: None) is None
    for path in args.results[0].iterdir():
        path.unlink()
    lasting = FakeService({n: error("NotFound", status_code=404) for n in range(1, 99)})
    assert remote.train_all(runner(args, lasting), sleep=lambda s: None) == "NotFound"
    assert lasting.requests == remote.MAX_LOST


def test_an_error_that_needs_a_person_stops_every_run(args):
    class BillingError(Exception):
        status_code = 402

    service = FakeService({1: BillingError("text of a pull request")})
    assert remote.train_all(runner(args, service)) == "BillingError"
    status = (args.results[0] / "status.json").read_text()
    assert "BillingError (stopped)" in status and "pull request" not in status


def test_collect_refuses_scores_of_other_rows(args):
    remote.train_all(runner(args, FakeService()))
    path = next(args.results[0].glob("scores-fold0-*"))
    path.write_text("".join(path.read_text().splitlines(keepends=True)[1:]))
    with pytest.raises(ValueError, match="exactly its own rows"):
        cli.collect(args, fake_renderer().decode)


def test_a_long_prompt_loses_its_end_and_keeps_the_question(monkeypatch):
    monkeypatch.setattr(cli, "PROMPT_TOKENS", 100)

    def ask(text):  # one token per character, then a question of three
        return remote.Prompt(np.array([*map(ord, text), 1, 2, 3]), 7, 8)

    def cap(text):
        tokens = cli.cap_prompt(text, ask, list, "".join).tokens.tolist()
        assert tokens[-3:] == [1, 2, 3]
        return "".join(map(chr, tokens[:-3]))

    assert cap("x" * 97) == "x" * 97
    long = cap("start" + "x" * 5000)
    assert long.startswith("start") and long.endswith(cli.CUT) and len(long) == 97


def test_smoke_scores_no_pull_request(args):
    seen = []

    class Service(FakeService):
        def logits(self, prompts, sampler=None):
            seen.extend(prompts)
            return super().logits(prompts, sampler)

    service = Service()
    result = remote.smoke(runner(args, service), steps=2)
    assert len(result["loss_by_step"]) == 2 and len(seen) == remote.SCORE_ROWS
    assert all(len(p.tokens) == 4000 for p in seen)  # made-up text and the question
    assert service.states == {} and service.most_clients == 1
    assert result["largest_difference_between_scorers"] == 0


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

        def sample(self, prompt, num_samples, sampling_params, target_prompt_logprobs):
            assert target_prompt_logprobs.data == [7, 8]  # the last row's only
            assert target_prompt_logprobs.shape == [prompt.length - 1, 2]
            assert target_prompt_logprobs.sparse_crow_indices == [0, 0, 2]
            fields = {"target_prompt_logprobs": pair(prompt.length)}
            return Future(type("Response", (), fields))

        def get_base_model(self):
            return self.model

    client, prompt = Client(), remote.Prompt(np.array([1, 2, 9], dtype=np.uint32), 7, 8)
    session = remote.TinkerSession(client)
    assert session.step([(prompt, 1, 0.5)], 1e-4)() == 2.0
    assert client.data[0].loss_fn_inputs["target_tokens"].to_numpy().tolist() == [2, 7]
    assert client.data[0].loss_fn_inputs["weights"].to_numpy().tolist() == [0.0, 0.5]
    assert session.logits([prompt]) == [2.0]

    class Service:
        def create_sampling_client(self, **source):
            assert source in ({"base_model": remote.MODEL}, {"model_path": "tinker://x"})
            return Future(client)

    backend = object.__new__(remote.TinkerBackend)
    backend._service, backend._samplers = Service(), {}
    client.model = "thinkingmachines/Inkling-2-Mini"
    with pytest.raises(remote.ModelError):
        backend.logits([prompt], "tinker://x")
    client.model = remote.MODEL
    assert backend.logits([prompt]) == backend.logits([prompt], "tinker://x") == [2.0]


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
