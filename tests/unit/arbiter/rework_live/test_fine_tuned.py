"""The fine-tuned model on Tinker: prompt, seeds, manifest, scoring and the daily watch."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from src.arbiter.rework_live import features as rf
from src.arbiter.rework_live import fine_tuned as ft
from src.arbiter.rework_live import scorer, watch
from src.arbiter.rework_live.github import ResolvedPr

VERSION = "rework-risk/0.3.0"
PROMPT = ft.Prompt(np.arange(10, dtype=np.uint32), 1, 2)


class CharTokenizer:
    """One token a character. Special tokens sit above every character."""

    special = ["message_system", "message_user", "message_model", "content_text", "end_message"]

    def encode_special(self, name):
        return 0x110000 + self.special.index(name)

    def encode_ordinary(self, text):
        return [ord(c) for c in text]

    def decode(self, tokens):
        return "".join(chr(t) for t in tokens)


def done(value):
    future = Future()
    if isinstance(value, Exception):
        future.set_exception(value)
    else:
        future.set_result(value)
    return future


def answer(log_odds):
    return SimpleNamespace(target_prompt_logprobs=SimpleNamespace(data=[log_odds - 1.0, -1.0]))


class Client:
    def __init__(self, *results, holder=None):
        self.results, self.calls, self.holder = list(results), 0, holder

    def sample(self, **kwargs):
        self.calls += 1
        result = self.results[min(self.calls, len(self.results)) - 1]
        return result if isinstance(result, Future) else done(result)


class HttpError(Exception):
    def __init__(self, status):
        super().__init__("secret detail")
        self.status_code = status


@pytest.fixture(autouse=True)
def no_sdk(monkeypatch):
    monkeypatch.setattr(ft, "_request", lambda prompt: {"prompt": prompt})


def seeds(clients, **kwargs):
    connects = []

    def connect(base_model, samplers, timeout):
        connects.append(samplers)
        return clients

    made = ft.TinkerSeeds("base", ["s0", "s1", "s2"], connect=connect, poll=0.01, **kwargs)
    return made, connects


def model(clients, **kwargs):
    return ft.FineTunedModel(
        version=VERSION,
        threshold=0.0416,
        training_repositories=frozenset(),
        file_sha256="f" * 64,
        prompts=ft.PromptBuilder(CharTokenizer()),
        seeds=seeds(clients, **kwargs)[0],
    )


# --------------------------------------------------------------------------- the prompt


def state(diff="+x", title="T"):
    return {"change": {"title": title, "description": "D", "files": [], "diff": diff}}


def test_the_real_tokenizer_gives_the_training_prompt():
    pytest.importorskip("tml_renderers")
    ft.PromptBuilder.load()  # raises if one token differs from the Tinker Cookbook's


def test_a_prompt_that_differs_from_training_refuses_to_load(monkeypatch):
    pytest.importorskip("tml_renderers")
    monkeypatch.setattr(ft, "_SYSTEM", ft._SYSTEM + " ")
    with pytest.raises(ValueError, match="trained on"):
        ft.PromptBuilder.load()


def test_a_long_change_is_cut_and_keeps_the_question():
    builder = ft.PromptBuilder(CharTokenizer())
    short, cut = builder.build_and_tell(state(), limit=5_000)
    assert not cut
    long, cut = builder.build_and_tell(state("+y\n" * 5_000), limit=5_000)
    assert cut and len(long.tokens) <= 5_000
    text = "".join(chr(t) for t in long.tokens if t < 0x110000)
    assert ft.CUT in text and "explicitly repair something it broke?" in text
    assert long.tokens[-1] == short.tokens[-1] == ord("?")
    assert (long.yes, long.no) == (ord("A"), ord("B"))


# --------------------------------------------------------------------------- the seeds


def test_the_probability_is_the_mean_of_the_seeds_log_odds():
    reading = model([Client(answer(x)) for x in (-4.0, -3.0, -2.0)]).read(PROMPT)
    assert reading.log_odds == pytest.approx((-4.0, -3.0, -2.0))
    assert reading.probability == pytest.approx(1 / (1 + np.exp(3.0)))
    assert reading.cost_usd == pytest.approx(10 * 3 * 0.15 / 1e6)


@pytest.mark.parametrize(
    "missing",
    [
        SimpleNamespace(target_prompt_logprobs=None),
        SimpleNamespace(target_prompt_logprobs=SimpleNamespace(data=[None, -1.0])),
        answer(float("nan")),
    ],
)
def test_two_seeds_are_never_averaged(missing):
    with pytest.raises(ft.ScoreError) as caught:
        model([Client(answer(-3)), Client(missing), Client(answer(-3))]).read(PROMPT)
    assert caught.value.code == "incomplete_reading" and caught.value.retryable


def test_fewer_samplers_than_seeds_is_refused():
    with pytest.raises(ft.ScoreError, match="incomplete_reading"):
        model([Client(answer(-3)), Client(answer(-3))]).read(PROMPT)


def test_a_timeout_can_be_retried(caplog):
    with pytest.raises(ft.ScoreError) as caught:
        model([Client(Future())] * 3, timeout=0.05).read(PROMPT)
    assert caught.value.code == "provider_timeout" and caught.value.retryable
    assert ft.ALERT not in caplog.text


def test_a_billing_pause_inside_the_sdk_alerts_without_waiting_it_out(caplog):
    paused = Client(Future(), holder=SimpleNamespace(_first_billing_exception_time=1.0))
    with pytest.raises(ft.ScoreError) as caught:
        model([paused] * 3, timeout=60).read(PROMPT)
    assert caught.value.code == "provider_unavailable" and caught.value.retryable
    assert f"{ft.ALERT} tinker_billing" in caplog.text


def test_the_sdk_still_has_the_field_the_billing_check_reads():
    holder = pytest.importorskip("tinker.lib.internal_client_holder")
    source = open(holder.__file__).read()
    assert "self._first_billing_exception_time: float | None = None" in source


@pytest.mark.parametrize(
    ("error", "what"),
    [
        (HttpError(402), "tinker_billing"),
        (HttpError(401), "tinker_auth"),
        (ModuleNotFoundError("No module", name="pyqwest"), "tinker_client"),
        (HttpError(500), None),
    ],
)
def test_provider_errors_alert_when_someone_must_act(error, what, caplog):
    with pytest.raises(ft.ScoreError) as caught:
        model([Client(error)] * 3).read(PROMPT)
    assert caught.value.code == "provider_unavailable" and caught.value.retryable
    assert (f"{ft.ALERT} {what}" in caplog.text) if what else (ft.ALERT not in caplog.text)
    assert "secret detail" not in caplog.text


def test_it_connects_once_and_again_after_a_failure():
    flaky = Client(HttpError(500), answer(-3))
    made, connects = seeds([flaky, Client(answer(-3)), Client(answer(-3))])
    with pytest.raises(ft.ScoreError):
        made.log_odds(PROMPT)
    made.log_odds(PROMPT)
    made.log_odds(PROMPT)
    assert len(connects) == 2


# --------------------------------------------------------------------------- the manifest

MANIFEST = {
    "format": ft.MANIFEST_FORMAT,
    "model_version": VERSION,
    "base_model": "base",
    "samplers": {"0": "a", "1": "b", "2": "c"},
    "threshold": 0.0416,
    "training_repositories": [scorer.repo_digest("octo/hello")],
}


@pytest.fixture()
def configured(monkeypatch, tmp_path):
    """Point the loader at a file, as the two environment variables do."""
    monkeypatch.setattr(ft.PromptBuilder, "load", lambda: ft.PromptBuilder(CharTokenizer()))

    def configure(name, text):
        path = tmp_path / name
        path.write_text(text)
        monkeypatch.setattr(scorer, "_loaded", None)
        monkeypatch.setenv(scorer.MODEL_PATH_VARIABLE, str(path))
        monkeypatch.delenv(scorer.MODEL_SHA256_VARIABLE, raising=False)
        return scorer.load_live_model()

    return configure


def test_the_configured_file_chooses_the_model_both_ways(configured, monkeypatch):
    new = configured("model.json", json.dumps(MANIFEST))
    assert isinstance(new, ft.FineTunedModel)
    assert (new.version, new.threshold) == (VERSION, 0.0416)

    artifact = {
        "provenance": {
            "model_version": "rework-risk/0.2.0",
            "threshold": {"probability": 0.0508},
        },
        "training_repositories": (),
    }
    monkeypatch.setattr("src.arbiter.rework_model.load_model", lambda path: artifact)
    old = configured("model.joblib", "fitted")
    assert isinstance(old, scorer.LiveModel)
    assert (old.version, old.threshold) == ("rework-risk/0.2.0", 0.0508)


@pytest.mark.parametrize(
    "change",
    [{"samplers": {"0": "a", "1": "b"}}, {"threshold": 0}, {"format": "other"}],
)
def test_a_bad_manifest_serves_nothing(configured, change, caplog):
    with pytest.raises(ft.ScoreError, match="model_unavailable"):
        configured("model.json", json.dumps({**MANIFEST, **change}))
    assert ft.ALERT in caplog.text


# --------------------------------------------------------------------------- scoring a PR


def git(cwd, *args):
    done_ = subprocess.run(  # noqa: S603 - fixed git argv
        ["git", "-c", "user.name=a", "-c", "user.email=a@b.c", *args],  # noqa: S607
        cwd=cwd, check=True, capture_output=True, text=True,
    )  # fmt: skip
    return done_.stdout.strip()


class Clones:
    """A local repository in place of a GitHub clone."""

    def __init__(self, path, tip, head, base):
        self.path, self.refs, self.base = path, {"heads": tip, "pull": head}, base

    @contextmanager
    def locked(self, repo):
        yield self.path / ".git"

    def refresh(self, *args):
        pass

    def prefetch_diff(self, *args):
        pass

    def rev(self, git_dir, ref):
        return self.refs[ref.split("/")[1]]

    def merge_base(self, git_dir, left, right):
        return self.base

    def index(self, *args):
        raise AssertionError("the fine-tuned model needs no history index")


@pytest.fixture()
def pr(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "a.py").write_text("one\n")
    git(tmp_path, "add", "."), git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("two\n")
    git(tmp_path, "commit", "-qam", "head")
    head = git(tmp_path, "rev-parse", "HEAD")
    resolved = ResolvedPr(
        repo="octo/hello", pr_number=5, head_sha=head, state="OPEN", is_draft=False,
        created_at="2026-01-01T00:00:00Z", base_ref="main", default_branch="main",
        default_branch_sha=base, author_login="dev", author_type="User", disk_usage_kb=1,
    )  # fmt: skip
    evidence = rf.PrEvidence(
        pr_number=5, created_at="2026-01-01T00:00:00Z", merged_at=None,
        title="Private words", body="More private words", head_ref="x",
    )  # fmt: skip
    return resolved, evidence, Clones(tmp_path, base, head, base)


AS_OF = datetime(2026, 12, 17, tzinfo=timezone.utc)


def score(pr, log_odds):
    resolved, evidence, clones = pr
    served = model([Client(answer(log_odds))] * 3)
    return scorer.score_revision(resolved, evidence, as_of=AS_OF, clones=clones, model=served)


@pytest.mark.parametrize(("log_odds", "band"), [(-3.0, "top_decile"), (-4.0, "below_top_decile")])
def test_scores_a_pr_without_flags_or_text(pr, log_odds, band, caplog):
    caplog.set_level(logging.DEBUG)
    scored = score(pr, log_odds)
    result = scored.result
    assert scored.billable and result["model_version"] == VERSION
    assert result["probability"] == pytest.approx(1 / (1 + np.exp(-log_odds)))
    assert (result["risk_band"], result["flagged"]) == (band, None)
    assert "reader_answer_obtained" not in result
    assert "rivate words" not in json.dumps(result) + caplog.text


def test_an_empty_diff_abstains_without_asking_the_model(pr):
    resolved, evidence, clones = pr
    clones.base = resolved.head_sha
    scored = score((resolved, evidence, clones), -3.0)
    assert not scored.billable and scored.provider_cost_usd == 0
    assert scored.result["abstention_reason"] == "empty_diff"


def test_a_moved_head_is_refused(pr):
    pr[2].refs["pull"] = "0" * 40
    with pytest.raises(ft.ScoreError, match="head_moved"):
        score(pr, -3.0)


# --------------------------------------------------------------------------- the watch


def run_watch(monkeypatch, served, then, *, sha=None):
    async def prompt(*args):
        return PROMPT

    monkeypatch.setattr(watch, "watched_prompt", prompt)
    item = {"prompt_sha256": sha or ft.prompt_sha256(PROMPT), "log_odds": then}
    watch_set = {"model_version": VERSION, "items": [item] * 2}
    return asyncio.run(watch.run_watch(served, None, None, watch_set))


def test_the_watch_is_quiet_when_scores_hold(monkeypatch, caplog):
    summary = run_watch(monkeypatch, model([Client(answer(-3))] * 3), [-3, -3, -3])
    assert summary["compared"] == 2 and summary["moved"] == 0
    assert ft.ALERT not in caplog.text


@pytest.mark.parametrize(
    ("served", "then", "sha", "what"),
    [
        (answer(-3), [-3, -3, -3.1], None, "score_change"),  # one seed is enough
        (answer(-3), [-3, -3, -3], "0" * 64, "prompt_change"),
        (HttpError(500), [-3, -3, -3], None, "watch_incomplete"),
    ],
)
def test_the_watch_alerts(monkeypatch, caplog, served, then, sha, what):
    run_watch(monkeypatch, model([Client(served)] * 3), then, sha=sha)
    assert f"{ft.ALERT} {what}" in caplog.text


def test_the_committed_watch_set_covers_long_prompts():
    found = json.loads(watch.WATCH_SET.read_text())
    assert found["model_version"] == VERSION
    assert sum(i["prompt_tokens"] > 8_200 for i in found["items"]) >= 3
    assert all(len(i["log_odds"]) == len(ft.SEEDS) for i in found["items"])
