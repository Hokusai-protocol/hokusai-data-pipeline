# ruff: noqa: ANN101 - self needs no annotation
"""Training and scoring the HOK-3555 text model on Thinking Machines' Tinker service.

Sends redacted merge-time text of public-repo PRs to Thinking Machines, the one
provider the owner approved for it (2026-12-03).

Two guards sit in front of every request:

* **Model.** Only the free model ID runs. A paid ID needs ``allow_paid``, which needs
  the owner's yes. The server's own name for the model is checked too, so that a
  checkpoint cannot resume, or be scored, on a paid model.
* **Spend.** :class:`Ledger` writes the list price of a request down before it is sent
  and refuses one that would pass the cap. A failed request stays counted.

The answer format is the Tinker Cookbook's decision recipe: one token answers yes or
no, training puts all loss on it, and the score is the probability of "yes".

``tinker`` and ``tinker_cookbook`` are imported only when a client is made. Nothing
here logs text; run records hold losses, counts and checkpoint paths.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import pandas as pd

from src.arbiter import outcome_model as om

KEY_VARIABLE = "TINKER_API_KEY"
FREE_MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"
# USD per million tokens: (train, prefill, sample). tinker-docs.thinkingmachines.ai, 2026-12-03.
PRICES: dict[str, tuple[float, float, float]] = {
    FREE_MODEL: (0.0, 0.0, 0.0),
    "thinkingmachines/Inkling-2-Mini": (0.75, 0.15, 0.50),
    "thinkingmachines/Inkling-2-Mini:peft:262144": (1.50, 0.15, 0.50),
}
PAID_MODEL = "thinkingmachines/Inkling-2-Mini"  # what the paid projection is priced at
# The owner's limit for the whole experiment. A caller may lower it, never raise it.
HARD_CAP_USD = 300.0
# One ledger for the experiment, wherever a run's other files go: a new folder must not reset it.
SPEND_FILE = f"{om.PRIVATE}/spend.jsonl"
CONTEXT_TOKENS = 65_536

LORA_RANK = 32
BATCH = 32
LEARNING_RATE = 2e-4  # decays linearly to zero over the run
CHECKPOINT_EVERY = 100
IN_FLIGHT = 2  # steps submitted ahead, so that none misses a server clock cycle
SCORE_CHUNK = 128
STATE_TTL = 7 * 24 * 3600
SAMPLER_TTL = 30 * 24 * 3600


class PaidModelError(Exception):
    """The model costs money and the owner has not said yes to it."""


class SpendCapError(Exception):
    """The next request would pass the spend cap."""


def check_model(model: str, allow_paid: bool = False) -> None:
    """Refuse an unknown model, and a paid one without ``allow_paid``."""
    if model not in PRICES:
        raise PaidModelError(f"{model} has no known price")
    if any(PRICES[model]) and not allow_paid:
        raise PaidModelError(f"{model} is a paid model: the owner must approve it first")


class Ledger:
    """Every request's list price, in a file shared by all runs and processes."""

    def __init__(self, path: Path | None = None, cap_usd: float = HARD_CAP_USD) -> None:
        self.path = path or om.private_dir(Path(SPEND_FILE).parent) / Path(SPEND_FILE).name
        self.cap = min(float(cap_usd), HARD_CAP_USD)

    @property
    def spent(self) -> float:
        return sum(r["usd"] for r in om.read_jsonl(self.path))

    def charge(self, model: str, *, train: int = 0, prefill: int = 0, sample: int = 0) -> float:
        """Record a request about to be sent. Raises, recording nothing, past the cap."""
        prices = PRICES[model]
        usd = sum(t * p for t, p in zip((train, prefill, sample), prices, strict=True)) / 1e6
        with open(self.path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.spent + usd > self.cap:
                raise SpendCapError(f"{self.spent:.2f} USD spent of {self.cap:.2f}: stopped")
            record = {"model": model, "train": train, "prefill": prefill, "sample": sample}
            om.append_jsonl(self.path, [{**record, "usd": usd, "at": time.time()}])
        return usd


# --------------------------------------------------------------------------- examples


@dataclass(frozen=True)
class Prompt:
    """A rendered question. The last token is the answer's place; ``yes``/``no`` can fill it."""

    tokens: tuple[int, ...]
    yes: int
    no: int

    def training_arrays(
        self, label: int, weight: float
    ) -> tuple[list[int], list[int], list[float]]:
        """Return input tokens, next-token targets and loss weights. Only the answer counts."""
        inputs = list(self.tokens[:-1])
        targets = [*self.tokens[1:-1], self.yes if label else self.no]
        return inputs, targets, [0.0] * (len(inputs) - 1) + [float(weight)]


Encoder = Callable[[str], Prompt]


def cookbook_encoder(model: str = FREE_MODEL) -> Encoder:
    """Return the Cookbook's decision rendering for the model. Runs locally, needs no key."""
    from tinker_cookbook import model_info, renderers
    from tinker_cookbook.recipes.decisions import Decision, DecisionRenderer
    from tinker_cookbook.tokenizer_utils import get_tokenizer

    renderer = DecisionRenderer(
        renderers.get_renderer(
            model_info.get_recommended_renderer_name(model), get_tokenizer(model)
        )
    )

    def encode(text: str) -> Prompt:
        shown = renderer.render(Decision(f"{text}\n\n{om.QUESTION}", om.CHOICES))
        if len(shown.tokens) > CONTEXT_TOKENS:
            raise ValueError(f"A prompt has {len(shown.tokens)} tokens, over the context limit")
        return Prompt(tuple(shown.tokens), shown.label_tokens["yes"], shown.label_tokens["no"])

    return encode


# --------------------------------------------------------------------------- the service


class Session(Protocol):
    """A model being trained."""

    def step(self, batch: Sequence[tuple[Prompt, int, float]], lr: float) -> Callable[[], float]:
        """Submit one optimizer step. The returned call waits and gives the summed loss."""

    def save_state(self, name: str) -> str: ...

    def save_sampler(self, name: str) -> str: ...


class Backend(Protocol):
    """The training service."""

    model: str

    def start(self, seed: int) -> Session: ...

    def resume(self, state: str) -> Session: ...

    def yes_logits(self, sampler: str, prompts: Sequence[Prompt]) -> list[float]: ...


class TinkerSession:
    """One Tinker LoRA training client."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def step(self, batch: Sequence[tuple[Prompt, int, float]], lr: float) -> Callable[[], float]:
        import tinker

        data = []
        for prompt, label, weight in batch:
            inputs, targets, weights = prompt.training_arrays(label, weight)
            data.append(
                tinker.Datum(
                    model_input=tinker.ModelInput.from_ints(inputs),
                    loss_fn_inputs={
                        "target_tokens": np.array(targets, dtype=np.int64),
                        "weights": np.array(weights, dtype=np.float32),
                    },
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

    def save_state(self, name: str) -> str:
        return self._client.save_state(name, ttl_seconds=STATE_TTL, overwrite=True).result().path

    def save_sampler(self, name: str) -> str:
        return self._client.save_weights_for_sampler(name, ttl_seconds=SAMPLER_TTL).result().path


class TinkerBackend:
    """Tinker, with the model checked before anything is sent.

    The key comes from ``TINKER_API_KEY`` only; the SDK's stored login is not used.
    """

    def __init__(self, model: str = FREE_MODEL, *, allow_paid: bool = False) -> None:
        check_model(model, allow_paid)
        if not os.environ.get(KEY_VARIABLE):
            raise ValueError(f"Set {KEY_VARIABLE}")
        import tinker

        self.model = model
        self._service = tinker.ServiceClient(api_key=os.environ[KEY_VARIABLE])
        self._samplers: dict[str, Any] = {}
        self.pauses = _count_pauses()

    def _same_model(self, served: str) -> None:
        if served != self.model:
            raise PaidModelError(f"Asked for {self.model}; the server reports {served}")

    def _session(self, client: Any) -> TinkerSession:
        self._same_model(client.get_info().model_data.model_name)
        return TinkerSession(client)

    def start(self, seed: int) -> TinkerSession:
        return self._session(
            self._service.create_lora_training_client(
                base_model=self.model, rank=LORA_RANK, seed=seed
            ).result()
        )

    def resume(self, state: str) -> TinkerSession:
        return self._session(
            self._service.create_training_client_from_state_with_optimizer(state).result()
        )

    def yes_logits(self, sampler: str, prompts: Sequence[Prompt]) -> list[float]:
        """Return log P(yes) - log P(no) at each prompt's answer token."""
        if sampler not in self._samplers:
            client = self._service.create_sampling_client(model_path=sampler).result()
            self._same_model(client.get_base_model())
            self._samplers[sampler] = client
        client = self._samplers[sampler]

        async def ask_all() -> list[float]:
            return await asyncio.gather(*(_yes_logit(client, p) for p in prompts))

        return asyncio.run(ask_all())


async def _yes_logit(client: Any, prompt: Prompt) -> float:
    """Score both answers in one prefill, as the Cookbook's ``sample_decision`` does."""
    import tinker
    import torch

    n = len(prompt.tokens)
    ids = torch.full((n - 1, 2), -1, dtype=torch.int64)
    ids[n - 2] = torch.tensor([prompt.yes, prompt.no])  # row i scores prompt position i + 1
    response = await client.sample(
        prompt=tinker.ModelInput.from_ints(list(prompt.tokens)),
        num_samples=1,
        sampling_params=tinker.SamplingParams(max_tokens=1),
        target_prompt_logprobs=tinker.TensorData.from_torch_sparse(ids, pad_value=-1),
    )
    yes, no = response.target_prompt_logprobs.to_torch()[n - 2].tolist()
    return float(yes - no)


def _count_pauses() -> dict[str, int]:
    """Count how often the server reports a queue state, such as ``paused_rate_limit``.

    The SDK retries throttled requests itself and logs only pauses over 15 minutes, so
    this listens where the SDK does. It is internal to tinker 0.41.0: without it, the
    counts stay empty and only timings show throttling.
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


# --------------------------------------------------------------------------- training


@dataclass(frozen=True)
class Trained:
    """What one call to :func:`train` did. ``sampler`` is None when it was stopped early."""

    sampler: str | None
    tokens: int
    seconds: float
    losses: list[float]


def train(
    backend: Backend,
    encode: Encoder,
    rows: pd.DataFrame,
    *,
    name: str,
    seed: int,
    ledger: Ledger,
    log: Path,
    checkpoint_every: int = CHECKPOINT_EVERY,
    stop_after: int | None = None,
) -> Trained:
    """Train one pass over ``rows`` in order. A rerun resumes from the last checkpoint.

    ``log`` records steps, checkpoints and the finished model. ``stop_after`` ends the
    call after that many steps of the run, at a checkpoint.
    """
    records = om.read_jsonl(log)
    config = {"model": backend.model, "rows": len(rows), "batch": BATCH, "lr": LEARNING_RATE}
    for record in records:
        if "config" in record and record["config"] != config:
            raise ValueError(f"{name} was started with other settings")
        if "sampler" in record:
            return Trained(record["sampler"], 0, 0.0, [])
    saved = [r for r in records if "state" in r]
    steps = -(-len(rows) // BATCH)
    end = steps if stop_after is None else min(steps, stop_after)
    if saved:
        step, session = saved[-1]["step"], backend.resume(saved[-1]["state"])
    else:
        om.append_jsonl(log, [{"config": config}])
        step, session = 0, backend.start(seed)

    waiting: deque[tuple[int, float, Callable[[], float]]] = deque()
    losses: list[float] = []
    tokens = 0
    started = time.monotonic()

    def collect() -> None:
        number, weight, wait = waiting.popleft()
        losses.append(wait() / weight)
        seconds = round(time.monotonic() - started, 2)
        om.append_jsonl(log, [{"step": number, "loss": losses[-1], "seconds": seconds}])

    while step < end:
        part = rows.iloc[step * BATCH : (step + 1) * BATCH]
        batch = [
            (encode(r.text), int(r.label), float(r.weight)) for r in part.itertuples(index=False)
        ]
        size = sum(len(p.tokens) for p, _, _ in batch)
        ledger.charge(backend.model, train=size)
        tokens += size
        lr = LEARNING_RATE * (1 - step / steps)
        waiting.append((step, sum(w for _, _, w in batch), session.step(batch, lr)))
        step += 1
        at_checkpoint = step % checkpoint_every == 0 or step == end
        while waiting and (at_checkpoint or len(waiting) >= IN_FLIGHT):
            collect()
        if at_checkpoint and step < steps:
            # Two names in turn: an interrupted save cannot spoil the checkpoint before it.
            state = session.save_state(f"{name}-{(step // checkpoint_every) % 2}")
            om.append_jsonl(log, [{"step": step, "state": state}])
    seconds = time.monotonic() - started
    if step < steps:
        return Trained(None, tokens, seconds, losses)
    sampler = session.save_sampler(name)
    om.append_jsonl(log, [{"sampler": sampler}])
    return Trained(sampler, tokens, seconds, losses)


def score(
    backend: Backend,
    encode: Encoder,
    rows: pd.DataFrame,
    *,
    sampler: str,
    ledger: Ledger,
    out: Path,
) -> int:
    """Write the log-odds of "yes" for every row not yet in ``out``. Returns how many it asked."""
    done = {(r["repo"], r["pr_number"]) for r in om.read_jsonl(out)}
    keys = list(zip(rows["repo"], rows["pr_number"].astype(int), strict=True))
    todo = [(k, t) for k, t in zip(keys, rows["text"], strict=True) if k not in done]
    for start in range(0, len(todo), SCORE_CHUNK):
        chunk = todo[start : start + SCORE_CHUNK]
        prompts = [encode(text) for _, text in chunk]
        size = sum(len(p.tokens) for p in prompts)
        ledger.charge(backend.model, prefill=size, sample=len(prompts))
        logits = backend.yes_logits(sampler, prompts)
        om.append_jsonl(
            out,
            [
                {"repo": repo, "pr_number": number, "yes_logit": logit}
                for ((repo, number), _), logit in zip(chunk, logits, strict=True)
            ],
        )
    return len(todo)


# --------------------------------------------------------------------------- cost and time


def projection(
    sample: pd.DataFrame,
    *,
    train_rate: float | None = None,
    score_rate: float | None = None,
) -> dict[str, Any]:
    """Return the full plan's tokens, its price on both models and, given rates, its hours.

    ``sample`` needs a ``tokens`` column. Rates are tokens per second.
    """
    trained = scored = 0
    for run in om.all_runs():
        trained += int(om.training_rows(sample, run)["tokens"].sum())
        scored += int(om.held_out_rows(sample, run)["tokens"].sum())
    out: dict[str, Any] = {"train_tokens": trained, "score_tokens": scored}
    for label, model in (("free_model_usd", FREE_MODEL), ("paid_model_usd", PAID_MODEL)):
        train_price, prefill_price, _ = PRICES[model]
        out[label] = round((trained * train_price + scored * prefill_price) / 1e6, 2)
    if train_rate and score_rate:
        out["train_hours"] = round(trained / train_rate / 3600, 1)
        out["score_hours"] = round(scored / score_rate / 3600, 1)
    return out


def filler_prompts(encode: Encoder, count: int, characters: int) -> list[Prompt]:
    """Return made-up prompts, each different, for timing the scorer without scoring any PR."""
    rng = np.random.default_rng(0)
    words = np.array(["change", "value", "return", "test", "file", "name", "index", "=", "(", ")"])
    return [encode(" ".join(rng.choice(words, characters // 5))) for _ in range(count)]


def smoke(
    backend: Backend,
    encode: Encoder,
    sample: pd.DataFrame,
    *,
    examples: int,
    ledger: Ledger,
    log: Path,
) -> dict[str, Any]:
    """Train briefly on training rows and report speed, throttling, loss and projections.

    The run stops halfway and resumes, so checkpoints are exercised. Scoring is timed on
    made-up prompts: no PR is scored and no ranking metric is computed.
    """
    run = om.Run(fold=0, percent=100, seed=0)
    rows = om.training_rows(sample, run).head(examples)
    settings = {"name": "smoke", "seed": 0, "ledger": ledger, "log": log}
    half = max(len(rows) // BATCH // 2, 1)
    first = train(backend, encode, rows, stop_after=half, **settings)
    second = train(backend, encode, rows, **settings)
    tokens, seconds = first.tokens + second.tokens, first.seconds + second.seconds
    losses = first.losses + second.losses

    prompts = filler_prompts(encode, 64, int(rows["text"].str.len().mean()))
    size = sum(len(p.tokens) for p in prompts)
    ledger.charge(backend.model, prefill=size, sample=len(prompts))
    started = time.monotonic()
    backend.yes_logits(str(second.sampler), prompts)
    score_rate = size / max(time.monotonic() - started, 1e-9)
    train_rate = tokens / max(seconds, 1e-9)
    return {
        "model": backend.model,
        "examples": len(rows),
        "steps": len(losses),
        "train_tokens": tokens,
        "train_tokens_per_second": round(train_rate),
        "score_tokens_per_second": round(score_rate),
        "queue_states": dict(getattr(backend, "pauses", {})),
        "loss_by_step": [round(x, 4) for x in losses],
        "spent_usd": round(ledger.spent, 4),
        "full_plan": projection(sample, train_rate=train_rate, score_rate=score_rate),
    }


def write_private(path: Path, value: Any) -> None:
    """Write JSON to an owner-only file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(value, f, indent=2)
