# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""Cheaper reader models asked arm 3's question, for a product-cost experiment (HOK-3028).

``rework-risk/0.2.0`` reads each PR with a frontier model. This module asks the
same question of cheaper models, to see whether one could replace it. It is not
a gate arm: nothing here is registered, and no frozen module is changed.

The request is arm 3's. The instructions (``llm_arm.system_prompt``), the answer
schema (``llm_arm.output_schema``), the merge-time state (``jev_state``), the
output limit and the parsing rule (``llm_arm.scores``) are taken from the frozen
code, not copied. Only the model changes, and what its provider's API requires.

Answers go to one cache per reader, in the record shape ``llm_arm.score_row``
writes, so ``rework_risk_v2_arm.read_answers`` reads them. A record also holds
``usd`` (what the request was billed) and, for a synchronous request,
``latency_s``.

Spend is capped across every reader by :class:`Budget`: the price of every
request already in any reader's cache counts, and a request is sent only when
its worst-case price still fits.

Requests hold raw PR text. Nothing here logs or stores them. The caches name
repos: keep them outside git.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd

from src.arbiter import jev_arm
from src.arbiter import jev_state as js
from src.arbiter import llm_arm as la

# The owner's limit for the whole experiment. A caller may lower it, never raise it.
HARD_CAP_USD = 100.0
DEFAULT_PRIVATE = "~/.hokusai-private/hok-3028-cheaper-readers"
BATCH_ROWS = 2000
POLL_SECONDS = 30.0
MAX_CONSECUTIVE_FAILURES = 20
# A state is at most ~48,000 frontier-tokenizer tokens; other tokenizers may count more.
WORST_INPUT_TOKENS = 70_000


@dataclass(frozen=True)
class ReaderModel:
    """One cheaper reader: the model, where it is served and what it costs."""

    name: str
    model: str
    provider: str
    # The last day the model can have seen in training. Rows merged later are "after cutoff".
    knowledge_cutoff: str
    cutoff_source: str
    # USD per million tokens at list price, by usage field.
    usd_per_mtok: Mapping[str, float]
    batch_price_factor: float | None
    key_variable: str
    openrouter_endpoint: str | None = None
    spend_cap_usd: float | None = None
    # Refuse any endpoint that retains prompts or collects them for training.
    zdr: bool = False

    def list_usd(self, usage: Mapping[str, Any]) -> float:
        """Return the listed price of one response's tokens."""
        return sum(int(usage.get(k, 0) or 0) * p for k, p in self.usd_per_mtok.items()) / 1e6

    def worst_usd(self) -> float:
        """Return the most one synchronous request can cost: a full state and a full answer."""
        price = self.usd_per_mtok
        dearest_input = max(v for k, v in price.items() if k != "output_tokens")
        return (WORST_INPUT_TOKENS * dearest_input + la.MAX_TOKENS * price["output_tokens"]) / 1e6


HAIKU = ReaderModel(
    name="haiku",
    model="claude-haiku-5-5",
    provider="Anthropic API",
    knowledge_cutoff="2026-06-30",
    cutoff_source="platform.claude.com models overview, 'Reliable knowledge cutoff: Jun 2026', "
    "read 2026-11-30",
    # Prompts up to 100,000 tokens. Cache writes cost 1.25 times and reads 0.1 times the input.
    usd_per_mtok={
        "input_tokens": 0.10,
        "cache_creation_input_tokens": 0.125,
        "cache_read_input_tokens": 0.01,
        "output_tokens": 0.50,
    },
    batch_price_factor=0.5,
    key_variable="ANTHROPIC_API_KEY",
)
# Kimi K3.1 Pro, open weights, through OpenRouter pinned to one US endpoint. Moonshot states
# no knowledge cutoff; the owner accepted the unverified third-party figure of December 2025.
KIMI = ReaderModel(
    name="kimi",
    model="moonshotai/kimi-k3.1-pro",
    provider="OpenRouter, pinned to Wafer (wafer/us)",
    knowledge_cutoff="2025-12-31",
    cutoff_source="not stated by Moonshot; unverified third-party listing '2025-12', accepted by "
    "the owner 2026-11-30",
    # OpenRouter's listed prices for the wafer/us endpoint, read 2026-11-30. Cached input tokens
    # are a part of input_tokens here, so the cached price is not applied in list_usd: it is an
    # upper bound. What was billed is OpenRouter's own ``usage.cost``, kept as the record's usd.
    usd_per_mtok={"input_tokens": 0.253, "output_tokens": 8.80},
    batch_price_factor=None,
    key_variable="OPENROUTER_API_KEY",
    openrouter_endpoint="wafer/us",
)
# GLM 5.3 Flash, open weights (MIT), released 2026-08-26, through the same pinned endpoint,
# which serves a 4-bit (nvfp4) version. Z.ai states no knowledge cutoff; the owner accepted the
# release date as a bound: nothing merged after it can be in training.
GLM = ReaderModel(
    name="glm",
    model="z-ai/glm-5.3-flash-20260826",
    provider="OpenRouter, pinned to Wafer (wafer/us)",
    knowledge_cutoff="2026-08-26",
    cutoff_source="not stated by Z.ai; the release date, an upper bound, accepted by the owner "
    "2026-12-01",
    # OpenRouter's listed prices for the wafer/us endpoint, read 2026-12-01. As for Kimi, what
    # was billed is OpenRouter's own ``usage.cost``.
    usd_per_mtok={"input_tokens": 0.042, "output_tokens": 0.184},
    batch_price_factor=None,
    key_variable="OPENROUTER_API_KEY",
    openrouter_endpoint="wafer/us",
)
DEEPSEEK = ReaderModel(
    name="deepseek",
    model="deepseek/deepseek-v4.1-flash-1017",
    provider="OpenRouter, pinned to Particle AI (particle-ai/us)",
    knowledge_cutoff="2026-10-17",
    cutoff_source="DeepSeek has not published an overall cutoff; using the snapshot release "
    "date as a conservative upper bound",
    # Standard synchronous endpoint on 2026-12-03. The spend reserve prices all input uncached.
    usd_per_mtok={"input_tokens": 0.05, "output_tokens": 0.90},
    batch_price_factor=None,
    key_variable="OPENROUTER_API_KEY",
    openrouter_endpoint="particle-ai/us",
    spend_cap_usd=20.0,
    zdr=True,
)
# The same model on a cheaper US endpoint, which serves a 4-bit version. It has its own cache, so
# the two endpoints' answers are never mixed. The caps keep both DeepSeek readers under 20 USD.
DEEPSEEK_SAIL = replace(
    DEEPSEEK,
    name="deepseek-sail",
    provider="OpenRouter, pinned to Sail Research (sail-research/fp4/us), 4-bit",
    usd_per_mtok={"input_tokens": 0.02, "output_tokens": 0.20},
    openrouter_endpoint="sail-research/fp4/us",
    spend_cap_usd=19.5,
)
READERS: Mapping[str, ReaderModel] = {
    reader.name: reader for reader in (HAIKU, KIMI, GLM, DEEPSEEK, DEEPSEEK_SAIL)
}

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# These readers offer low, high and max. DeepSeek maps medium to high.
OPENROUTER_EFFORT = "high"


def cache_path(reader: ReaderModel, private: Path) -> Path:
    """Return the reader's own answer cache."""
    return private / reader.name / "llm-scores.jsonl"


def cost_usd(reader: ReaderModel, record: Mapping[str, Any]) -> float:
    """Return what one cached record was billed."""
    if "usd" in record:
        return float(record["usd"])
    return reader.list_usd(record.get("usage", {})) * float(record.get("price_factor", 1.0))


def spent_usd(reader: ReaderModel, cache: Path) -> float:
    """Return what every request recorded in ``cache`` cost, answered or not."""
    total = 0.0
    if cache.exists():
        with open(cache) as f:
            for line in f:
                try:
                    total += cost_usd(reader, json.loads(line))
                except json.JSONDecodeError:
                    continue
    return total


class Budget:
    """The spend cap shared by every reader. A request is sent only if its reserve fits."""

    def __init__(self, cap_usd: float, already_spent: float) -> None:
        self.cap = min(float(cap_usd), HARD_CAP_USD)
        self.spent = float(already_spent)
        self.reserved = 0.0
        self._lock = threading.Lock()

    @classmethod
    def from_caches(
        cls, cap_usd: float, private: Path, *, reader: ReaderModel | None = None
    ) -> Budget:
        """Count cached spend against both the shared cap and the selected reader's cap."""
        spent = {r.name: spent_usd(r, cache_path(r, private)) for r in READERS.values()}
        if reader is not None and reader.spend_cap_usd is not None:
            other_spend = sum(usd for name, usd in spent.items() if name != reader.name)
            cap_usd = min(cap_usd, other_spend + reader.spend_cap_usd)
        return cls(cap_usd, sum(spent.values()))

    def reserve(self, usd: float) -> bool:
        """Set ``usd`` aside for one request. False when it would pass the cap."""
        with self._lock:
            if self.spent + self.reserved + usd > self.cap:
                return False
            self.reserved += usd
            return True

    def settle(self, reserved: float, billed: float) -> None:
        """Replace a reserve by what the request was billed."""
        with self._lock:
            self.reserved -= reserved
            self.spent += billed

    @property
    def room(self) -> float:
        """Return what may still be reserved."""
        with self._lock:
            return self.cap - self.spent - self.reserved


# --------------------------------------------------------------------------- the clients


def anthropic_params(reader: ReaderModel, state: Mapping[str, Any]) -> dict[str, Any]:
    """Return arm 3's Messages request for ``state``, with the reader's model."""
    return {
        "model": reader.model,
        "max_tokens": la.MAX_TOKENS,
        "system": [
            {"type": "text", "text": la.system_prompt(), "cache_control": {"type": "ephemeral"}}
        ],
        "output_config": {
            "effort": la.EFFORT,
            "format": {"type": "json_schema", "schema": la.output_schema()},
        },
        "messages": [{"role": "user", "content": json.dumps(state, ensure_ascii=False)}],
    }


def openrouter_body(reader: ReaderModel, state: Mapping[str, Any]) -> dict[str, Any]:
    """Return arm 3's request for ``state`` as an OpenAI-style chat completion."""
    provider: dict[str, Any] = {
        "only": [reader.openrouter_endpoint],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
    if reader.zdr:
        provider.update(zdr=True, data_collection="deny")
    return {
        "model": reader.model,
        "max_tokens": la.MAX_TOKENS,
        "messages": [
            {"role": "system", "content": la.system_prompt()},
            {"role": "user", "content": json.dumps(state, ensure_ascii=False)},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "answer", "strict": True, "schema": la.output_schema()},
        },
        "reasoning": {"effort": OPENROUTER_EFFORT},
        "provider": provider,
        "usage": {"include": True},
    }


class AnthropicClient:
    """Asks an Anthropic model about one state, as ``llm_arm.LlmClient`` does."""

    def __init__(
        self, reader: ReaderModel, *, max_retries: int = 6, timeout: float = 600.0
    ) -> None:
        import anthropic  # imported here so the rest of the module needs no SDK

        self.reader = reader
        self._sdk = anthropic
        self.sdk_client = anthropic.Anthropic(max_retries=max_retries, timeout=timeout)

    def ask(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """Return ``model``, ``usage``, ``stop_reason``, ``text``, ``usd`` and ``latency_s``."""
        sdk = self._sdk
        started = time.monotonic()
        try:
            response = self.sdk_client.messages.create(**anthropic_params(self.reader, state))
        except (sdk.RateLimitError, sdk.APIConnectionError, sdk.InternalServerError) as error:
            raise la.LlmError(type(error).__name__, transient=True) from error
        except sdk.APIStatusError as error:
            transient = error.status_code in (408, 409) or error.status_code >= 500
            # The message can quote the request, which holds PR text: keep the status only.
            raise la.LlmError(f"HTTP {error.status_code}", transient=transient) from error
        usage = {k: int(getattr(response.usage, k, 0) or 0) for k in self.reader.usd_per_mtok}
        return {
            "model": response.model,
            "stop_reason": response.stop_reason,
            "usage": usage,
            "text": next((b.text for b in response.content if b.type == "text"), None),
            "usd": self.reader.list_usd(usage),
            "latency_s": time.monotonic() - started,
        }


class OpenRouterClient:
    """Asks a model served through OpenRouter about one state."""

    def __init__(
        self, reader: ReaderModel, *, max_retries: int = 6, timeout: float = 600.0
    ) -> None:
        import requests  # imported here so the rest of the module needs no HTTP library

        self.reader = reader
        self._http = requests.Session()
        # No Referer or title header: the request must not name the project or its owner.
        self._http.headers["Authorization"] = f"Bearer {os.environ[reader.key_variable]}"
        self._errors = (requests.ConnectionError, requests.Timeout)
        self.max_retries = max_retries
        self.timeout = timeout

    def _post(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """Send one request. Raises ``LlmError`` with the status only, never the body."""
        try:
            response = self._http.post(OPENROUTER_URL, json=body, timeout=self.timeout)
        except self._errors as error:
            raise la.LlmError(type(error).__name__, transient=True) from None
        status = response.status_code
        if status != 200:
            transient = status in (408, 409, 429) or status >= 500
            raise la.LlmError(f"HTTP {status}", transient=transient)
        try:
            payload = response.json()
        except ValueError:
            raise la.LlmError("unreadable response", transient=True) from None
        if "error" in payload or not payload.get("choices"):
            # OpenRouter reports an upstream failure inside a 200. The code is a status number.
            code = (payload.get("error") or {}).get("code")
            fatal = code in (400, 401, 402, 403, 404)
            raise la.LlmError(f"upstream error {code}", transient=not fatal)
        return payload

    def ask(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """Return ``model``, ``usage``, ``stop_reason``, ``text``, ``usd`` and ``latency_s``."""
        body = openrouter_body(self.reader, state)
        for attempt in range(self.max_retries + 1):
            started = time.monotonic()
            try:
                payload = self._post(body)
                break
            except la.LlmError as error:
                if not error.transient or attempt == self.max_retries:
                    raise
                time.sleep(min(2.0**attempt, 60.0) * (0.5 + random.random()))  # noqa: S311
        latency = time.monotonic() - started
        choice = payload["choices"][0]
        raw = payload.get("usage") or {}
        usage = {
            "input_tokens": int(raw.get("prompt_tokens", 0) or 0),
            "output_tokens": int(raw.get("completion_tokens", 0) or 0),
            "cached_input_tokens": int(
                (raw.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
            ),
            "reasoning_tokens": int(
                (raw.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
            ),
        }
        billed = raw.get("cost")
        return {
            "model": payload.get("model", self.reader.model),
            "served_by": payload.get("provider"),
            # arm 3's records call a finished answer "end_turn".
            "stop_reason": "end_turn"
            if choice.get("finish_reason") == "stop"
            else choice.get("finish_reason"),
            "usage": usage,
            "text": (choice.get("message") or {}).get("content"),
            "usd": float(billed) if billed is not None else self.reader.list_usd(usage),
            "latency_s": latency,
        }


def make_client(reader: ReaderModel) -> Any:
    """Return the client for the reader's provider."""
    if reader.key_variable not in os.environ:
        raise ValueError(f"Set {reader.key_variable}")
    return AnthropicClient(reader) if reader is HAIKU else OpenRouterClient(reader)


# --------------------------------------------------------------------------- scoring rows


def _stub(reader: ReaderModel, row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "repo": row["repo"],
        "pr_number": int(row["pr_number"]),
        "merge_sha": row["merge_sha"],
        "arm_version": la.ARM_VERSION,
        "state_version": js.STATE_VERSION,
        "reader": reader.name,
    }


def build_state(
    reader: ReaderModel, row: Mapping[str, Any], base_sha: str, corpus_root: Path
) -> tuple[dict[str, Any], Any]:
    """Return the row's record stub and its state, or an error record and None."""
    stub = _stub(reader, row)
    try:
        built = js.state_for_row(
            corpus_root=corpus_root,
            repo=row["repo"],
            pr_number=int(row["pr_number"]),
            base_sha=base_sha,
            merge_sha=row["merge_sha"],
            as_of=row["as_of"].strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    except js.StateUnavailableError:
        return {**stub, "error": "state_unavailable"}, None
    return {**stub, "state": built.meta}, built.state


def settle_answer(record: dict[str, Any], stop_reason: Any, text: Any) -> dict[str, Any]:
    """Add ``answers`` or ``error`` to a record, by arm 3's rule (``llm_arm.score_row``)."""
    if stop_reason != "end_turn" or text is None:
        record["error"] = f"stop_{stop_reason}"
        return record
    try:
        raw = json.loads(text)
        la.scores(raw)
    except (json.JSONDecodeError, la.AnswerError, TypeError, AttributeError):
        record["error"] = "invalid_answer"
        return record
    record["answers"] = raw
    return record


def score_row(client: Any, row: Mapping[str, Any], base_sha: str, corpus_root: Path) -> dict:
    """Build one row's state and ask the reader. Failed requests raise ``LlmError``."""
    record, state = build_state(client.reader, row, base_sha, corpus_root)
    if state is None:
        return record
    response = client.ask(state)
    record.update(
        model=response["model"],
        usage=response["usage"],
        usd=response["usd"],
        latency_s=round(response["latency_s"], 3),
    )
    if response.get("served_by"):
        record["served_by"] = response["served_by"]
    return settle_answer(record, response["stop_reason"], response["text"])


def pending_items(
    rows: pd.DataFrame, corpus_root: Path, cache: Path
) -> list[tuple[dict[str, Any], str]]:
    """Return the rows the cache does not settle yet, each with its ``base_sha``."""
    done = jev_arm.load_done(cache, key=la.row_key, current=la.is_current)
    return [
        (row, base)
        for row, base in la.work_items(rows, corpus_root)
        if la.row_key(row["repo"], row["pr_number"]) not in done
    ]


def _new_stats(to_score: int) -> dict[str, Any]:
    return {
        "to_score": to_score, "scored": 0, "unscorable": 0, "failed": 0, "usd": 0.0,
        "stopped": None,
    }  # fmt: skip


def run_sync(  # noqa: C901 - one loop, as jev_arm.run
    reader: ReaderModel,
    rows: pd.DataFrame,
    *,
    corpus_root: Path,
    cache: Path,
    budget: Budget,
    workers: int = 8,
    client_factory: Callable[[ReaderModel], Any] = make_client,
    progress: Callable[[dict[str, Any]], None] | None = None,
    progress_every: int = 250,
) -> dict[str, Any]:
    """Ask about ``rows`` not yet in ``cache``, one request each. A rerun resumes.

    Stops, keeping what is done, when the next request's worst-case price does
    not fit under the cap, when a request is refused for a reason retrying will
    not fix, or after many failures in a row.
    """
    cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    items = pending_items(rows, corpus_root, cache)
    stats = _new_stats(len(items))
    local = threading.local()
    worst = reader.worst_usd()

    def score(row: Mapping[str, Any], base_sha: str) -> dict[str, Any]:
        if not hasattr(local, "client"):
            local.client = client_factory(reader)
        return score_row(local.client, row, base_sha, corpus_root)

    queue = iter(items)
    consecutive = 0
    with open(cache, "a") as out, ThreadPoolExecutor(max_workers=workers) as pool:
        cache.chmod(0o600)
        running: set[Future] = set()

        def submit() -> bool:
            if stats["stopped"]:
                return False
            item = next(queue, None)
            if item is None:
                return False
            if not budget.reserve(worst):
                stats["stopped"] = f"the next request could pass the {budget.cap:.2f} USD cap"
                return False
            running.add(pool.submit(score, *item))
            return True

        for _ in range(workers):
            if not submit():
                break
        while running:
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                running.discard(future)
                try:
                    record = future.result()
                except la.LlmError as error:
                    budget.settle(worst, 0.0)
                    stats["failed"] += 1  # not written: asked again by the next run
                    consecutive += 1
                    if not error.transient:
                        stats["stopped"] = f"request refused: {error}"
                    elif consecutive >= MAX_CONSECUTIVE_FAILURES:
                        stats["stopped"] = f"{consecutive} failures in a row"
                else:
                    consecutive = 0
                    billed = cost_usd(reader, record)
                    budget.settle(worst, billed)
                    out.write(json.dumps(record, sort_keys=True) + "\n")
                    out.flush()
                    stats["usd"] += billed
                    stats["scored" if "answers" in record else "unscorable"] += 1
                    settled = stats["scored"] + stats["unscorable"]
                    if progress and settled % progress_every == 0:
                        progress(dict(stats))
                submit()
    return stats


# --------------------------------------------------------------------------- Anthropic batches


def _pending_file(cache: Path) -> Path:
    return cache.with_name(cache.name + ".batches.json")


def _read_pending(cache: Path) -> list[dict[str, Any]]:
    path = _pending_file(cache)
    return json.loads(path.read_text()) if path.exists() else []


def _write_pending(cache: Path, pending: Sequence[dict[str, Any]]) -> None:
    path = _pending_file(cache)
    path.write_text(json.dumps(list(pending)))
    path.chmod(0o600)


def record_from_message(reader: ReaderModel, stub: Mapping[str, Any], message: Any) -> dict:
    """Return the cache record for one answered batch request."""
    usage = {k: int(getattr(message.usage, k, 0) or 0) for k in reader.usd_per_mtok}
    factor = float(reader.batch_price_factor or 1.0)
    record = {
        **stub,
        "model": message.model,
        "usage": usage,
        "price_factor": factor,
        "usd": reader.list_usd(usage) * factor,
    }
    text = next((b.text for b in message.content if b.type == "text"), None)
    return settle_answer(record, message.stop_reason, text)


def _collect(
    reader: ReaderModel, sdk_client: Any, cache: Path, budget: Budget, stats: dict, poll: float
) -> None:
    """Wait for every submitted batch and append its answers to the cache."""
    pending = _read_pending(cache)
    while pending:
        batch = pending[0]
        while sdk_client.messages.batches.retrieve(batch["id"]).processing_status != "ended":
            time.sleep(poll)
        billed = 0.0
        with open(cache, "a") as out:
            cache.chmod(0o600)
            for result in sdk_client.messages.batches.results(batch["id"]):
                stub = batch["rows"].get(result.custom_id)
                if stub is None:
                    continue
                if result.result.type != "succeeded":
                    stats["failed"] += 1  # errored, canceled or expired: asked again next run
                    continue
                record = record_from_message(reader, stub, result.result.message)
                out.write(json.dumps(record, sort_keys=True) + "\n")
                billed += record["usd"]
                stats["scored" if "answers" in record else "unscorable"] += 1
        budget.settle(float(batch.get("reserved_usd", 0.0)), billed)
        stats["usd"] += billed
        pending = pending[1:]
        _write_pending(cache, pending)


def run_batch(  # noqa: C901 - one sequence, as llm_batch.run
    reader: ReaderModel,
    rows: pd.DataFrame,
    *,
    corpus_root: Path,
    cache: Path,
    budget: Budget,
    workers: int = 8,
    client_factory: Callable[[ReaderModel], Any] = make_client,
    batch_rows: int = BATCH_ROWS,
    poll_seconds: float = POLL_SECONDS,
    reserve_usd_per_row: float | None = None,
) -> dict[str, Any]:
    """Ask about ``rows`` not yet in ``cache`` through the Message Batches API.

    A batch's price is known only when it returns, so each row reserves
    ``reserve_usd_per_row`` (default: the worst case, a full state and a full
    answer). Submitted batches are listed next to the cache; a run that stops
    while waiting collects the same batches when run again.
    """
    if reader.batch_price_factor is None:
        raise ValueError(f"{reader.name} has no batch route here")
    cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    sdk_client = client_factory(reader).sdk_client
    stats = _new_stats(0)
    # Batches a stopped run left behind were reserved by a budget that no longer exists.
    left = sum(float(b.get("reserved_usd", 0.0)) for b in _read_pending(cache))
    if left and not budget.reserve(left):
        raise RuntimeError("Batches already submitted do not fit under the cap")
    _collect(reader, sdk_client, cache, budget, stats, poll_seconds)

    items = pending_items(rows, corpus_root, cache)
    stats["to_score"] = len(items)
    worst = reserve_usd_per_row or reader.worst_usd() * reader.batch_price_factor

    def build(item: tuple[Mapping[str, Any], str]) -> tuple[dict[str, Any], Any]:
        return build_state(reader, item[0], item[1], corpus_root)

    for start in range(0, len(items), batch_rows):
        chunk = items[start : start + batch_rows]
        affordable = int(max(budget.room, 0.0) // worst)
        if affordable < len(chunk):
            stats["stopped"] = f"the next batch could pass the {budget.cap:.2f} USD cap"
            chunk = chunk[:affordable]
        requests, stubs = [], {}
        with ThreadPoolExecutor(max_workers=workers) as pool, open(cache, "a") as out:
            cache.chmod(0o600)
            for i, (stub, state) in enumerate(pool.map(build, chunk)):
                if state is None:  # settled without a request
                    out.write(json.dumps(stub, sort_keys=True) + "\n")
                    stats["unscorable"] += 1
                    continue
                custom_id = f"r{start + i}"
                requests.append({"custom_id": custom_id, "params": anthropic_params(reader, state)})
                stubs[custom_id] = stub
        if requests:
            reserved = worst * len(requests)
            if not budget.reserve(reserved):
                stats["stopped"] = f"the next batch could pass the {budget.cap:.2f} USD cap"
                break
            batch = sdk_client.messages.batches.create(requests=requests)
            entry = {"id": batch.id, "rows": stubs, "reserved_usd": reserved}
            _write_pending(cache, [*_read_pending(cache), entry])
        if stats["stopped"]:
            break
    _collect(reader, sdk_client, cache, budget, stats, poll_seconds)
    return stats
