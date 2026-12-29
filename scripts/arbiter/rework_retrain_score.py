#!/usr/bin/env python3
# ruff: noqa: S310 - the only URL request is to the fixed vendor HTTPS catalog
"""Score the pinned comparison with a single durable Tinker spend cap."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import sqlite3
import struct
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from importlib.metadata import version
from pathlib import Path
from time import monotonic, time
from urllib.request import Request, urlopen

from scripts.arbiter import rework_retrain as retrain
from scripts.arbiter import rework_retrain_evaluate as evaluate
from src.arbiter import outcome_remote as remote
from src.arbiter.rework_live import fine_tuned

PAID_MODEL = "thinkingmachines/Inkling-2-Mini"
PAID_TIER = "tinker-inkling-2-mini-paid"
PRICE_LIST = "https://tinker-docs.thinkingmachines.ai/tinker/models.json"
# Uncached prefill and one output token, in billionths of one USD.
PREFILL = 150
OUTPUT = 500
NANO_USD = 10**9
BATCH = 16

Sampler = Callable[[Sequence[remote.Prompt]], list[float | None]]


def prompts_digest(bundle: remote.Bundle, positions: dict[str, int]) -> str:
    """Pin the exact token sequences, answer choices, and benchmark IDs."""
    digest = hashlib.sha256()
    for key, index in sorted(positions.items()):
        prompt = bundle.prompt(index)
        digest.update(key.encode())
        digest.update(b"\x00")
        digest.update(struct.pack("<III", len(prompt.tokens), prompt.yes, prompt.no))
        digest.update(prompt.tokens.astype("<u4", copy=False).tobytes())
    return digest.hexdigest()


async def submit_once(client, prompt: remote.Prompt) -> float | None:  # noqa: ANN001
    """Submit once and poll that request; never let the SDK resubmit it."""
    import tinker
    from tinker.lib.api_future_impl import _APIFuture
    from tinker.lib.public_interfaces.sampling_client import _tensor_data_to_model

    args = fine_tuned._request(prompt)
    request_id = client._request_id_counter
    client._request_id_counter += 1
    pending = await client._send_asample_request(
        request_id=request_id,
        num_samples=1,
        prompt=args["prompt"],
        sampling_params=args["sampling_params"],
        include_prompt_logprobs=False,
        topk_prompt_logprobs=0,
        topk_sample_logprobs=0,
        target_prompt_logprobs=_tensor_data_to_model(args["target_prompt_logprobs"]),
        prompt_alt_tokens_k=0,
        prompt_logprobs_last_n=None,
    )
    if pending is None:
        return None
    poller = client._get_futures_poller()
    try:
        response = await _APIFuture(
            tinker.types.SampleResponse,
            client.holder,
            pending,
            request_start_time=time(),
            request_type="Sample",
            queue_state_observer=client,
            futures_poller=poller,
        ).result_async()
    except asyncio.CancelledError:
        if poller is not None:
            poller.drain_after_cancel()
        raise
    return fine_tuned._answer(response)


def paid_samplers(service, paths: Sequence[str]) -> list[Sampler]:  # noqa: ANN001
    """Connect to the paid model with one submission per budget reservation."""
    # Public sample() retries even with the SDK's outer retry handler disabled.
    if version("tinker") != "0.41.0":
        raise ValueError("The paid single-submit adapter requires the verified Tinker SDK 0.41.0")
    clients = [service.create_sampling_client(model_path=path).result() for path in paths]
    if any(client.get_base_model() != PAID_MODEL for client in clients):
        raise ValueError("A comparison sampler is on a different Tinker base model")

    def for_client(client) -> Sampler:  # noqa: ANN001
        async def collect(prompts: Sequence[remote.Prompt]) -> list[float | None]:
            if client._cloned_sampler_id is None:
                await client._join_sampling_session()
            settled = await asyncio.gather(
                *(asyncio.wait_for(submit_once(client, prompt), timeout=180) for prompt in prompts),
                return_exceptions=True,
            )
            return [None if isinstance(answer, BaseException) else answer for answer in settled]

        def score(prompts: Sequence[remote.Prompt]) -> list[float | None]:
            return client.holder.run_coroutine_threadsafe(collect(prompts)).result()

        return score

    return [for_client(client) for client in clients]


def open_ledger(db: sqlite3.Connection, plan_sha: str, cap: int) -> None:
    """Pin the comparison and cap before the first request."""
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS plan (id INTEGER PRIMARY KEY, digest TEXT, cap INTEGER);
        CREATE TABLE IF NOT EXISTS reservations (role TEXT, cost INTEGER);
        CREATE TABLE IF NOT EXISTS scores (
          role TEXT, seed INTEGER, id TEXT, answer REAL, PRIMARY KEY (role, seed, id)
        );
    """
    )
    with db:
        db.execute("INSERT OR IGNORE INTO plan VALUES (1, ?, ?)", (plan_sha, cap))
        if db.execute("SELECT digest, cap FROM plan").fetchone() != (plan_sha, cap):
            raise ValueError("The scoring session or its authorized cap changed")


def charge(db: sqlite3.Connection, role: str, cost: int, cap: int) -> None:
    """Commit a reservation before sending any sampling requests in the batch."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        reserved = db.execute("SELECT COALESCE(SUM(cost), 0) FROM reservations").fetchone()[0]
        if reserved + cost > cap:
            raise remote.SpendCapError("The next scoring batch would exceed the approved cap")
        db.execute("INSERT INTO reservations VALUES (?, ?)", (role, cost))


def check_rates(catalog: list[dict]) -> None:
    """Refuse paid work if the provider's uncached published rates exceed the ledger rates."""
    models = [model for model in catalog if model["tinker_id"] == PAID_MODEL]
    if len(models) != 1:
        raise ValueError("Cannot verify a unique published rate for the paid comparison model")
    for name, maximum in (("prefill", PREFILL), ("sample", OUTPUT)):
        raw = models[0][name]
        if not isinstance(raw, str) or not raw.startswith("$"):
            raise ValueError("Published Tinker price format changed")
        price = Decimal(raw[1:])
        if not price.is_finite() or not 0 <= price * 1000 <= maximum:
            raise remote.SpendCapError("Published Tinker rates exceed the comparison ledger rates")


def verify_rates() -> None:
    """Read the provider's public price catalog without sending credentials or prompts."""
    request = Request(
        PRICE_LIST,
        headers={
            "Accept": "application/json",
            "User-Agent": "Hokusai-ReworkRisk/1.0 (+https://hokus.ai)",
        },
    )
    with urlopen(request, timeout=20) as response:
        check_rates(json.load(response))


def pending_cost(db: sqlite3.Connection, roles: dict, unit_costs: dict[str, int]) -> int:
    """Return the uncached minimum additional spend at uncached list prices."""
    total = 0
    for role, paths in roles.items():
        for seed in range(len(paths)):
            found = db.execute("SELECT id FROM scores WHERE role=? AND seed=?", (role, seed))
            total += sum(unit_costs[key] for key in unit_costs.keys() - {r[0] for r in found})
    return total


def score_batches(
    db: sqlite3.Connection,
    bundle: remote.Bundle,
    positions: dict[str, int],
    samplers: dict[str, list[Sampler]],
    cap: int,
    verify_prices: Callable[[], None] | None = None,
) -> None:
    """Interleave both models on identical rows and resume each persisted seed result."""
    found = set(db.execute("SELECT role, seed, id FROM scores"))
    keys = sorted(positions)
    verified_at = -math.inf
    for start in range(0, len(keys), BATCH):
        batch = keys[start : start + BATCH]
        for role, clients in samplers.items():
            for seed, score in enumerate(clients):
                missing = [key for key in batch if (role, seed, key) not in found]
                if not missing:
                    continue
                if verify_prices is not None and monotonic() - verified_at >= 1800:
                    verify_prices()
                    verified_at = monotonic()
                prompts = [bundle.prompt(positions[key]) for key in missing]
                charge(db, role, sum(PREFILL * len(p.tokens) + OUTPUT for p in prompts), cap)
                answers = score(prompts)
                settled = [
                    (role, seed, key, value) for key, value in zip(missing, answers, strict=True)
                ]
                records = [r for r in settled if r[-1] is not None and math.isfinite(r[-1])]
                with db:
                    db.executemany("INSERT INTO scores VALUES (?, ?, ?, ?)", records)
                if len(records) != len(settled):
                    raise ValueError("Tinker did not score every row; partial results were saved")


def publish_scores(db: sqlite3.Connection, plan: dict, out: Path, rows: int) -> None:
    """Publish scores and aggregate receipts only after each comparison is complete."""
    for role in evaluate.MODELS:
        folder = out / role
        folder.mkdir(mode=0o700, exist_ok=True)
        receipt_path = folder / "receipt.json"
        if receipt_path.exists():
            continue
        reserved = db.execute("SELECT SUM(cost) FROM reservations WHERE role=?", (role,)).fetchone()
        averaged = list(
            db.execute(
                "SELECT id, AVG(answer) FROM scores WHERE role=? GROUP BY id ORDER BY id", (role,)
            )
        )
        if len(averaged) != rows:
            raise ValueError("Paired score set is incomplete")
        staged = folder / "scores.partial"
        with staged.open("w") as file:
            file.writelines(
                json.dumps({"id": key, "answer": score}) + "\n" for key, score in averaged
            )
        staged.chmod(0o600)
        path = folder / "scores.jsonl"
        staged.replace(path)
        evaluate.publish(
            receipt_path,
            {
                "model": plan["models"][role],
                "benchmark_sha256": plan["benchmark_sha256"],
                "scoring_tier": plan["scoring_tier"],
                "scoring_session": plan["scoring_session"],
                "scores_sha256": evaluate.digest(path),
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "cost_usd": reserved[0] / NANO_USD,
            },
        )


def setup(args: argparse.Namespace) -> tuple[dict, remote.Bundle, dict, dict, int]:
    """Verify the snapshot, benchmark, token bundle, and sampler manifests before spending."""
    snapshot_id, _ = retrain.snapshot(args.snapshot.resolve(), verify_files=True)
    plan = evaluate.load_plan(args.plan, snapshot_id, retrain.receipt_digest(args.snapshot))
    if plan["scoring_tier"] != PAID_TIER or not args.cap.is_finite() or args.cap <= 0:
        raise ValueError("Paid comparison needs the pinned serving tier and an approved cap")
    source, source_info = evaluate.benchmark_source(args.snapshot, args.forward, plan)
    rows = evaluate.load_benchmark(
        args.benchmark, plan["benchmark_sha256"], source, source_info.get("window")
    )
    bundle = remote.Bundle(args.bundle)
    by_id = {str(key): i for i, key in enumerate(bundle.ids)}
    if len(by_id) != len(bundle.ids) or not set(rows.index) <= by_id.keys():
        raise ValueError("Benchmark IDs do not uniquely identify prompts in the bundle")
    positions = {key: by_id[key] for key in rows.index}
    if prompts_digest(bundle, positions) != plan["prompts_sha256"]:
        raise ValueError("Benchmark prompts differ from the pinned scoring plan")
    roles = {}
    for role in evaluate.MODELS:
        path = getattr(args, role)
        manifest = retrain.read_json(path)
        artifact = {"version": manifest["model_version"], "artifact_sha256": evaluate.digest(path)}
        if artifact != plan["models"][role] or manifest["base_model"] != PAID_MODEL:
            raise ValueError("Sampler manifest differs from the pinned model artifact")
        paths = manifest["samplers"]
        if isinstance(paths, dict):
            paths = list(paths.values())
        if len(paths) not in (1, 3) or len(set(paths)) != len(paths):
            raise ValueError("Expected one sampler or three distinct ensemble samplers")
        roles[role] = paths
    return plan, bundle, positions, roles, int(args.cap * NANO_USD)


def main() -> None:
    """Preflight or run one shared-cap comparison, then write the scheduler receipt."""
    import fcntl
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "plan", "benchmark", "bundle", "incumbent", "candidate", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--cap", type=Decimal, required=True)
    parser.add_argument("--forward", type=Path)
    parser.add_argument("--estimate-only", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    plan, bundle, positions, roles, cap = setup(args)
    args.out.mkdir(exist_ok=True, mode=0o700)
    with (
        (args.out / "scoring.lock").open("a") as lock,
        closing(sqlite3.connect(args.out / "scoring.sqlite")) as db,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        open_ledger(db, evaluate.digest(args.plan), cap)
        costs = {
            key: PREFILL * len(bundle.prompt(index).tokens) + OUTPUT
            for key, index in positions.items()
        }
        remaining = pending_cost(db, roles, costs)
        reserved = db.execute("SELECT COALESCE(SUM(cost), 0) FROM reservations").fetchone()[0]
        print(  # noqa: T201 - aggregate status only
            json.dumps(
                {
                    "rows": len(positions),
                    "reserved_usd": reserved / NANO_USD,
                    "remaining_usd": remaining / NANO_USD,
                }
            ),
            flush=True,
        )
        if remaining + reserved > cap:
            raise remote.SpendCapError("The full paired comparison cannot finish under the cap")
        if args.estimate_only:
            return
        if remaining:
            import tinker

            with tinker.ServiceClient(user_metadata={"issue": "HOK-3724"}) as service:
                clients = {role: paid_samplers(service, paths) for role, paths in roles.items()}
                score_batches(db, bundle, positions, clients, cap, verify_prices=verify_rates)
        publish_scores(db, plan, args.out, len(positions))
        folders = {role: args.out / role for role in evaluate.MODELS}
        result = evaluate.evaluate(
            args.snapshot, args.plan, args.benchmark, folders, forward=args.forward
        )
        evaluate.publish(args.out / "result.json", result)


if __name__ == "__main__":
    main()
