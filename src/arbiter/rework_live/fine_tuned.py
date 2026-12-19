# ruff: noqa: ANN101, ANN102 - self and cls need no annotation
"""Ask the fine-tuned Rework Risk model, which runs on Tinker, about one change (HOK-3719).

The served model is HOK-3625's pooled model: three fine-tuned seeds whose log-odds are
averaged. One manifest file ties together what must never be mixed: the model version, the
three samplers and the threshold HOK-3659 set for their average.

**The prompt.** Training used the Tinker Cookbook's rendering, which needs the whole training
stack. ``PromptBuilder`` writes the same tokens with the model's tokenizer alone. It rebuilds
a fixed prompt when it loads and refuses to serve if a single token differs.

**Failures.** Every seed must answer. A missing seed, a timeout or a billing error raises
``ScoreError``: the job can run again and nothing is charged. Two seeds are never averaged.

Nothing here logs or stores PR text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from src.arbiter import outcome_model as om
from src.arbiter.outcome_remote import Prompt
from src.arbiter.outcome_scale import PROMPT_TOKENS, SEEDS
from src.arbiter.outcome_threshold import probability

logger = logging.getLogger(__name__)

MANIFEST_FORMAT = "rework-risk-tinker/1"
USD_PER_MTOK = 0.15  # prefill list price, tinker-docs.thinkingmachines.ai, 2026-12-16
TIMEOUT_SECONDS = float(os.getenv("REWORK_RISK_TINKER_TIMEOUT_SECONDS", "180"))
POLL_SECONDS = 2.0
CUT = "\n[the rest is cut]"
# A CloudWatch metric filter in hokusai-infrastructure alarms on this word.
ALERT = "REWORK_RISK_ALERT"

_SYSTEM = (
    "Answer the user's question by picking exactly one of the choices they supply. Reply with "
    "the id of your choice, written as `choice#?`, and nothing else."
)
_EFFORT = "Thinking effort level: 0"
# The tokens the Tinker Cookbook 0.7.1 gives for ``_PROBE``, hashed.
_PROBE_SHA256 = "4d9a2402d0e9060a41081354e3e8ce4eb81c79b08546f8b872b77b0ba7d46beb"
_PROBE: dict[str, Any] = {
    "change": {
        "title": "Retry the upload when the server answers 503",
        "description": (
            "Adds a retry.\n\n======== ---- ####" "\n\n\u00e9t\u00e9 \u2192 \u65e5\u672c\u8a9e"
        ),
        "files": [
            {
                "path": "src/upload.py",
                "status": "modified",
                "kind": "source",
                "size": "small",
                "diff": "shown",
            }
        ],
        "diff": "@@ -1,3 +1,4 @@\n     client.send(body)\n+    # ------------\n+\tretry(3)\n",
    }
}


class ScoreError(Exception):
    """Scoring failed. ``code`` is safe to return; ``retryable`` says a retry may succeed."""

    def __init__(self, code: str, *, retryable: bool) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def alert(what: str, detail: str) -> None:
    """Log one line that the CloudWatch alarm matches. ``detail`` never holds PR text."""
    logger.error("%s %s: %s", ALERT, what, detail)


# --------------------------------------------------------------------------- the prompt


def cap_prompt(
    text: str,
    ask: Callable[[str], Prompt],
    encode: Callable[[str], Sequence[int]],
    decode: Callable[[Sequence[int]], str],
    limit: int,
) -> Prompt:
    """Return the prompt, with the end of a long text cut. The question stays whole."""
    prompt = ask(text)
    tokens = encode(text) if len(prompt.tokens) > limit else []
    keep = len(tokens)
    while len(prompt.tokens) > limit:
        keep -= len(prompt.tokens) - limit
        prompt = ask(decode(tokens[:keep]).rstrip("\ufffd") + CUT)
    return prompt


def prompt_sha256(prompt: Prompt) -> str:
    """Identify a prompt by its tokens, as HOK-3659's score cache does."""
    return hashlib.sha256(prompt.tokens.astype(np.uint32).tobytes()).hexdigest()


class PromptBuilder:
    """Write the prompt the model was trained on, with the model's tokenizer."""

    def __init__(self, tokenizer: Any) -> None:
        self._tokenizer = tokenizer
        special = tokenizer.encode_special
        end = special("end_message")

        def message(role: str, text: str) -> list[int]:
            return [special(role), special("content_text"), *tokenizer.encode_ordinary(text)]

        self._message = message
        self._before = [
            *message("message_system", _SYSTEM),
            end,
            *message("message_system", _EFFORT),
            end,
        ]
        self._after = [end, *message("message_model", "choice#?")]
        ids = {
            label: i
            for i, (label, _) in zip("AB", om.CHOICES)  # noqa: B905 - one id a choice
        }
        self._question = (
            f"\n\n{om.QUESTION}\n\nChoices (your answer must be exactly one of these):\n"
            + "\n".join(f'choice#{ids[label]} = "{label}": {text}' for label, text in om.CHOICES)
        )
        self._yes = tokenizer.encode_ordinary(f"choice#{ids['yes']}")[-1]
        self._no = tokenizer.encode_ordinary(f"choice#{ids['no']}")[-1]

    @classmethod
    def load(cls) -> PromptBuilder:
        """Load the model's tokenizer, and check it against the training renderer's tokens."""
        # Imports torch, whose library the tokenizer's native module links against.
        from tml_renderers.tokenizers import H200kBaseChatTokenizer

        builder = cls(H200kBaseChatTokenizer())
        if prompt_sha256(builder.build(_PROBE)) != _PROBE_SHA256:
            raise ValueError("The prompt is not the one the model was trained on")
        return builder

    def _ask(self, text: str) -> Prompt:
        user = self._message("message_user", text + self._question)
        tokens = np.array([*self._before, *user, *self._after], dtype=np.uint32)
        return Prompt(tokens, self._yes, self._no)

    def build_and_tell(
        self, state: Mapping[str, Any], limit: int = PROMPT_TOKENS
    ) -> tuple[Prompt, bool]:
        """Return the prompt for one change (``jev_state.build_state``), and if it was cut."""
        text = om.render_change(state)
        whole = self._ask(text)
        if len(whole.tokens) <= limit:
            return whole, False
        encode, decode = self._tokenizer.encode_ordinary, self._tokenizer.decode
        return cap_prompt(text, self._ask, encode, decode, limit), True

    def build(self, state: Mapping[str, Any]) -> Prompt:
        """Return the prompt for one change."""
        return self.build_and_tell(state)[0]


# --------------------------------------------------------------------------- the seeds


class TinkerSeeds:
    """The three fine-tuned seeds on Tinker. Connects on first use, and again after a failure."""

    def __init__(
        self,
        base_model: str,
        samplers: Sequence[str],
        *,
        connect: Callable[[str, Sequence[str], float], Sequence[Any]] | None = None,
        timeout: float = TIMEOUT_SECONDS,
        poll: float = POLL_SECONDS,
    ) -> None:
        self._base_model = base_model
        self._samplers = tuple(samplers)
        self._connect = connect or _connect
        self._timeout = timeout
        self._poll = poll
        self._clients: Sequence[Any] | None = None
        self._lock = threading.Lock()

    def connect(self) -> None:
        """Connect now, so a broken client or key shows at startup and not on the first score."""
        try:
            self._connected()
        except Exception as error:  # noqa: BLE001 - every provider failure ends as a ScoreError
            raise _provider_error(error) from None

    def _connected(self) -> Sequence[Any]:
        with self._lock:
            if self._clients is None:
                self._clients = self._connect(self._base_model, self._samplers, self._timeout)
            return self._clients

    def log_odds(self, prompt: Prompt) -> list[float]:
        """Return every seed's log-odds of rework. Raise ``ScoreError`` if any is missing."""
        deadline = time.monotonic() + self._timeout
        try:
            clients = self._connected()
            futures = [client.sample(**_request(prompt)) for client in clients]
            answers = [self._wait(f, c, deadline) for f, c in zip(futures, clients, strict=True)]
        except Exception as error:  # noqa: BLE001 - every provider failure ends as a ScoreError
            with self._lock:
                self._clients = None  # a lost session is not reused
            raise _provider_error(error) from None
        values = [_answer(a) for a in answers]
        if len(values) != len(SEEDS) or any(v is None for v in values):
            raise ScoreError("incomplete_reading", retryable=True)
        return values

    def _wait(self, future: Any, client: Any, deadline: float) -> Any:
        """Wait for one answer. The SDK retries a billing error for an hour, so look for one."""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise FutureTimeoutError
            try:
                return future.result(timeout=min(self._poll, left))
            except FutureTimeoutError:
                holder = getattr(client, "holder", None)
                if getattr(holder, "_first_billing_exception_time", None) is not None:
                    raise _BillingPausedError from None


class _BillingPausedError(Exception):
    """Tinker answered 402 and its SDK is waiting for the account to be topped up."""


def _connect(base_model: str, samplers: Sequence[str], timeout: float) -> Sequence[Any]:
    import tinker

    service = tinker.ServiceClient(user_metadata={"service": "rework-risk"})
    waiting = [service.create_sampling_client(model_path=path) for path in samplers]
    clients = [w.result(timeout=timeout) for w in waiting]
    if any(c.get_base_model() != base_model for c in clients):
        raise ValueError("A sampler is not on the model's paid ID")
    return clients


def _request(prompt: Prompt) -> dict[str, Any]:
    """Ask for the two answers' log-probabilities at the prompt's last position."""
    import tinker

    rows = len(prompt.tokens) - 1
    target = tinker.TensorData(
        data=[prompt.yes, prompt.no],
        dtype="int64",
        shape=[rows, 2],
        sparse_crow_indices=[0] * rows + [2],
        sparse_col_indices=[0, 1],
    )
    return {
        "prompt": tinker.ModelInput.from_ints(prompt.tokens.tolist()),
        "num_samples": 1,
        "sampling_params": tinker.SamplingParams(max_tokens=1, temperature=0.0),
        "target_prompt_logprobs": target,
    }


def _answer(response: Any) -> float | None:
    found = getattr(response, "target_prompt_logprobs", None)
    pair = [] if found is None else list(found.data)[-2:]
    if len(pair) != 2 or any(x is None or not math.isfinite(x) for x in pair):
        return None
    return float(pair[0] - pair[1])


def _provider_error(error: Exception) -> ScoreError:
    """Name a provider failure. All of them can be retried: none is about this change."""
    status = getattr(error, "status_code", None)
    if isinstance(error, _BillingPausedError) or status == 402:
        alert("tinker_billing", "Tinker refuses requests until the account is topped up")
    elif status in (401, 403):
        alert("tinker_auth", f"Tinker refused the API key with HTTP {status}")
    elif isinstance(error, FutureTimeoutError):
        logger.warning("rework risk: a seed did not answer in time")
        return ScoreError("provider_timeout", retryable=True)
    elif isinstance(error, (ImportError, AttributeError, TypeError, ValueError)):
        # Ours to fix: a missing package, an SDK change or a sampler on the wrong model.
        alert("tinker_client", f"{type(error).__name__} {getattr(error, 'name', None) or ''}")
    else:
        logger.warning("rework risk: Tinker failed: %s status=%s", type(error).__name__, status)
    return ScoreError("provider_unavailable", retryable=True)


# --------------------------------------------------------------------------- the model


@dataclass(frozen=True)
class Reading:
    """One scored prompt. Holds no text."""

    probability: float
    log_odds: tuple[float, ...]
    prompt_sha256: str
    prompt_tokens: int
    cost_usd: float


def cost_usd(prompt: Prompt) -> float:
    """Return what scoring one prompt with every seed costs at list price."""
    return len(prompt.tokens) * len(SEEDS) * USD_PER_MTOK / 1e6


def reading(prompt: Prompt, log_odds: Sequence[float]) -> Reading:
    """Turn every seed's log-odds for one prompt into the served score.

    The live Check and the repo reports (HOK-3722) both score through here, so a report row
    and a live score for the same prompt are the same number.
    """
    values = [float(x) for x in log_odds]
    return Reading(
        probability=float(probability(np.array([values]))[0]),
        log_odds=tuple(values),
        prompt_sha256=prompt_sha256(prompt),
        prompt_tokens=len(prompt.tokens),
        cost_usd=cost_usd(prompt),
    )


@dataclass
class FineTunedModel:
    """The manifest, its prompt builder and its seeds."""

    version: str
    threshold: float
    training_repositories: frozenset[str]
    file_sha256: str
    prompts: PromptBuilder
    seeds: TinkerSeeds = field(repr=False)
    base_model: str = ""

    def read(self, prompt: Prompt) -> Reading:
        """Score one prompt with every seed."""
        return reading(prompt, self.seeds.log_odds(prompt))


def load_manifest(path: Path, file_sha256: str) -> FineTunedModel:
    """Read the manifest and load the tokenizer. Raises ``ValueError`` if anything is off."""
    value = json.loads(path.read_text())
    if value.get("format") != MANIFEST_FORMAT:
        raise ValueError("Not a fine-tuned Rework Risk manifest")
    samplers = value["samplers"]
    if set(samplers) != {str(s) for s in SEEDS}:
        raise ValueError("The manifest must name every seed's sampler, and no other")
    threshold = float(value["threshold"])
    if not 0 < threshold < 1:
        raise ValueError("The threshold must be a probability")
    return FineTunedModel(
        version=value["model_version"],
        threshold=threshold,
        training_repositories=frozenset(value["training_repositories"]),
        file_sha256=file_sha256,
        prompts=PromptBuilder.load(),
        seeds=TinkerSeeds(value["base_model"], [samplers[str(s)] for s in SEEDS]),
        base_model=value["base_model"],
    )
