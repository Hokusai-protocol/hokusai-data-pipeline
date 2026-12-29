# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""Score one open public PR at a pinned head with the configured Rework Risk model.

The file at ``REWORK_RISK_MODEL_S3_URI`` chooses the model. A ``.json`` manifest is the
fine-tuned model on Tinker (``fine_tuned``, HOK-3719). A ``.joblib`` artifact is the fitted
``rework-risk/0.2.0``, kept for rollback.

Both fetch the default branch, the PR's base branch and the PR head into the warm clone.
The head must still be the one resolved, or the score is refused as ``head_moved``. The diff
runs from the merge base with the PR's base branch to the head, which is what a squash merge
lands.

The fine-tuned model reads the title, description and diff, and nothing else.

``rework-risk/0.2.0`` takes these steps, all on the pinned head:

1. Compute the 28 ``rr-merge-features`` columns as of the moment the head was
   resolved (``as_of``). History counts the default branch at ``as_of``.
2. Ask the frozen reader (``llm_arm``) about the same state the batch scorer
   builds, and combine both in the fitted model.

Its open-PR features differ from training in one known way: training reads a
PR at its merge, so review and age columns describe a finished review, while
here they describe the review so far. HOK-2824 calibrates live scores.

Returns only allowlisted metadata and the score. No PR text leaves this module.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.arbiter import jev_state as js
from src.arbiter import llm_arm
from src.arbiter import rework_risk_v2_arm as v2
from src.arbiter.baselines import _numeric
from src.arbiter.rework_live import features as rf
from src.arbiter.rework_live import fine_tuned as ft
from src.arbiter.rework_live.clones import CloneCache, CloneError
from src.arbiter.rework_live.fine_tuned import FineTunedModel, ScoreError
from src.arbiter.rework_live.github import ResolvedPr

logger = logging.getLogger(__name__)

MODEL_ID = "rework-risk"
MODEL_PATH_VARIABLE = "REWORK_RISK_MODEL_PATH"
MODEL_SHA256_VARIABLE = "REWORK_RISK_MODEL_SHA256"
MODEL_S3_VARIABLE = "REWORK_RISK_MODEL_S3_URI"
DOWNLOAD_ROOT = Path("/tmp/rework-risk")  # noqa: S108 - fetched again on start
READER_TIMEOUT_SECONDS = float(os.getenv("REWORK_RISK_READER_TIMEOUT_SECONDS", "240"))
HORIZON_DAYS = 30
OUTCOME = "corrective_rework"


@dataclass
class LiveModel:
    """The fitted ``rework-risk/0.2.0`` artifact and the hash of the file it came from."""

    artifact: dict[str, Any]
    file_sha256: str

    @property
    def version(self) -> str:
        return self.artifact["provenance"]["model_version"]

    @property
    def threshold(self) -> float:
        return float(self.artifact["provenance"]["threshold"]["probability"])

    @property
    def training_repositories(self) -> Any:
        return self.artifact["training_repositories"]


ServedModel = LiveModel | FineTunedModel
_loaded: ServedModel | None = None
_load_lock = threading.Lock()


def load_live_model(path: str | None = None) -> ServedModel:
    """Load the configured model once. Its hash must match ``REWORK_RISK_MODEL_SHA256``."""
    with _load_lock:
        return _load(path)


def _load(path: str | None) -> ServedModel:
    global _loaded
    if _loaded is not None and path is None:
        return _loaded
    from src.arbiter.rework_model import file_sha256, load_model

    location = path or os.getenv(MODEL_PATH_VARIABLE) or _download()
    if not location or not Path(location).is_file():
        raise ScoreError("model_unavailable", retryable=False)
    digest = file_sha256(Path(location))
    expected = os.getenv(MODEL_SHA256_VARIABLE)
    if expected and expected != digest:
        raise ScoreError("model_unavailable", retryable=False)
    model: ServedModel
    if Path(location).suffix == ".json":
        try:
            model = ft.load_manifest(Path(location), digest)
        except Exception as error:  # noqa: BLE001 - a bad manifest or tokenizer serves nothing
            ft.alert("model_unavailable", type(error).__name__)
            raise ScoreError("model_unavailable", retryable=True) from error
    else:
        model = LiveModel(artifact=load_model(Path(location)), file_sha256=digest)
    if path is None:
        _loaded = model
    return model


def _download() -> str | None:
    """Fetch the artifact named by ``REWORK_RISK_MODEL_S3_URI`` once per process."""
    uri = os.getenv(MODEL_S3_VARIABLE)
    if not uri or not uri.startswith("s3://"):
        return None
    bucket, _, key = uri.removeprefix("s3://").partition("/")
    target = DOWNLOAD_ROOT / Path(key).name
    if target.is_file():
        return str(target)
    import boto3

    DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    partial = target.with_name(f"{target.name}.partial")
    boto3.client("s3").download_file(bucket, key, str(partial))
    partial.replace(target)
    return str(target)


def repo_digest(repo: str) -> str:
    """Return the digest training records repositories by."""
    from src.arbiter.rework_model import repo_digest as digest

    return digest(repo)


@dataclass
class LiveScore:
    """One scored revision. ``result`` is what callers see and what is stored."""

    result: dict[str, Any]
    billable: bool
    provider_cost_usd: float = 0.0
    timings_ms: dict[str, int] = field(default_factory=dict)


def _iso(stamp: datetime) -> str:
    if stamp.tzinfo is None:  # a database without time zones returns UTC as naive
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{stamp.microsecond // 1000:03d}Z"
    )


def _base_result(resolved: ResolvedPr, model: ServedModel, as_of: str) -> dict[str, Any]:
    return {
        "repo": resolved.repo,
        "pr_number": resolved.pr_number,
        "head_sha": resolved.head_sha,
        "as_of": as_of,
        "model_id": MODEL_ID,
        "model_version": model.version,
        "model_file_sha256": model.file_sha256,
        "outcome": OUTCOME,
        "horizon_days": HORIZON_DAYS,
        "threshold": model.threshold,
        "in_training_set": repo_digest(resolved.repo) in model.training_repositories,
    }


def abstained(
    resolved: ResolvedPr, model: ServedModel, as_of: str, reason: str, **extra: Any
) -> LiveScore:
    """Return an unbillable result that says why the revision was not scored."""
    return LiveScore(
        result={
            **_base_result(resolved, model, as_of),
            **extra,
            "score_status": "abstained",
            "abstention_reason": reason,
            "probability": None,
            "risk_band": None,
        },
        billable=False,
    )


def _read_reader(state: dict[str, Any], client_factory: Any) -> tuple[dict | None, float]:
    """Return the reader's answers, or None for a refusal or invalid answer.

    Transient provider errors raise, so the job can be retried.
    """
    client = client_factory()
    try:
        response = client.ask(state)
    except llm_arm.LlmError as error:
        if error.transient:
            raise ScoreError("reader_unavailable", retryable=True) from None
        return None, 0.0
    cost = llm_arm.cost_usd(response["usage"])
    if response["stop_reason"] != "end_turn" or response["text"] is None:
        return None, cost
    try:
        import json

        raw = json.loads(response["text"])
        llm_arm.scores(raw)
    except (ValueError, llm_arm.AnswerError):
        return None, cost
    return raw, cost


def _fetch(resolved: ResolvedPr, clones: CloneCache, git_dir: Path) -> tuple[str, str | None]:
    """Fetch the revision. Return the default branch's tip and the merge base, if there is one."""
    try:
        clones.refresh(
            resolved.repo,
            git_dir,
            (resolved.default_branch, resolved.base_ref),
            resolved.pr_number,
        )
        head = clones.rev(git_dir, f"refs/pull/{resolved.pr_number}/head")
        tip = clones.rev(git_dir, f"refs/heads/{resolved.default_branch}")
        target = clones.rev(git_dir, f"refs/heads/{resolved.base_ref}")
    except CloneError as error:
        raise ScoreError(error.code, retryable=error.retryable) from None
    if head != resolved.head_sha:
        raise ScoreError("head_moved", retryable=True)
    # Not the default branch: a PR into an integration branch would then also
    # carry everything on that branch that the default branch doesn't have yet.
    base = clones.merge_base(git_dir, target, head)
    if base is not None:
        clones.prefetch_diff(git_dir, base, head)
    return tip, base


def change_state(
    repo: str,
    evidence: rf.PrEvidence,
    as_of: str,
    git_dir: Path,
    base: str,
    head: str,
    *,
    private: bool,
) -> js.BuiltState | None:
    """Return the text the model reads, redacted, or None for an empty diff."""
    try:
        files, patches = js.read_diff(git_dir, base, head)
    except js.StateUnavailableError:
        raise ScoreError("diff_unavailable", retryable=True) from None
    if not files:
        return None
    return js.build_state(
        repo=repo,
        title=rf.title_at(evidence, as_of),
        body=rf.body_at(evidence, as_of),
        files=files,
        patches=patches,
        private=private,
    )


def _score_fine_tuned(
    resolved: ResolvedPr,
    evidence: rf.PrEvidence,
    stamp: str,
    clones: CloneCache,
    model: FineTunedModel,
) -> LiveScore:
    timings: dict[str, int] = {}
    started = time.perf_counter()

    def lap(name: str) -> None:
        timings[name] = int((time.perf_counter() - started) * 1000) - sum(timings.values())

    with clones.locked(resolved.repo) as git_dir:
        tip, base = _fetch(resolved, clones, git_dir)
        if base is None:
            return abstained(resolved, model, stamp, "no_merge_base")
        lap("fetch_ms")
        built = change_state(
            resolved.repo,
            evidence,
            stamp,
            git_dir,
            base,
            resolved.head_sha,
            private=resolved.is_private,
        )
    if built is None:
        return abstained(resolved, model, stamp, "empty_diff", base_sha=base)
    prompt, text_cut = model.prompts.build_and_tell(built.state)
    lap("prompt_ms")
    reading = model.read(prompt)
    lap("model_ms")
    timings["total_ms"] = sum(timings.values())
    above = reading.probability >= model.threshold
    return LiveScore(
        result={
            **_base_result(resolved, model, stamp),
            "base_sha": base,
            "default_branch_sha": tip,
            "score_status": "scored",
            "abstention_reason": None,
            "probability": reading.probability,
            "risk_band": "top_decile" if above else "below_top_decile",
            # Advisory flags stay off until HOK-3702 tests the model on newer PRs.
            "flagged": None,
            "diff_truncated": bool(built.meta["diff_truncated"]) or text_cut,
            "prompt_sha256": reading.prompt_sha256,
        },
        billable=True,
        provider_cost_usd=reading.cost_usd,
        timings_ms=timings,
    )


def score_revision(
    resolved: ResolvedPr,
    evidence: rf.PrEvidence,
    *,
    as_of: datetime,
    clones: CloneCache,
    model: ServedModel | None = None,
    reader_factory: Any = None,
) -> LiveScore:
    """Blocking: run in a worker thread."""
    model = model or load_live_model()
    if isinstance(model, FineTunedModel):
        return _score_fine_tuned(resolved, evidence, _iso(as_of), clones, model)
    reader_factory = reader_factory or (
        lambda: llm_arm.LlmClient(max_retries=1, timeout=READER_TIMEOUT_SECONDS)
    )
    stamp = _iso(as_of)
    timings: dict[str, int] = {}
    started = time.perf_counter()

    with clones.locked(resolved.repo) as git_dir:
        tip, base = _fetch(resolved, clones, git_dir)
        if base is None:
            return abstained(resolved, model, stamp, "no_merge_base")
        head = resolved.head_sha
        timings["fetch_ms"] = int((time.perf_counter() - started) * 1000)

        index = clones.index(resolved.repo, git_dir, tip)
        timings["index_ms"] = int((time.perf_counter() - started) * 1000) - timings["fetch_ms"]
        git = rf.git_columns(
            index=index,
            git_dir=git_dir,
            base_sha=base,
            head_sha=head,
            as_of=stamp,
            emails=rf.author_emails(resolved.author_login, evidence),
            history_base_sha=tip,
            lazy_fetch=True,
        )
        if not git:
            raise ScoreError("diff_unavailable", retryable=True)
        if git["feature.shape.files_touched"] == 0:
            return abstained(resolved, model, stamp, "empty_diff", base_sha=base)
        features = rf.extract_features(
            identity=rf.PrIdentity(
                pr_number=resolved.pr_number,
                author_login=resolved.author_login,
                author_type=resolved.author_type,
                # An open PR is one change, landed as a squash would land it.
                member_commits=1,
                batched=False,
            ),
            evidence=evidence,
            as_of=stamp,
            git=git,
        )
        try:
            files, patches = js.read_diff(git_dir, base, head)
        except js.StateUnavailableError:
            raise ScoreError("diff_unavailable", retryable=True) from None
    built = js.build_state(
        repo=resolved.repo,
        title=rf.title_at(evidence, stamp),
        body=rf.body_at(evidence, stamp),
        files=files,
        patches=patches,
        private=resolved.is_private,
    )
    timings["features_ms"] = int((time.perf_counter() - started) * 1000) - sum(timings.values())

    reading_started = time.perf_counter()
    answers, cost = _read_reader(built.state, reader_factory)
    timings["reader_ms"] = int((time.perf_counter() - reading_started) * 1000)

    fitted = model.artifact["fitted"]
    row = pd.DataFrame([{c: features.get(c) for c in fitted.columns}])
    numeric = _numeric(row[list(fitted.columns)], model.artifact["categories"]).to_numpy()
    readings = np.full((1, len(v2.LLM_COLUMNS)), np.nan)
    known = np.zeros(1, dtype=bool)
    if answers is not None:
        found = v2.llm_features(answers)
        readings[0] = [found[c] for c in v2.LLM_COLUMNS]
        known[0] = True
    from threadpoolctl import threadpool_limits

    with threadpool_limits(limits=1):
        probability = float(1 / (1 + np.exp(-fitted.log_odds(numeric, readings, known)[0])))
    timings["total_ms"] = int((time.perf_counter() - started) * 1000)
    flagged = probability >= model.threshold
    return LiveScore(
        result={
            **_base_result(resolved, model, stamp),
            "base_sha": base,
            "default_branch_sha": tip,
            "score_status": "scored",
            "abstention_reason": None,
            "probability": probability,
            "risk_band": "top_decile" if flagged else "below_top_decile",
            "flagged": flagged,
            "reader_answer_obtained": answers is not None,
            "diff_truncated": bool(built.meta["diff_truncated"]),
            "features_sha256": hashlib.sha256(repr(sorted(features.items())).encode()).hexdigest(),
        },
        billable=True,
        provider_cost_usd=cost,
        timings_ms=timings,
    )
