#!/usr/bin/env python3
# ruff: noqa: ANN101, T201 - self needs no annotation; a CLI prints
"""Train and score the HOK-3555 and HOK-3625 text models on Tinker, from a self-contained bundle.

``outcome_learning_curve.py bundle`` or ``outcome_scale.py bundle`` copies this file into a
folder with the data it needs. There it runs with Python 3.11 and ``requirements.txt`` alone::

  export TINKER_API_KEY=...
  python outcome_remote.py smoke     # about 10 minutes: speed, throttling, loss
  python outcome_remote.py train     # every run; run it again after any interruption
  cat results/status.json            # runs done, runs left, last error

The bundle holds token ids of redacted public-repo PR text, labels and weights. It has
no repo names and no PR numbers: a row's id is a salted hash, and the salt stays home.

Only the free model ID runs. The server's own name for the model is checked before any
text is sent. The free tier pauses for an hour or more at a time. That is waited out, and
a run that loses its session continues from its last checkpoint. Billing, model, cap and
unknown errors stop the run. Nothing written here holds PR text, and errors are recorded
by type only.

A bundle whose manifest sets ``keep_weights`` keeps each trained run's best weights: the
sampler and an export lose their expiry, the export is downloaded to ``results/weights``
with its checksums, and the kept sampler must score 10 rows again as it did. A run that
names a ``sampler`` trains nothing and scores its rows with those kept weights.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import sys
import threading
import time
import urllib.request
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import numpy as np

KEY_VARIABLE = "TINKER_API_KEY"
MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"
# USD per million tokens: (train or forward, prefill). Only the free ID is listed, so no
# other can run. tinker-docs.thinkingmachines.ai, 2026-12-03.
PRICES = {MODEL: (0.0, 0.0)}
HARD_CAP_USD = 300.0

LORA_RANK = 32
BATCH = 32
LEARNING_RATE = 2e-4  # falls linearly to 0 over the run's most steps
MAX_PASSES = 1  # no example is trained on more often than this
CHECKS = 4  # validation checks, evenly spaced over a run's most steps
PATIENCE = 2  # checks in a row without a better loss before training stops
SAVE_EVERY = 25  # steps between checkpoints: about what one unthrottled window allows
SCORE_ROWS = 8 * BATCH  # scored at once, as overlapping requests of BATCH rows
IN_FLIGHT = 2  # steps submitted ahead, so that none misses a server clock cycle
STATE_TTL = 7 * 24 * 3600
MAX_WAIT = 1800.0
MAX_LOST = 3  # errors in a row, without progress, that a lost session may explain
KEEP_CHECK_ROWS = 10  # rows the kept sampler scores again
KEEP_TOLERANCE = 0.05  # the most a kept sampler's log-odds may move on those rows


class ModelError(Exception):
    """The server would use another model than the free one."""


class SpendCapError(Exception):
    """The next request would pass the spend cap."""


class StoppedError(Exception):
    """Another run hit an error that stops everything."""


class WeightsError(Exception):
    """Kept weights are missing, unreadable or score differently. A person must look."""


# --------------------------------------------------------------------------- files


def append_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    """Append records to an owner-only file and flush them to disk."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)
        f.flush()
        os.fsync(f.fileno())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Return a file's records, without a line that a crash cut short."""
    records = []
    if path.exists():
        with open(path) as f:
            for line in f:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return records


class Ledger:
    """The list price of every request, written down before it is sent."""

    def __init__(self, path: Path, cap_usd: float = HARD_CAP_USD) -> None:
        self.path = path
        self.cap = min(float(cap_usd), HARD_CAP_USD)

    @property
    def spent(self) -> float:
        return sum(r["usd"] for r in read_jsonl(self.path))

    def charge(self, model: str, *, train: int = 0, prefill: int = 0) -> None:
        """Record a request about to be sent. Raises, recording nothing, past the cap."""
        if model not in PRICES:
            raise ModelError(f"{model} is not the free model")
        usd = (train * PRICES[model][0] + prefill * PRICES[model][1]) / 1e6
        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.spent + usd > self.cap:
                raise SpendCapError("the spend cap is reached")
            record = {"train": train, "prefill": prefill, "usd": usd, "at": time.time()}
            append_jsonl(self.path, [record])


# --------------------------------------------------------------------------- the bundle


class Prompt(NamedTuple):
    """Token ids. The last one holds the answer's place; ``yes`` or ``no`` can fill it."""

    tokens: np.ndarray
    yes: int
    no: int


def save_tokens(folder: Path, name: str, prompts: Sequence[np.ndarray]) -> None:
    """Write token lists as one array, with the start they all share stored once."""
    shared = prompts[0]
    for p in prompts:
        n = min(len(shared), len(p))
        differ = np.flatnonzero(shared[:n] != p[:n])
        shared = shared[: differ[0] if len(differ) else n]
    bodies = [p[len(shared) :] for p in prompts]
    np.save(folder / f"{name}.tokens.npy", np.concatenate(bodies).astype(np.uint32))
    np.save(folder / f"{name}.starts.npy", np.cumsum([0, *map(len, bodies)]))
    np.save(folder / f"{name}.shared.npy", shared.astype(np.uint32))


class Bundle:
    """The folder's data. Tokens stay on disk until a batch needs them."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.manifest = json.loads((folder / "manifest.json").read_text())
        self.ids = np.load(folder / "ids.npy")
        self.labels = np.load(folder / "labels.npy")
        self.weights = np.load(folder / "weights.npy")
        self.indices = np.load(folder / "indices.npy", mmap_mode="r")
        self._tokens = np.load(folder / "question.tokens.npy", mmap_mode="r")
        self._starts = np.load(folder / "question.starts.npy")
        self._shared = np.load(folder / "question.shared.npy")

    def part(self, run: Mapping[str, Any], name: str) -> np.ndarray:
        """Return the rows a run trains on, validates on or scores."""
        start, end = run[name]
        return np.array(self.indices[start:end])

    def prompt(self, row: int) -> Prompt:
        body = self._tokens[self._starts[row] : self._starts[row + 1]]
        tokens = np.concatenate([self._shared, body])
        return Prompt(tokens, self.manifest["yes"], self.manifest["no"])


# --------------------------------------------------------------------------- the service


class Session(Protocol):
    """A model being trained."""

    def step(self, batch: Sequence[tuple[Prompt, int, float]], lr: float) -> Callable[[], float]:
        """Submit one optimizer step. The returned call waits and gives the summed loss."""

    def logits(self, prompts: Sequence[Prompt]) -> list[float]:
        """Return log P(yes) - log P(no) for each prompt."""

    def save(self, name: str) -> str:
        """Save weights and optimizer state, and return where."""

    def save_sampler(self, name: str) -> str:
        """Save weights to score with, and return where."""

    def save_external(self, name: str) -> str:
        """Save the weights in a downloadable format, and return where."""


class Backend(Protocol):
    """The training service."""

    def start(self, seed: int) -> Session: ...

    def resume(self, state: str) -> Session: ...

    def delete(self, state: str) -> None: ...

    def keep(self, path: str) -> None:
        """Remove a checkpoint's expiry."""

    def download(self, path: str, folder: Path) -> dict[str, str]:
        """Download an export into ``folder``. Returns each file's SHA-256 by relative path."""

    def logits(self, prompts: Sequence[Prompt], sampler: str | None = None) -> list[float]: ...

    def close(self) -> None: ...


def training_arrays(
    prompt: Prompt, label: int, weight: float
) -> tuple[list[int], np.ndarray, np.ndarray]:
    """Return input tokens, next-token targets and loss weights. Only the answer counts."""
    targets = prompt.tokens[1:].astype(np.int64)
    targets[-1] = prompt.yes if label else prompt.no
    weights = np.zeros(len(targets), dtype=np.float32)
    weights[-1] = weight
    return prompt.tokens[:-1].tolist(), targets, weights


class TinkerSession:
    """One Tinker LoRA training client."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def step(self, batch: Sequence[tuple[Prompt, int, float]], lr: float) -> Callable[[], float]:
        import tinker

        data = []
        for prompt, label, weight in batch:
            inputs, targets, weights = training_arrays(prompt, label, weight)
            data.append(
                tinker.Datum(
                    model_input=tinker.ModelInput.from_ints(inputs),
                    loss_fn_inputs={"target_tokens": targets, "weights": weights},
                )
            )
        # Both are submitted before either is awaited, so they share a server clock cycle.
        loss = self._client.forward_backward(data, loss_fn="cross_entropy")
        update = self._client.optim_step(tinker.AdamParams(learning_rate=lr))

        def wait() -> float:
            value = float(loss.result().metrics["loss:sum"])
            update.result()
            return value

        return wait

    def logits(self, prompts: Sequence[Prompt]) -> list[float]:
        import tinker

        data = []
        for p in prompts:
            # Two candidate tokens per position; only the last position's are read.
            targets = np.zeros((len(p.tokens) - 1, 2), dtype=np.int64)
            targets[-1] = (p.yes, p.no)
            weights = np.zeros(targets.shape, dtype=np.float32)
            weights[-1] = 1.0
            data.append(
                tinker.Datum(
                    model_input=tinker.ModelInput.from_ints(p.tokens[:-1].tolist()),
                    loss_fn_inputs={"target_tokens": targets, "weights": weights},
                )
            )
        # All are submitted before any is awaited: one at a time is about 6 times slower.
        asked = [
            self._client.forward(data[i : i + BATCH], loss_fn="cross_entropy")
            for i in range(0, len(data), BATCH)
        ]
        outputs = [o for future in asked for o in future.result().loss_fn_outputs]
        found = [np.asarray(o["logprobs"].to_numpy())[-1] for o in outputs]
        return [float(yes - no) for yes, no in found]

    def save(self, name: str) -> str:
        return self._client.save_state(name, ttl_seconds=STATE_TTL, overwrite=True).result().path

    def save_sampler(self, name: str) -> str:
        return self._client.save_weights_for_sampler(name, ttl_seconds=STATE_TTL).result().path

    def save_external(self, name: str) -> str:
        return self._client.save_weights_external(name, ttl_seconds=STATE_TTL).result().path


class TinkerBackend:
    """One session on Tinker's free model. The key comes from ``TINKER_API_KEY`` only.

    Closing it frees its training clients, of which the service allows a limited number.
    """

    def __init__(self) -> None:
        if not os.environ.get(KEY_VARIABLE):
            raise ValueError(f"Set {KEY_VARIABLE}")
        import tinker

        self._key = os.environ[KEY_VARIABLE]
        self._service = tinker.ServiceClient(api_key=self._key)
        self._samplers: dict[str | None, Any] = {}

    def _session(self, client: Any) -> TinkerSession:
        check_model(client.get_info().model_data.model_name)
        return TinkerSession(client)

    def start(self, seed: int) -> TinkerSession:
        return self._session(
            self._service.create_lora_training_client(
                base_model=MODEL, rank=LORA_RANK, seed=seed
            ).result()
        )

    def resume(self, state: str) -> TinkerSession:
        return self._session(
            self._service.create_training_client_from_state_with_optimizer(state).result()
        )

    def _rest(self) -> Any:
        import tinker

        return tinker.RestClient(api_key=self._key)

    def delete(self, state: str) -> None:
        self._rest().delete_checkpoint_from_tinker_path(state).result()

    def keep(self, path: str) -> None:
        self._rest().set_checkpoint_ttl_from_tinker_path(path, None).result()

    def download(self, path: str, folder: Path) -> dict[str, str]:
        urls = self._rest().get_external_weights_urls(path).result().urls
        return download_files(urls, folder)

    def close(self) -> None:
        self._service.close("success").result(timeout=60)

    def logits(self, prompts: Sequence[Prompt], sampler: str | None = None) -> list[float]:
        """Score prompts with saved weights, or with the model as published."""
        import tinker

        if sampler not in self._samplers:
            source = {"base_model": MODEL} if sampler is None else {"model_path": sampler}
            client = self._service.create_sampling_client(**source).result()
            check_model(client.get_base_model())
            self._samplers[sampler] = client

        def answer_tokens(prompt: Prompt) -> Any:
            # Row i scores prompt position i + 1. Only the last row is stored.
            rows = len(prompt.tokens) - 1
            return tinker.TensorData(
                data=[prompt.yes, prompt.no],
                dtype="int64",
                shape=[rows, 2],
                sparse_crow_indices=[0] * rows + [2],
                sparse_col_indices=[0, 1],
            )

        asked = [
            self._samplers[sampler].sample(
                prompt=tinker.ModelInput.from_ints(p.tokens.tolist()),
                num_samples=1,
                sampling_params=tinker.SamplingParams(max_tokens=1, temperature=0.0),
                target_prompt_logprobs=answer_tokens(p),
            )
            for p in prompts
        ]
        # The tensor comes back sparse or dense; its last two values are the last row's.
        pairs = [future.result().target_prompt_logprobs.data[-2:] for future in asked]
        return [float(yes - no) for yes, no in pairs]


def check_model(served: str) -> None:
    """Refuse any model but the free one, by the server's own name for it."""
    if served != MODEL:
        raise ModelError(f"asked for {MODEL}; the server reports {served}")


def count_pauses() -> dict[str, int]:
    """Count the queue states the server reports, such as ``paused_rate_limit``.

    The SDK retries throttled requests itself and logs only long pauses, so this listens
    where the SDK does. That is internal to tinker (checked on 0.41.0 and 0.43.0): if it
    moves, counts stay empty.
    """
    counts: dict[str, int] = {}
    try:
        from tinker.lib.queue_state_logger import QueueStateLogger

        original = QueueStateLogger.on_queue_state_change
    except (ImportError, AttributeError):
        return counts

    def listen(self: Any, queue_state: Any, queue_state_reason: str | None) -> None:
        name = str(getattr(queue_state, "value", queue_state))
        counts[name] = counts.get(name, 0) + 1
        original(self, queue_state, queue_state_reason)

    QueueStateLogger.on_queue_state_change = listen
    return counts


def http_status(error: BaseException | None) -> int | None:
    """Return an error's HTTP status. The SDK hides some behind a ValueError's cause."""
    while error is not None:
        status = getattr(error, "status_code", None)
        if status is not None:
            return int(status)
        error = error.__cause__
    return None


def is_transient(error: Exception) -> bool:
    """Return whether the same run may succeed later, however often that takes.

    After 120 minutes without progress the SDK gives up on a request with an
    APIConnectionError; a request that expired meanwhile is a RetryableException (410).
    """
    status = http_status(error)
    if status is not None and status > 0:
        return status in (408, 409, 410, 429) or status >= 500
    if type(error).__name__ == "RequestFailedError":
        return str(getattr(error, "category", "")).lower() != "user"
    names = {c.__name__ for c in type(error).__mro__}
    return bool(
        names & {"APIConnectionError", "ConnectionError", "TimeoutError", "RetryableException"}
    )


def may_be_lost_session(error: Exception) -> bool:
    """Return whether the server may have dropped the session, which a new one would cure."""
    return http_status(error) in (400, 404) or type(error).__name__ == "RequestFailedError"


# --------------------------------------------------------------------------- one run


def step_count(rows: int) -> int:
    """Return the most optimizer steps a run on ``rows`` rows may take."""
    return math.ceil(rows * MAX_PASSES / BATCH)


def validation_loss(logits: Sequence[float], labels: np.ndarray, weights: np.ndarray) -> float:
    """Weighted cross-entropy of yes against no."""
    sign = np.where(labels == 1, 1.0, -1.0)
    return float(np.average(np.logaddexp(0, -sign * np.asarray(logits)), weights=weights))


class Runner:
    """Runs one training or base-model run at a time, resumably."""

    def __init__(
        self, connect: Callable[[], Backend], bundle: Bundle, ledger: Ledger, out: Path
    ) -> None:
        self.connect, self.bundle, self.ledger, self.out = connect, bundle, ledger, out
        self.stop = threading.Event()
        out.mkdir(exist_ok=True, mode=0o700)

    def log(self, run: Mapping[str, Any]) -> Path:
        return self.out / f"log-{run['name']}.jsonl"

    def done(self, run: Mapping[str, Any]) -> bool:
        return any("done" in r for r in read_jsonl(self.log(run)))

    def execute(self, run: Mapping[str, Any]) -> None:
        """Do what is left of a run."""
        if self.done(run):
            return
        started = time.monotonic()
        best = run.get("sampler")  # kept weights from an earlier bundle: nothing to train
        trains = best is None and run["stage"] != "base"
        if trains:
            # Its session ends before the scoring starts, so a run never holds two clients.
            with self._session() as backend:
                best = self.train(run, backend)
        with self._session() as backend:
            self._score(run, lambda prompts: backend.logits(prompts, best))
            kept: set[str] = set()
            if trains and self.bundle.manifest.get("keep_weights"):
                kept = self._keep(run, backend, best)
            seconds = round(time.monotonic() - started)
            append_jsonl(self.log(run), [{"done": True, "seconds": seconds}])
            for path in set(self._saved(run)) - kept:
                quietly(backend.delete, path)

    @contextlib.contextmanager
    def _session(self) -> Iterator[Backend]:
        backend = self.connect()
        try:
            yield backend
        finally:
            quietly(backend.close)

    def _saved(self, run: Mapping[str, Any]) -> list[str]:
        """Return the checkpoints a run still needs: its last state and its best weights."""
        records = read_jsonl(self.log(run))
        kept = {k: r[k] for r in records for k in ("state", "sampler", "external") if k in r}
        return list(kept.values())

    def _keep(self, run: Mapping[str, Any], backend: Backend, sampler: str) -> set[str]:
        """Keep a run's best weights, download their export and check both. Returns the paths.

        Done once: a retry after a recorded ``kept`` finds it and does nothing again.
        """
        records = read_jsonl(self.log(run))
        done = [r["kept"] for r in records if "kept" in r]
        if done:
            return {done[-1]["sampler"], done[-1]["external"]}
        external = [r["external"] for r in records if "external" in r][-1]
        for path in (sampler, external):
            backend.keep(path)
        folder = self.out / "weights" / run["name"]
        try:
            files = backend.download(external, folder)
        except OSError as error:  # a dropped download: retried later, with fresh URLs
            raise ConnectionError(type(error).__name__) from error
        check_weights(folder, files)
        scores = {
            r["id"]: r["answer"] for r in read_jsonl(self.out / f"scores-{run['name']}.jsonl")
        }
        rows = self.bundle.part(run, "score")[:KEEP_CHECK_ROWS]
        prompts = [self.bundle.prompt(i) for i in rows]
        again = self._ask(lambda p: backend.logits(p, sampler), prompts, train=False)
        before = [scores[str(self.bundle.ids[i])] for i in rows]
        moved = float(np.max(np.abs(np.subtract(again, before)))) if len(rows) else 0.0
        if moved > KEEP_TOLERANCE:
            raise WeightsError(f"the kept sampler's log-odds moved by {moved:.3f}")
        record = {"sampler": sampler, "external": external, "files": files, "moved": moved}
        append_jsonl(self.log(run), [{"kept": record}])
        return {sampler, external}

    def progress(self, run: Mapping[str, Any]) -> int:
        """Return a number that grows with every checkpoint and every scored batch."""
        scores = self.out / f"scores-{run['name']}.jsonl"
        return sum("state" in r for r in read_jsonl(self.log(run))) + len(read_jsonl(scores))

    def _ask(self, call: Callable, prompts: list[Prompt], *, train: bool) -> list[Any]:
        if self.stop.is_set():
            raise StoppedError
        size = sum(len(p.tokens) for p in prompts)
        self.ledger.charge(MODEL, **{"train" if train else "prefill": size})
        return call(prompts)

    def _score(self, run: Mapping[str, Any], call: Callable) -> None:
        out = self.out / f"scores-{run['name']}.jsonl"
        done = {r["id"] for r in read_jsonl(out)}
        todo = [i for i in self.bundle.part(run, "score") if str(self.bundle.ids[i]) not in done]
        for start in range(0, len(todo), SCORE_ROWS):
            rows = todo[start : start + SCORE_ROWS]
            prompts = [self.bundle.prompt(i) for i in rows]
            answers = self._ask(call, prompts, train=False)
            ids = [str(self.bundle.ids[i]) for i in rows]
            records = [{"id": i, "answer": a} for i, a in zip(ids, answers, strict=True)]
            append_jsonl(out, records)

    def train(self, run: Mapping[str, Any], backend: Backend) -> str:
        """Train until validation stops improving. Returns the weights with the best loss."""
        rows, held = self.bundle.part(run, "train"), self.bundle.part(run, "validate")
        labels = self.bundle.labels
        weights = self.bundle.weights / self.bundle.weights[rows].mean()
        steps = step_count(len(rows))
        order = np.concatenate(
            [np.random.default_rng([run["seed"], i]).permutation(rows) for i in range(MAX_PASSES)]
        )
        checks = {max(1, round(steps * (i + 1) / CHECKS)) for i in range(CHECKS)}
        past = [r for r in read_jsonl(self.log(run)) if "state" in r]
        losses = [r["validation"] for r in past if "validation" in r]
        step = past[-1]["step"] if past else 0
        session = None
        waiting: deque[tuple[int, float, Callable[[], float]]] = deque()

        def collect() -> None:
            number, weight, wait = waiting.popleft()
            append_jsonl(self.log(run), [{"trained": number, "loss": wait() / weight}])

        while step < steps and not stops_early(losses):
            if self.stop.is_set():
                raise StoppedError
            if session is None:
                session = backend.resume(past[-1]["state"]) if past else backend.start(run["seed"])
            part = order[step * BATCH : (step + 1) * BATCH]
            batch = [(self.bundle.prompt(i), int(labels[i]), float(weights[i])) for i in part]
            self.ledger.charge(MODEL, train=sum(len(p.tokens) for p, _, _ in batch))
            lr = LEARNING_RATE * (1 - step / steps)
            waiting.append((step, sum(w for _, _, w in batch), session.step(batch, lr)))
            step += 1
            save = step in checks or step % SAVE_EVERY == 0
            while waiting and (save or len(waiting) >= IN_FLIGHT):
                collect()
            if not save:
                continue
            record: dict[str, Any] = {"step": step}
            if step in checks:
                loss = self._validate(session, held, weights)
                record["validation"] = loss
                if not losses or loss < min(losses):
                    record.update(self._save_best(session, step))
                losses.append(loss)
            record["state"] = session.save(f"step-{step}")
            replaced = set(self._saved(run))
            append_jsonl(self.log(run), [record])
            past.append(record)
            for path in replaced - set(self._saved(run)):
                quietly(backend.delete, path)
        return [r["sampler"] for r in past if "sampler" in r][-1]

    def _save_best(self, session: Session, step: int) -> dict[str, str]:
        """Save the best weights so far: to score with, and as an export if they are kept."""
        saved = {"sampler": session.save_sampler(f"best-{step}")}
        if self.bundle.manifest.get("keep_weights"):
            saved["external"] = session.save_external(f"best-{step}")
        return saved

    def _validate(self, session: Session, held: np.ndarray, weights: np.ndarray) -> float:
        logits: list[float] = []
        for start in range(0, len(held), SCORE_ROWS):
            prompts = [self.bundle.prompt(i) for i in held[start : start + SCORE_ROWS]]
            logits += self._ask(session.logits, prompts, train=True)
        return validation_loss(logits, self.bundle.labels[held], weights[held])


def download_files(urls: Mapping[str, str], folder: Path) -> dict[str, str]:
    """Download signed URLs into an owner-only folder. Returns each file's SHA-256."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    found = {}
    for name, url in sorted(urls.items()):
        target = (folder / name).resolve()
        if folder.resolve() not in target.parents:
            raise WeightsError("an export file would land outside its folder")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        digest = hashlib.sha256()
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        # A signed https URL from the service.
        with urllib.request.urlopen(url, timeout=300) as response, os.fdopen(fd, "wb") as f:  # noqa: S310
            for block in iter(lambda: response.read(1 << 20), b""):
                digest.update(block)
                f.write(block)
        found[name] = digest.hexdigest()
    return found


def check_weights(folder: Path, files: Mapping[str, str]) -> None:
    """Raise unless the export has a readable safetensors file and every checksum matches."""
    readable = 0
    for name, expected in files.items():
        path = folder / name
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise WeightsError("a downloaded weights file does not match its checksum")
        if name.endswith(".safetensors"):
            with open(path, "rb") as f:
                size = int.from_bytes(f.read(8), "little")
                if size > path.stat().st_size - 8:
                    raise WeightsError("a safetensors header is longer than its file")
                try:
                    header = json.loads(f.read(size))
                except (json.JSONDecodeError, UnicodeDecodeError) as error:
                    raise WeightsError("a safetensors header does not parse") from error
            readable += any(k != "__metadata__" for k in header)
    if not readable:
        raise WeightsError("the export holds no readable safetensors tensors")


def quietly(clean_up: Callable, *args: Any) -> None:
    """Clean up without losing a finished run to it: what is left behind expires anyway."""
    try:
        clean_up(*args)
    except Exception as error:  # noqa: BLE001
        print(f"{clean_up.__name__} failed: {type(error).__name__}", file=sys.stderr)


def stops_early(losses: Sequence[float]) -> bool:
    """Return whether the last checks all failed to beat the best loss before them."""
    if len(losses) <= PATIENCE:
        return False
    return min(losses[-PATIENCE:]) >= min(losses[:-PATIENCE])


# --------------------------------------------------------------------------- all runs


def write_status(out: Path, runs: Sequence[Any], done: int, error: str | None) -> None:
    """Replace the one-line status file."""
    status = {
        "runs_done": done,
        "runs_left": len(runs) - done,
        "last_error": error,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    partial = out / "status.partial"
    partial.write_text(json.dumps(status) + "\n")
    partial.replace(out / "status.json")


def train_all(
    runner: Runner, *, workers: int = 1, sleep: Callable[[float], Any] = time.sleep
) -> str | None:
    """Do every run in the manifest's order. Returns the error type that stopped it, or None."""
    runs = runner.bundle.manifest["runs"]
    lock = threading.Lock()
    last: list[str | None] = [None]
    fatal: list[str] = []

    def status(error: str | None = None) -> None:
        with lock:
            last[0] = error or last[0]
            write_status(runner.out, runs, sum(runner.done(r) for r in runs), last[0])

    def work(run: Mapping[str, Any]) -> None:
        failures = lost = 0
        before = runner.progress(run)
        while not runner.stop.is_set():
            try:
                runner.execute(run)
                status()
                return
            except StoppedError:
                return
            except Exception as error:  # noqa: BLE001 - sorted into retry or stop
                name = type(error).__name__
                now = runner.progress(run)
                if now > before:
                    failures = lost = 0
                before = now
                if not is_transient(error):
                    lost += 1 if may_be_lost_session(error) else MAX_LOST
                if lost >= MAX_LOST:
                    fatal.append(name)
                    runner.stop.set()
                    status(f"{name} (stopped)")
                    return
                status(name)
                sleep(min(60.0 * 2**failures, MAX_WAIT))
                failures += 1

    status()
    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(work, runs))
    return fatal[0] if fatal else None


def smoke(runner: Runner, steps: int = 8) -> dict[str, Any]:
    """Time a few training steps, and scoring on made-up prompts. No PR is scored.

    The training client and the sampling client should agree on the made-up prompts.
    That checks the two ways of scoring against each other.
    """
    bundle = runner.bundle
    run = next(r for r in bundle.manifest["runs"] if r["stage"] != "base")
    rows = bundle.part(run, "train")[: steps * BATCH]
    rng = np.random.default_rng(0)
    question = np.array(bundle.manifest["empty_question"])
    yes, no = bundle.manifest["yes"], bundle.manifest["no"]
    length = bundle.manifest.get("prompt_tokens", 4000) - len(question)
    made_up = [
        Prompt(np.concatenate([rng.integers(1000, 150_000, length), question]), yes, no)
        for _ in range(SCORE_ROWS)
    ]
    size = sum(len(p.tokens) for p in made_up)

    def timed(call: Callable[[], Any]) -> tuple[Any, float]:
        started = time.monotonic()
        value = call()
        return value, max(time.monotonic() - started, 1e-9)

    keeps = bool(bundle.manifest.get("keep_weights"))
    pauses = count_pauses()
    tokens = 0
    losses = []
    with runner._session() as backend:
        session = backend.start(0)
        started = time.monotonic()
        for step in range(len(rows) // BATCH):
            part = rows[step * BATCH : (step + 1) * BATCH]
            batch = [(bundle.prompt(i), int(bundle.labels[i]), 1.0) for i in part]
            count = sum(len(p.tokens) for p, _, _ in batch)
            runner.ledger.charge(MODEL, train=count)
            tokens += count
            losses.append(round(session.step(batch, LEARNING_RATE)() / BATCH, 4))
        train_rate = tokens / max(time.monotonic() - started, 1e-9)
        by_trainer, forward = timed(lambda: runner._ask(session.logits, made_up, train=True))
        state, sampler = session.save("smoke"), session.save_sampler("smoke")
        external = session.save_external("smoke") if keeps else None
    with runner._session() as backend:
        by_sampler, sampled = timed(
            lambda: runner._ask(lambda p: backend.logits(p, sampler), made_up, train=False)
        )
        backend.resume(state)
        export: dict[str, Any] = {}
        if external is not None:
            # The calls a kept run makes, on made-up weights that are deleted afterwards.
            backend.keep(sampler)
            folder = runner.out / "weights" / "smoke"
            files = backend.download(external, folder)
            check_weights(folder, files)
            size = sum((folder / name).stat().st_size for name in files)
            export = {"files": len(files), "megabytes": round(size / 1e6)}
            for name in files:
                (folder / name).unlink()
        for path in (state, sampler, external):
            if path is not None:
                quietly(backend.delete, path)
    difference = float(np.abs(np.subtract(by_trainer, by_sampler)).max())
    rates = {"train": train_rate, "validate": size / forward, "score": size / sampled}
    return {
        "tokens_per_second": {k: round(v) for k, v in rates.items()},
        "largest_difference_between_scorers": round(difference, 3),
        "loss_by_step": losses,
        "queue_states": dict(pauses),
        "kept_weights_export": export,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI. Returns 2 when an error that needs a person stopped it."""
    p = argparse.ArgumentParser(description="Train and score the outcome models on Tinker.")
    p.add_argument("command", choices=("smoke", "train"))
    p.add_argument("--workers", type=int, default=1, help="runs at once; the docs give no limit")
    args = p.parse_args(argv)
    if not os.environ.get(KEY_VARIABLE):
        p.error(f"set {KEY_VARIABLE}")
    folder = Path(__file__).resolve().parent
    out = folder / "results"
    ledger = Ledger(folder / "results" / "spend.jsonl")
    runner = Runner(TinkerBackend, Bundle(folder), ledger, out)
    if args.command == "smoke":
        print(json.dumps(smoke(runner), indent=2))
        return 0
    stopped = train_all(runner, workers=args.workers)
    print((out / "status.json").read_text().strip())
    return 2 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
