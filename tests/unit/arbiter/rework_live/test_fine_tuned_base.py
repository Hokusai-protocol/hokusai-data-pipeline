"""The fine-tuned model and the daily watch, on a real clone of a repo with two branches."""

# ruff: noqa: F811 - pytest fixtures are imported, then named as arguments

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from src.arbiter.rework_live import scorer, watch
from src.arbiter.rework_live.clones import CloneCache
from tests.unit.arbiter.rework_live.test_fine_tuned import (  # noqa: F401 - no_sdk is a fixture
    AS_OF,
    Client,
    ResolvedPr,
    answer,
    model,
    no_sdk,
    rf,
)
from tests.unit.arbiter.rework_live.test_scorer_base import shas  # noqa: F401 - a fixture


def pull_request(shas, base_ref):
    resolved = ResolvedPr(
        repo="octo/hello", pr_number=5, head_sha=shas["head"], state="OPEN", is_draft=False,
        created_at="2026-01-01T00:00:00Z", base_ref=base_ref, default_branch="main",
        default_branch_sha=shas["main"], author_login="dev", author_type="User", disk_usage_kb=1,
    )  # fmt: skip
    evidence = rf.PrEvidence(
        pr_number=5, created_at="2026-01-01T00:00:00Z", merged_at=None,
        title="T", body="B", head_ref="task",
    )  # fmt: skip
    return resolved, evidence


def text_of(prompt):
    return "".join(chr(t) for t in prompt.tokens if t < 0x110000)


@pytest.mark.parametrize(
    ("base_ref", "base", "reads_the_branch"),
    [("auto/integration", "integration", False), ("main", "main", True)],
)
def test_the_fine_tuned_model_reads_only_the_prs_own_changes(
    shas,
    tmp_path,
    base_ref,
    base,
    reads_the_branch,
):
    resolved, evidence = pull_request(shas, base_ref)
    served = model([Client(answer(-3))] * 3)
    read, seen = served.read, []
    served.read = lambda prompt: seen.append(text_of(prompt)) or read(prompt)
    result = scorer.score_revision(
        resolved, evidence, as_of=AS_OF, clones=CloneCache(tmp_path / "clones"), model=served
    ).result
    assert result["base_sha"] == shas[base]
    assert "this-pr" in seen[0] and ("landed-earlier" in seen[0]) is reads_the_branch


def test_the_watch_rebuilds_a_prompt_from_a_real_clone(shas, tmp_path):
    resolved, evidence = pull_request(shas, "auto/integration")

    async def resolve_pr(repo, number):
        return resolved

    async def capture_evidence(found):
        return evidence

    github = SimpleNamespace(resolve_pr=resolve_pr, capture_evidence=capture_evidence)
    item = {
        "repo": "octo/hello", "pr_number": 5, "as_of": "2026-01-02T00:00:00.000Z",
        "base_sha": shas["integration"], "head_sha": shas["head"],
    }  # fmt: skip
    clones = CloneCache(tmp_path / "clones")
    prompt = asyncio.run(watch.watched_prompt(model([]), item, github, clones))
    assert "this-pr" in text_of(prompt) and "landed-earlier" not in text_of(prompt)
