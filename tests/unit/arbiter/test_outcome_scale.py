"""Tests for the 200-repo outcome-model run (HOK-3625)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os

import numpy as np
import pandas as pd
import pytest

from scripts.arbiter import outcome_learning_curve as lc
from scripts.arbiter import outcome_scale as cli
from src.arbiter import outcome_eval as oe
from src.arbiter import outcome_model as om
from src.arbiter import outcome_remote as remote
from src.arbiter import outcome_scale as osc
from src.arbiter import outcome_scale_eval as ose
from tests.unit.arbiter.test_outcome_learning_curve import (
    FakeService,
    FakeSession,
    error,
    fake_renderer,
    make_rows,
)


@pytest.fixture
def sources(monkeypatch) -> osc.Sources:
    """24 snapshot training repos, 6 held-out repos, and two pooled sources.

    The development source shares two repos with the snapshot; for one of them it holds
    older PRs too.
    """
    monkeypatch.setattr(osc, "VALIDATION_POSITIVES", (1, 1000))
    monkeypatch.setattr(osc, "SEEDS", (0, 1))
    train = make_rows([f"snap/r{i}" for i in range(24)], n=100)
    held = make_rows([f"held/r{i}" for i in range(6)], n=300)
    dev = make_rows(["snap/r0", "snap/r1", "dev/a", "dev/b"], n=150)
    extra = make_rows([f"sealed/r{i}" for i in range(3)], n=100)
    return osc.Sources(train, held, {"dev": dev, "slice": extra})


@pytest.fixture
def rows(sources) -> pd.DataFrame:
    return osc.assemble(sources)


# ------------------------------------------------------------------ data


def test_a_held_out_repo_in_any_training_source_is_refused(sources):
    dev = sources.pooled["dev"]
    leaked = pd.concat([dev, sources.held[sources.held["repo"] == "held/r0"]])
    with pytest.raises(ValueError, match="held-out repo"):
        osc.assemble(osc.Sources(sources.train, sources.held, {"dev": leaked}))


def test_a_pr_in_the_snapshot_and_a_pooled_source_is_kept_once_as_the_snapshot_s(rows, sources):
    keys = rows[osc.KEY].apply(tuple, axis=1)
    assert not keys.duplicated().any()
    shared = rows[rows["repo"] == "snap/r0"]
    assert set(shared.loc[shared["pr_number"] < 100, "role"]) == {osc.TRAIN}
    # The development source's older PRs of that repo, numbered past the snapshot's, stay.
    assert set(shared.loc[shared["pr_number"] >= 100, "role"]) == {osc.POOLED}


def test_held_out_rows_keep_more_negatives_and_every_weight_matches_the_population(rows, sources):
    held = rows[rows["role"] == osc.EVAL]
    train = rows[rows["role"] == osc.TRAIN]
    assert (held["label"] == 0).mean() > (train["label"] == 0).mean()
    # The 10% held-out sample holds the rows a 2.5% sample would.
    small = osc.sample(sources.held, osc.TRAIN_NEGATIVES)
    assert set(small[osc.KEY].apply(tuple, axis=1)) <= set(held[osc.KEY].apply(tuple, axis=1))
    for part, population in ((held, sources.held), (train, sources.train)):
        total = part.groupby(["repo", "label"])["weight"].sum()
        # A small repo can draw no negative at 2.5%; every drawn group stands for its population.
        expected = population.groupby(["repo", "label"]).size().loc[total.index]
        assert np.allclose(total, expected)
    assert len(held.groupby(["repo", "label"])) == 12


def test_the_snapshot_must_be_the_handed_over_file(tmp_path):
    frame = make_rows(["snap/r0"], n=20)
    frame.to_parquet(tmp_path / "train.parquet")
    digest = hashlib.sha256((tmp_path / "train.parquet").read_bytes()).hexdigest()
    view = {"file": "train.parquet", "sha256": digest, "rows": 20, "positive": 2}
    handoff = {"snapshot_id": osc.SNAPSHOT_ID, "views": {osc.TRAIN_VIEW: view}}
    (tmp_path / "handoff.json").write_text(json.dumps(handoff))
    assert len(osc.snapshot_view(tmp_path, osc.TRAIN_VIEW)) == 20
    view["sha256"] = "0" * 64
    (tmp_path / "handoff.json").write_text(json.dumps(handoff))
    with pytest.raises(ValueError, match="not the file"):
        osc.snapshot_view(tmp_path, osc.TRAIN_VIEW)


# ------------------------------------------------------------------ design


def test_no_run_trains_on_held_out_rows_or_on_its_validation_repo(rows):
    repo, role = rows["repo"].to_numpy(), rows["role"].to_numpy()
    for run in osc.all_runs(rows):
        assert set(role[run.score]) == {osc.EVAL}
        if run.stage == "base":
            continue
        trained = set(repo[run.train])
        held = set(repo[run.validate])
        assert len(held) == 1 and not trained & held
        assert osc.EVAL not in set(role[run.train])


def test_sizes_nest_and_the_pooled_model_adds_the_pooled_sources(rows):
    runs = {r.name: r for r in osc.all_runs(rows)}
    role = rows["role"].to_numpy()
    for seed in osc.SEEDS:
        parts = [set(runs[f"p{p:03d}-s{seed}"].train) for p in osc.PERCENTS]
        assert parts[0] < parts[1] < parts[2]
        pooled = set(runs[f"pooled-s{seed}"].train)
        assert parts[2] < pooled
        assert set(role[list(pooled - parts[2])]) == {osc.POOLED}
        repos = [rows["repo"].iloc[list(p)].nunique() for p in parts]
        assert repos == [23 * p // 100 for p in osc.PERCENTS]


def test_runs_go_base_first_then_seed_by_seed(rows):
    names = [r.name for r in osc.all_runs(rows)]
    assert names == [
        "base",
        *(f"{n}-s{s}" for s in osc.SEEDS for n in ("p025", "p050", "p100", "pooled")),
    ]


def test_only_repos_with_ten_positives_count(rows, monkeypatch):
    assert len(osc.counted_repos(rows)) == 6  # 30 positives each
    monkeypatch.setattr(osc, "MIN_POSITIVES", 31)
    assert osc.counted_repos(rows) == []


def test_counts_name_no_repo(rows):
    text = json.dumps(osc.counts(rows, osc.all_runs(rows)))
    assert "snap/" not in text and "held/" not in text and "dev/" not in text


def test_a_long_prompt_is_cut_at_the_limit_it_is_given():
    def ask(text):
        return remote.Prompt(np.array([*map(ord, text), 1, 2, 3]), 7, 8)

    prompt = lc.cap_prompt("x" * 500, ask, list, "".join, limit=200)
    assert len(prompt.tokens) <= 200 and prompt.tokens[-3:].tolist() == [1, 2, 3]
    assert len(lc.cap_prompt("x" * 500, ask, list, "".join, limit=1000).tokens) == 503


# ------------------------------------------------------------------ keeping the weights


def safetensors(tensors: int = 1) -> bytes:
    header = {f"w{i}": {"dtype": "F32", "shape": [1], "data_offsets": [4 * i, 4 * i + 4]}
              for i in range(tensors)}  # fmt: skip
    raw = json.dumps(header).encode()
    return len(raw).to_bytes(8, "little") + raw + b"\0" * 4 * tensors


class KeepingSession(FakeSession):
    def save_external(self, name):
        path = self.save(f"external-{name}")
        self.service.exports.add(path)
        return path


class KeepingService(FakeService):
    """Adds what keeping weights needs: an export, its download and removing an expiry."""

    def __init__(self, errors=None, content: bytes | None = None, drift: float = 0.0):
        super().__init__(errors)
        self.exports: set[str] = set()
        self.kept: set[str] = set()
        self.content = safetensors() if content is None else content
        self.drift = drift
        self.downloads = 0

    def start(self, seed, at=0):
        self.training_clients += 1
        self.most_clients = max(self.most_clients, self.training_clients)
        return KeepingSession(self, at)

    def keep(self, path):
        assert path in self.states
        self.kept.add(path)

    def download(self, path, folder):
        assert path in self.exports
        self.downloads += 1
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "adapter.safetensors").write_bytes(self.content)
        return {"adapter.safetensors": hashlib.sha256(self.content).hexdigest()}

    def logits(self, prompts, sampler=None):
        answers = super().logits(prompts, sampler)
        if self.downloads:  # scoring after the download: the kept sampler again
            answers = [a + self.drift for a in answers]
        return answers


@pytest.fixture
def bundle_args(rows, tmp_path, monkeypatch) -> argparse.Namespace:
    keys = zip(rows["repo"], rows["pr_number"], strict=True)
    states = [(k, {"n": i}) for i, k in enumerate(keys)]
    monkeypatch.setattr(cli, "load_rows", lambda args: rows)
    monkeypatch.setattr(om, "states", lambda cache: iter(states))
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    args = argparse.Namespace(private=om.private_dir(tmp_path / "private"))
    cli.bundle(args, fake_renderer())
    args.results = [args.private / cli.BUNDLE / "results"]
    return args


def runner(args, service) -> remote.Runner:
    out = args.results[0]
    out.mkdir(exist_ok=True)
    folder = args.private / cli.BUNDLE
    return remote.Runner(
        lambda: service, remote.Bundle(folder), remote.Ledger(out / "spend.jsonl"), out
    )


def test_the_bundle_keeps_weights_and_names_no_repo(bundle_args, rows):
    folder = bundle_args.private / cli.BUNDLE
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["keep_weights"] is True and manifest["prompt_tokens"] == osc.PROMPT_TOKENS
    for path in folder.iterdir():
        content = path.read_bytes()
        assert b"snap/" not in content and b"held/" not in content and b"dev/" not in content


def test_each_trained_run_keeps_and_downloads_its_best_weights(bundle_args, rows):
    service = KeepingService({5: error("Throttled", status_code=429)})
    job = runner(bundle_args, service)
    assert remote.train_all(job, sleep=lambda s: None) is None
    trained = [r for r in job.bundle.manifest["runs"] if r["stage"] != "base"]
    kept = {}
    for run in trained:
        record = [r["kept"] for r in remote.read_jsonl(job.log(run)) if "kept" in r]
        assert len(record) == 1 and record[0]["moved"] == 0.0
        kept[run["name"]] = record[0]
        weights = bundle_args.results[0] / "weights" / run["name"] / "adapter.safetensors"
        assert weights.exists()
    # Only the kept sampler and export of each trained run remain; every state is gone.
    remaining = set(service.states)
    assert remaining == service.kept
    assert remaining == {p for k in kept.values() for p in (k["sampler"], k["external"])}

    found = cli.collect(bundle_args)
    assert found == {"runs_collected": len(trained) + 1, "runs_unfinished": 0}
    collected = json.loads((bundle_args.private / "collected.json").read_text())
    held = cli.scored_rows(rows, collected)
    place = held.index.to_numpy(float)
    for column in (ose.trained(25, 0), ose.pooled(1), ose.BASE):
        assert np.array_equal(held[column], place)  # each answer is back on its own row


def test_weights_that_score_differently_stop_the_run(bundle_args):
    service = KeepingService(drift=0.5)
    assert remote.train_all(runner(bundle_args, service), sleep=lambda s: None) == "WeightsError"


def test_an_unreadable_export_stops_the_run(bundle_args):
    service = KeepingService(content=b"not weights")
    assert remote.train_all(runner(bundle_args, service), sleep=lambda s: None) == "WeightsError"


def test_a_checksum_mismatch_is_caught(tmp_path):
    (tmp_path / "a.safetensors").write_bytes(safetensors())
    remote.check_weights(tmp_path, {"a.safetensors": hashlib.sha256(safetensors()).hexdigest()})
    with pytest.raises(remote.WeightsError, match="checksum"):
        remote.check_weights(tmp_path, {"a.safetensors": "0" * 64})


def test_a_kept_sampler_scores_new_rows_without_training(bundle_args):
    service = KeepingService()
    job = runner(bundle_args, service)
    run = dict(next(r for r in job.bundle.manifest["runs"] if r["name"] == "p100-s0"))
    sampler = "tinker://kept/sampler"
    service.states[sampler] = 0
    run.update(name="rescore-p100-s0", sampler=sampler)
    job.execute(run)
    assert service.steps == 0 and sampler in service.states  # nothing trained, nothing deleted
    scores = remote.read_jsonl(bundle_args.results[0] / "scores-rescore-p100-s0.jsonl")
    assert len(scores) == len(job.bundle.part(run, "score"))


# ------------------------------------------------------------------ the report


def made_up_scores(gain: float, seeds=(0, 1, 2)) -> pd.DataFrame:
    """Scores whose top decile catches more positives as the data size grows."""
    rng = np.random.default_rng(1)
    frames = []
    for r in range(12):
        n = 400
        label = (rng.random(n) < 0.1).astype(int)
        frame = pd.DataFrame({"repo": f"held/r{r}", "label": label, "weight": 1.0})

        def noise(n: int = n) -> np.ndarray:
            return rng.normal(size=n)

        for s in seeds:
            for p, strength in ((25, 1.0), (50, 1.0 + gain / 2), (100, 1.0 + gain)):
                frame[ose.trained(p, s)] = strength * label + noise()
            frame[ose.pooled(s)] = (1.5 + gain) * label + noise()
        frame[ose.BASE] = noise()
        frame[ose.CLASSICAL] = 0.5 * label + noise()
        frame[ose.FRONTIER] = 3.0 * label + noise()
        frame[ose.STACKED_V2] = 3.0 * label + noise()
        frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def test_report_finds_a_rising_curve_and_a_gap_and_names_no_repo():
    scores = made_up_scores(gain=2.0)
    others = [ose.CLASSICAL, ose.FRONTIER, ose.STACKED_V2]
    result = ose.report(scores, others, repos_trained={25: 43, 50: 87, 100: 175}, resamples=300)
    assert result["outcome"] == "RISING"
    assert result["attributed_to_outcome_training"]
    assert result["frontier_minus"]["trained_100"]["verdict"] in ("BEHIND", "UNCLEAR")
    assert result["pooled"]["minus_trained_100"]["points"] > 0
    assert "held/" not in json.dumps(result)


def test_reach_rule():
    assert ose.reach([-0.05, 0.02]) == "REACHES"
    assert ose.reach([0.01, 0.08]) == "BEHIND"
    assert ose.reach([-0.02, 0.06]) == "UNCLEAR"


def test_the_stack_is_fitted_without_the_repo_it_scores():
    scores = made_up_scores(gain=1.0)
    scores[ose.CLASSICAL] = scores["label"] + np.random.default_rng(2).normal(size=len(scores))
    answers = np.column_stack([scores[ose.FRONTIER].to_numpy(), np.zeros(len(scores))])
    known = np.ones(len(scores), dtype=bool)
    first = ose.stack_leave_one_repo_out(scores, answers, known)
    changed = scores.copy()
    changed.loc[changed["repo"] == "held/r0", "label"] = 0  # only that repo's own labels move
    second = ose.stack_leave_one_repo_out(changed, answers, known)
    mine = (scores["repo"] == "held/r0").to_numpy()
    assert np.allclose(first[mine], second[mine])
    assert not np.allclose(first[~mine], second[~mine])


def test_capture_of_the_report_is_the_shared_metric():
    scores = made_up_scores(gain=1.0)
    repos = oe.repo_scores(scores, [ose.FRONTIER])
    direct = np.mean([r.capture(ose.FRONTIER) for r in repos])
    result = ose.report(
        scores,
        [ose.CLASSICAL, ose.FRONTIER, ose.STACKED_V2],
        repos_trained={25: 43, 50: 87, 100: 175},
        resamples=50,
    )
    assert result["existing_models"][ose.FRONTIER]["points"] == pytest.approx(direct)


def test_the_calls_that_keep_weights_exist_in_the_pinned_sdk():
    """Runs where ``tinker`` is installed: the methods and arguments the runner uses."""
    import inspect

    tinker = pytest.importorskip("tinker")
    calls = [
        (tinker.TrainingClient.save_weights_external, ("self", "best-4"), {"ttl_seconds": 1}),
        (tinker.TrainingClient.save_weights_for_sampler, ("self", "best-4"), {"ttl_seconds": 1}),
        (tinker.RestClient.set_checkpoint_ttl_from_tinker_path, ("self", "tinker://x", None), {}),
        (tinker.RestClient.get_external_weights_urls, ("self", "tinker://x"), {}),
        (tinker.RestClient.delete_checkpoint_from_tinker_path, ("self", "tinker://x"), {}),
    ]
    for method, args, kwargs in calls:
        inspect.signature(method).bind(*args, **kwargs)
    assert "urls" in tinker.types.ExternalWeightsUrlsResponse.model_fields
