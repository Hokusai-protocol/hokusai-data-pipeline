#!/usr/bin/env python3
# ruff: noqa: T201 - a command-line script; it prints counts and pooled numbers only
"""Set and check the fine-tuned Rework Risk model's flag threshold (HOK-3659).

The plan is docs/arbiter/hok-3659-flag-threshold-plan.md. Steps, in order, with the virtualenv
that has ``tinker`` and ``tinker_cookbook`` (~/.venvs/hok-3555)::

    prepare    rebuild the text of every row and count tokens (free)
    upload     put seeds 1 and 2 on the paid model ID; seed 0 is there already
    threshold  paid: score the threshold rows and write the threshold, once
    evaluate   paid: check it on the held-out repos with HOK-2824's criteria

``upload``, ``threshold`` and ``evaluate`` need TINKER_API_KEY. All spend is recorded before
each request and stays under --cap-usd. Everything identifying stays in ~/.hokusai-private.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.arbiter import outcome_learning_curve as lc  # noqa: E402
from scripts.arbiter import rework_open_replay as replay  # noqa: E402
from src.arbiter import outcome_model as om  # noqa: E402
from src.arbiter import outcome_scale as osc  # noqa: E402
from src.arbiter import outcome_threshold as ot  # noqa: E402
from src.arbiter import rework_open_replay as ro  # noqa: E402
from src.arbiter import rework_risk_v2_arm as v2  # noqa: E402
from src.arbiter.outcome_remote import LORA_RANK, Prompt, append_jsonl, read_jsonl  # noqa: E402

PRIVATE = Path("~/.hokusai-private/hok-3659").expanduser()
HOK_3625 = Path("~/.hokusai-private/hok-3625").expanduser()
PLAN = Path(__file__).resolve().parents[2] / "docs/arbiter/hok-3659-flag-threshold-plan.md"
CRITERIA_SHA256 = "4513c460ddd4b1cf3afedec3543bb08ee0f54a270183a48fa15826a32f3fb824"
PAID_MODEL = "thinkingmachines/Inkling-2-Mini"
SEED_0 = "tinker://8f3987f9-3856-58e8-ae60-35f588c74201:train:0/sampler_weights/hok-3701-paid-test"
USD_PER_MTOK = 0.15  # prefill, tinker-docs.thinkingmachines.ai, 2026-12-16
CAP_USD = 25.0  # the owner's cap, 2026-12-17
CHUNK = 200
MAX_FREE_PAID_GAP = 0.1  # mean log-odds; HOK-3701 measured 0.035 for seed 0
KEY = ["repo", "pr_number"]
Sampler = Callable[[Sequence[Prompt]], list[float]]


def _sha(prompt: Prompt) -> str:
    return hashlib.sha256(prompt.tokens.astype(np.uint32).tobytes()).hexdigest()


def spent(folder: Path) -> float:
    """Return the list price of every request sent so far."""
    return sum(r["usd"] for r in read_jsonl(folder / "ledger.jsonl"))


def scores(
    prompts: Sequence[Prompt],
    seed: int,
    sampler: Sampler,
    folder: Path,
    *,
    cap_usd: float,
    again: bool = False,
) -> list[float]:
    """Return each prompt's log-odds, asking only for prompts this seed has not scored.

    ``again`` keeps a second, separate set of scores: it measures the service's own noise.
    """
    cache = folder / f"scores-s{seed}{'-again' if again else ''}.jsonl"
    found = {r["prompt_sha256"]: r["log_odds"] for r in read_jsonl(cache)}
    wanted = {_sha(p): p for p in prompts}
    missing = [(s, p) for s, p in wanted.items() if s not in found]
    for start in range(0, len(missing), CHUNK):
        chunk = missing[start : start + CHUNK]
        tokens = sum(len(p.tokens) for _, p in chunk)
        usd = tokens * USD_PER_MTOK / 1e6
        if spent(folder) + usd > cap_usd:
            raise SystemExit(f"The next request would pass the {cap_usd:.2f} USD cap")
        charge = {"seed": seed, "tokens": tokens, "usd": usd, "at": time.time()}
        append_jsonl(folder / "ledger.jsonl", [charge])
        answers = sampler([p for _, p in chunk])
        new = [
            {"prompt_sha256": s, "log_odds": a} for (s, _), a in zip(chunk, answers, strict=True)
        ]
        append_jsonl(cache, new)
        found.update({r["prompt_sha256"]: r["log_odds"] for r in new})
    return [found[_sha(p)] for p in prompts]


def paid_sampler(path: str) -> Sampler:
    """Return a scorer for one kept sampler. Refuses any base model but the paid one."""
    import tinker

    service = tinker.ServiceClient(user_metadata={"issue": "HOK-3659"})
    client = service.create_sampling_client(model_path=path).result()
    if client.get_base_model() != PAID_MODEL:
        raise SystemExit("The sampler is not on the paid model ID")

    def ask(prompts: Sequence[Prompt]) -> list[float]:
        futures = []
        for p in prompts:
            n = len(p.tokens) - 1
            target = tinker.TensorData(
                data=[p.yes, p.no], dtype="int64", shape=[n, 2],
                sparse_crow_indices=[0] * n + [2], sparse_col_indices=[0, 1],
            )  # fmt: skip
            futures.append(
                client.sample(
                    prompt=tinker.ModelInput.from_ints(p.tokens.tolist()),
                    num_samples=1,
                    sampling_params=tinker.SamplingParams(max_tokens=1, temperature=0.0),
                    target_prompt_logprobs=target,
                )
            )
        pairs = [f.result().target_prompt_logprobs.data[-2:] for f in futures]
        return [float(yes - no) for yes, no in pairs]

    return ask


# --------------------------------------------------------------------------- rows and text


def _threshold_rows() -> pd.DataFrame:
    return ot.threshold_sample(osc.snapshot_view(osc.SNAPSHOT, osc.TRAIN_VIEW))


def _held_rows() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return HOK-2824's sample, and the same rows as of their final head."""
    sample = ro.holdout_sample(replay.holdout_rows())
    opened = pd.read_parquet(replay.PRIVATE / "open-rows.parquet")
    head = replay._point_frame(sample, opened, "final_head")
    usable = head["error"].isna().to_numpy()
    sample = sample.loc[usable].reset_index(drop=True)
    head = head.loc[usable].reset_index(drop=True)
    head["as_of"] = pd.to_datetime(head["as_of"], utc=True)
    return sample, head


def _prompts(rows: pd.DataFrame, cache: Path, renderer: Any) -> list[Prompt | None]:
    place = {k: i for i, k in enumerate(zip(rows["repo"], rows["pr_number"].astype(int)))}  # noqa: B905
    out: list[Prompt | None] = [None] * len(rows)
    for key, state in om.states(cache):
        if key in place:
            out[place[key]] = renderer.question(state)
    return out


def _renderer() -> Any:
    return lc.cookbook_renderer(osc.PROMPT_TOKENS)


def _caches() -> dict[str, Path]:
    return {
        "threshold": PRIVATE / "states-threshold.jsonl",
        "merge": HOK_3625 / "states.jsonl",
        "final_head": PRIVATE / "states-final-head.jsonl",
    }


def prepare(args: argparse.Namespace) -> dict[str, Any]:
    """Rebuild every row's text, and price the whole plan."""
    caches = _caches()
    rows = {"threshold": _threshold_rows()}
    rows["merge"], rows["final_head"] = _held_rows()
    missing = {
        name: om.build_states(rows[name][osc.COLUMNS], replay.CORPUS.expanduser(), caches[name])
        for name in ("threshold", "final_head")
    }
    renderer = _renderer()
    prompts = {name: _prompts(rows[name], caches[name], renderer) for name in rows}
    merge = {_sha(p) for p in prompts["merge"] if p is not None}
    changed = [p for p in prompts["final_head"] if p is not None and _sha(p) not in merge]
    tokens = {
        "threshold": sum(len(p.tokens) for p in prompts["threshold"] if p is not None),
        "merge": sum(len(p.tokens) for p in prompts["merge"] if p is not None),
        "final_head_changed": sum(len(p.tokens) for p in changed),
    }
    return {
        "rows": {k: len(v) for k, v in rows.items()},
        "threshold_repositories": int(rows["threshold"]["repo"].nunique()),
        "without_text": {**missing, "merge": sum(p is None for p in prompts["merge"])},
        "final_head_prompts_changed": len(changed),
        "tokens_per_seed": tokens,
        "usd_before_rereads": round(sum(tokens.values()) * len(ot.SEEDS) * USD_PER_MTOK / 1e6, 2),
    }


# --------------------------------------------------------------------------- the paid steps


def upload(args: argparse.Namespace) -> dict[str, Any]:
    """Upload seeds 1 and 2's adapters to the paid ID and keep their samplers' paths."""
    import tinker

    path = PRIVATE / "samplers.json"
    state = json.loads(path.read_text()) if path.exists() else {"0": {"sampler": SEED_0}}
    service = tinker.ServiceClient(user_metadata={"issue": "HOK-3659"})
    rest = service.create_rest_client()
    for seed in ("1", "2"):
        entry = state.setdefault(seed, {})
        weights = HOK_3625 / "results/weights" / f"pooled-s{seed}"
        if "checkpoint" not in entry:
            config = tinker.types.LoraConfig(rank=LORA_RANK)
            up = rest.external_weights_upload_start(PAID_MODEL, config).result()
            for name, target in up.urls.items():
                target.upload(str(weights / name))
            done = rest.external_weights_upload_finish(up.upload_id).result()
            entry["checkpoint"] = getattr(done, "tinker_path", None) or done.path
            path.write_text(json.dumps(state))
        if "sampler" not in entry:
            client = service.create_training_client_from_state(entry["checkpoint"])
            client = client.result() if hasattr(client, "result") else client
            saved = client.save_weights_for_sampler(name=f"hok-3659-pooled-s{seed}").result()
            entry["sampler"] = saved.path
            path.write_text(json.dumps(state))
    return {"seeds_on_the_paid_id": sorted(state)}


def _samplers() -> dict[int, str]:
    state = json.loads((PRIVATE / "samplers.json").read_text())
    return {seed: state[str(seed)]["sampler"] for seed in ot.SEEDS}


def _ask(prompts: Sequence[Prompt], cap: float, *, again: bool = False) -> np.ndarray:
    columns = [
        scores(prompts, seed, paid_sampler(path), PRIVATE, cap_usd=cap, again=again)
        for seed, path in _samplers().items()
    ]
    return np.column_stack(columns)


def threshold(args: argparse.Namespace) -> dict[str, Any]:
    """Score the threshold rows and write the threshold. It is written once."""
    out = PRIVATE / "threshold.json"
    if out.exists():
        raise SystemExit("The threshold is already set")
    plan = replay._sha256(PLAN)
    if plan != args.plan_sha256:
        raise SystemExit("The plan changed since it was frozen")
    rows = _threshold_rows()
    prompts = _prompts(rows, _caches()["threshold"], _renderer())
    known = np.array([p is not None for p in prompts])
    if (~known).mean() > ot.MAX_WITHOUT_TEXT:
        raise SystemExit("Too many threshold rows have no text")
    log_odds = _ask([p for p in prompts if p is not None], args.cap_usd)
    kept = rows[known]
    result = {
        "issue": "HOK-3659",
        "model": ot.MODEL,
        "samplers": {str(k): v for k, v in _samplers().items()},
        "plan_sha256": plan,
        "snapshot": osc.SNAPSHOT_ID,
        "view": osc.TRAIN_VIEW,
        "point": "merge",
        "rows_without_text": int((~known).sum()),
        "rows_merged_before": kept["as_of"].max().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "threshold": ot.estimate(kept["repo"], ot.probability(log_odds)),
    }
    out.write_text(json.dumps(result, indent=2))
    return {**result, "spent_usd": round(spent(PRIVATE), 2)}


def _seed_0_paid(sample: pd.DataFrame, prompts: Sequence[Prompt]) -> None:
    """Reuse HOK-3701's paid seed-0 scores of these same prompts."""
    cache = PRIVATE / "scores-s0.jsonl"
    have = {r["prompt_sha256"] for r in read_jsonl(cache)}
    paid = json.loads((HOK_3625 / "hok-3701/paid_scores_3048.json").read_text())
    by_id = dict(zip(paid["ids"], paid["paid"], strict=True))
    rows = zip(lc.row_ids(sample, HOK_3625), prompts, strict=True)
    new = {_sha(p): by_id[i] for i, p in rows}
    append_jsonl(
        cache, [{"prompt_sha256": s, "log_odds": a} for s, a in new.items() if s not in have]
    )


def _free_gap(sample: pd.DataFrame, log_odds: np.ndarray) -> list[float]:
    """Return each seed's mean distance from its free-tier scores: a wrong upload is far off."""
    ids = lc.row_ids(sample, HOK_3625)
    gaps = []
    for seed in ot.SEEDS:
        records = read_jsonl(HOK_3625 / f"results/scores-pooled-s{seed}.jsonl")
        free = {r["id"]: r["answer"] for r in records}
        gaps.append(float(np.mean(np.abs(log_odds[:, seed] - [free[i] for i in ids]))))
    return gaps


def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    """Check the written threshold with HOK-2824's criteria. Changes nothing."""
    if replay._sha256(replay.CRITERIA) != CRITERIA_SHA256:
        raise SystemExit("HOK-2824's criteria changed since they were frozen")
    fixed = json.loads((PRIVATE / "threshold.json").read_text())
    cut = float(fixed["threshold"]["probability"])
    sample, head = _held_rows()
    renderer, caches = _renderer(), _caches()
    at_merge = _prompts(sample, caches["merge"], renderer)
    at_head = _prompts(head, caches["final_head"], renderer)
    if any(p is None for p in (*at_merge, *at_head)):
        raise SystemExit("A held-out row has no text; run prepare")
    _seed_0_paid(sample, at_merge)
    merge_odds = _ask(at_merge, args.cap_usd)
    gaps = _free_gap(sample, merge_odds)
    if max(gaps) > MAX_FREE_PAID_GAP:
        raise SystemExit(f"An uploaded seed does not score as it did: mean gaps {gaps}")

    scored = sample[[*KEY, "label", "weight"]].copy()
    scored["merge"] = ot.probability(merge_odds)
    scored["final_head"] = ot.probability(_ask(at_head, args.cap_usd))
    names = ["merge", "final_head"]
    macro, repos = replay._macro(scored, names, args.resamples)
    y, w = scored["label"].to_numpy(), scored["weight"].to_numpy()
    points = {
        name: {
            "top_decile_capture": macro.point({name: 1.0}),
            "ci95": macro.interval({name: 1.0}),
            **ro.at_threshold(y, scored[name].to_numpy(), cut, w),
            **ro.calibration(y, scored[name].to_numpy(), w),
        }
        for name in names
    }

    # C6: HOK-2824's own 300 rows, by the same rule, scored again at their final head.
    order = v2.sample_order(scored["repo"], scored["pr_number"])
    chosen = np.argsort(order, kind="stable")[: replay.REREAD_ROWS]
    second = ot.probability(_ask([at_head[i] for i in chosen], args.cap_usd, again=True))
    reread = ro.flag_agreement(scored["merge"].to_numpy()[chosen], second, cut)
    noise = ro.flag_agreement(scored["final_head"].to_numpy()[chosen], second, cut)

    opened = pd.read_parquet(replay.PRIVATE / "open-rows.parquet")
    no_score = ro.no_score_rates(opened.loc[opened["point"] == "final_head", "error"])
    at = points["final_head"]
    passed = ro.criteria(
        ro.Measured(
            capture=at["top_decile_capture"],
            capture_low=at["ci95"][0],
            merge_capture=points["merge"]["top_decile_capture"],
            flag_rate=at["flag_rate"],
            precision=at["precision"] or 0.0,
            base_rate=at["base_rate"],
            predicted_over_observed=at["predicted_over_observed"],
            ece=at["ece_equal_width"],
            no_score=no_score["no_score"],
            errors=no_score["errors"],
            agreement=reread["agreement"],
        )
    )
    flagged = scored.assign(hit=(scored["final_head"] >= cut) * scored["weight"])
    by_repo = flagged.groupby("repo")[["hit", "weight"]].sum()
    rates = (by_repo["hit"] / by_repo["weight"]).to_numpy()
    return {
        "issue": "HOK-3659",
        "model": ot.MODEL,
        "plan_sha256": fixed["plan_sha256"],
        "criteria_sha256": CRITERIA_SHA256,
        "threshold": fixed["threshold"],
        "rows": int(len(scored)),
        "positives": int(y.sum()),
        "repos": int(scored["repo"].nunique()),
        "repos_in_macro": repos,
        "resamples": args.resamples,
        "points": points,
        "final_head_minus_merge_ci95": macro.interval({"final_head": 1.0, "merge": -1.0}),
        "flag_rate_across_repos": {
            q: float(np.percentile(rates, p))
            for q, p in (("least", 0), ("p25", 25), ("median", 50), ("p75", 75), ("most", 100))
        },
        "no_score": no_score,
        "reread": reread,
        "reread_same_prompt": noise,
        "mean_gap_to_free_tier_by_seed": gaps,
        "criteria": passed,
        "decision": ro.decision(passed),
        "spent_usd": round(spent(PRIVATE), 2),
    }


def main() -> int:
    """Run one step."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    steps = {"prepare": prepare, "upload": upload, "threshold": threshold, "evaluate": evaluate}
    parser.add_argument("step", choices=steps)
    parser.add_argument("--cap-usd", type=float, default=CAP_USD, help="whole issue")
    parser.add_argument("--plan-sha256", default="", help="threshold: the frozen plan's digest")
    parser.add_argument("--resamples", type=int, default=10_000)
    parser.add_argument("--public-out", type=Path, help="pooled numbers, safe for git")
    args = parser.parse_args()
    if args.cap_usd > CAP_USD:
        parser.error(f"the owner's cap is {CAP_USD} USD")
    os.umask(0o077)
    PRIVATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps(steps[args.step](args), indent=2, default=float)
    if args.public_out:
        args.public_out.write_text(text + "\n")
        args.public_out.chmod(0o644)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
