"""Score a fixed set of public PRs every day, and alert when a score moves (HOK-3719).

Tinker gives the same log-odds each time for the same prompt, so any change means that the
service behind the model changed. That happened once, between 13 and 15 December 2026, for
prompts over about 8,200 tokens. The threshold was set on the later scores. It happened again
between 18 and 19 December 2026 (HOK-3755): each seed moved by up to 0.33 for every prompt, but
the three-seed mean moved by 0.004 on average and no flag changed, so only the set was updated.

``watch_set.json`` names merged PRs at fixed commits, with the prompt hash and the log-odds
each seed gave when the set was made. It holds no PR text: the text is read from GitHub each
time. A prompt that no longer matches its hash is reported apart from a moved score, because
then our own text preparation changed, or the PR was edited.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.arbiter.rework_live.clones import CloneCache, CloneError
from src.arbiter.rework_live.fine_tuned import FineTunedModel, Prompt, ScoreError, alert
from src.arbiter.rework_live.github import GitHubClient, GitHubError
from src.arbiter.rework_live.scorer import change_state

logger = logging.getLogger(__name__)

WATCH_SET = Path(__file__).with_name("watch_set.json")
MAX_CHANGE = 0.02  # log-odds, any seed. HOK-3659 scored 300 prompts twice: none changed.
MIN_COMPARED = 0.5
FIRST_DELAY_SECONDS = 600.0
INTERVAL_HOURS = float(os.getenv("REWORK_RISK_WATCH_HOURS", "24"))


async def watched_prompt(
    model: FineTunedModel, item: dict[str, Any], github: GitHubClient, clones: CloneCache
) -> Prompt:
    """Rebuild one watched PR's prompt from GitHub."""
    resolved = await github.resolve_pr(item["repo"], item["pr_number"])
    evidence = await github.capture_evidence(resolved)

    def build() -> Prompt:
        with clones.locked(resolved.repo) as git_dir:
            # The base commit is an ancestor of the head, so no other branch is needed.
            clones.refresh(resolved.repo, git_dir, (resolved.default_branch,), resolved.pr_number)
            clones.prefetch_diff(git_dir, item["base_sha"], item["head_sha"])
            built = change_state(
                item["repo"],
                evidence,
                item["as_of"],
                git_dir,
                item["base_sha"],
                item["head_sha"],
                private=resolved.is_private,
            )
        if built is None:
            raise ScoreError("empty_diff", retryable=False)
        return model.prompts.build(built.state)

    return await asyncio.to_thread(build)


async def run_watch(
    model: FineTunedModel,
    github: GitHubClient,
    clones: CloneCache,
    watch_set: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Score the set once, alert on any problem, and return counts. Names no PR."""
    watch_set = watch_set or json.loads(WATCH_SET.read_text())
    if watch_set["model_version"] != model.version:
        alert("watch_set", f"The watch set is not for {model.version}")
        return {"compared": 0}
    items = watch_set["items"]
    changes: list[float] = []
    prompts_changed = unavailable = 0
    for item in items:
        try:
            prompt = await watched_prompt(model, item, github, clones)
            reading = await asyncio.to_thread(model.read, prompt)
        except (GitHubError, CloneError, ScoreError) as error:
            logger.warning("rework risk watch: one PR was not scored: %s", error.code)
            unavailable += 1
            continue
        if reading.prompt_sha256 != item["prompt_sha256"]:
            prompts_changed += 1
            continue
        pairs = zip(reading.log_odds, item["log_odds"], strict=True)
        changes.append(max(abs(now - then) for now, then in pairs))
    moved = sum(c > MAX_CHANGE for c in changes)
    summary = {
        "watched": len(items),
        "compared": len(changes),
        "moved": moved,
        "max_change": round(max(changes, default=0.0), 4),
        "prompts_changed": prompts_changed,
        "unavailable": unavailable,
    }
    text = " ".join(f"{k}={v}" for k, v in summary.items())
    logger.info("rework risk watch: %s", text)
    if moved:
        alert("score_change", text)
    if prompts_changed:
        alert("prompt_change", text)
    if len(changes) < MIN_COMPARED * len(items):
        alert("watch_incomplete", text)
    return summary


async def watch_loop(
    load: Callable[[], Any],
    github: GitHubClient,
    clones: CloneCache,
    *,
    first_delay: float = FIRST_DELAY_SECONDS,
    interval_hours: float = INTERVAL_HOURS,
) -> None:
    """Connect the model, then run the watch daily. Does nothing for another model."""
    try:
        model = await asyncio.to_thread(load)
        if isinstance(model, FineTunedModel):
            await asyncio.to_thread(model.seeds.connect)
    except Exception:  # noqa: BLE001 - already reported; a request tries again
        logger.warning("rework risk: the model is not connected yet")
    if interval_hours <= 0:
        return
    await asyncio.sleep(first_delay)
    while True:
        try:
            model = await asyncio.to_thread(load)
            if isinstance(model, FineTunedModel):
                await run_watch(model, github, clones)
        except Exception as error:  # noqa: BLE001 - the watch must outlive one bad day
            alert("watch_failed", type(error).__name__)
        await asyncio.sleep(interval_hours * 3600)
