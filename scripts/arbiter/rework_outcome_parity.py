#!/usr/bin/env python3
# ruff: noqa: S311 - random test histories, not cryptography
"""Compare ``src/arbiter/rework_outcome.py`` with the SDK's labeller on random histories.

Needs node and a built hokusai-sdk::

    python scripts/arbiter/rework_outcome_parity.py --sdk ../hokusai-sdk --repos 400

All text is made up. Exits 1 and prints the first history the two disagree on.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter import rework_outcome as ro  # noqa: E402

REPO = "Acme/web.app"
DAY = 86_400
START = 1_750_000_000

NODE = """
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const { collectFixEvents, detectCandidates } = await import(pathToFileURL(process.argv[1]));
const cases = JSON.parse(readFileSync(0, 'utf8'));
const out = cases.map((c) => {
  const { candidates } = detectCandidates({
    repo: c.repo, originals: c.prs, events: collectFixEvents(c.prs, c.commits),
    crossReferences: new Map(c.refs.map(([n, refs]) => [n, refs])), issues: new Map(),
    envelope: {},
  });
  return [...new Set(candidates.filter((x) => x.status === 'accepted'
    && ['revert', 'repair_reference'].includes(x.proxy) && x.lag_seconds <= 30 * 86400)
    .map((x) => Number(x.original.pr_url.split('/').at(-1))))].sort((a, b) => a - b);
});
process.stdout.write(JSON.stringify(out));
"""


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(rng: random.Random) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(40))


def _title(rng: random.Random, prior: list[ro.MergedPr]) -> str:
    pr = rng.choice(prior) if prior else None
    options = [
        "Add thing",
        "fix: crash",
        "[web] Fixed #9 -- x",
        "hotfix(api)!: y",
        "Bug fix z",
        "Bump lib",
        "Backport: thing",
        "[1.x] cherry-pick thing",
        "prefix the names",
    ]
    if pr:
        options += [
            f'Revert "{pr.title} (#{pr.number})"',
            f'[ci] revert "{pr.title}"',
            f'Revert "Revert "{pr.title}""',
            f"Reland #{pr.number}",
            f"Fix regression from #{pr.number}",
            f'Fixed #3 -- Reverted "{pr.title}"',
        ]
    return rng.choice(options)


def _body(rng: random.Random, prior: list[ro.MergedPr]) -> str:
    lines = [
        rng.choice(
            [
                "",
                "Some words.",
                "\t",
                "See other/repo#1",
                "due to merge conflict",
                "due to breaks trunk",
                "(cherry picked from commit abcdef1234)",
            ]
        )
    ]
    for pr in rng.sample(prior, min(len(prior), rng.choice([0, 0, 1, 1, 2]))):
        sha = pr.merge_sha[: rng.choice([7, 12, 40])]
        lines.append(
            rng.choice(
                [
                    f"This reverts commit {sha}.",
                    f"Reverts {REPO.lower()}#{pr.number}",
                    f"Reverted https://github.com/{REPO}/pull/{pr.number}"
                    f" on behalf of x due to depends on y",
                    f"Regression in {sha}",
                    f"broken since the change in #{pr.number}",
                    f"Broken\u00a0since #{pr.number}",
                    f"a crash introduced by #{pr.number}",
                    f"caused by https://github.com/{REPO}/pull/{pr.number}",
                    f"Builds on #{pr.number}",
                    f"This bug. From #{pr.number}",
                    f"regressed in {REPO}#{pr.number}",
                    f"see {sha}",
                ]
            )
        )
    return rng.choice(["\n", "\r\n"]).join(lines)


def history(rng: random.Random) -> tuple[list, list, dict]:
    """Return one made-up repo: merged PRs, revert commits and issues."""
    prs: list[ro.MergedPr] = []
    clock = START
    issues: dict[int, list] = {n: [] for n in (900, 901, 902)}
    for number in range(1, rng.randint(4, 14)):
        clock += rng.choice([0, 1, 3600, DAY, 6 * DAY, 20 * DAY])
        prs.append(
            ro.MergedPr(
                number,
                clock,
                _sha(rng),
                _sha(rng),
                _title(rng, prs),
                _body(rng, prs),
                tuple(
                    rng.sample(
                        ["bug", "docs", "type: fix", "kind/bug", "bugfix"], rng.choice([0, 0, 1])
                    )
                ),
                tuple(rng.sample(sorted(issues), rng.choice([0, 0, 1, 2]))),
                rng.choice(["dev", "dev", "dev", "dependabot[bot]", "renovate-bot", None]),
            )
        )
    for posts in issues.values():
        for _ in range(rng.randint(0, 5)):
            pr = rng.choice(prs)
            posts.append(
                (pr.merged_epoch + rng.choice([-5, 0, 5, DAY]), f"Broken by #{pr.number}?")
            )
    commits = []
    for _ in range(rng.randint(0, 3)):
        pr = rng.choice(prs)
        landed = rng.random() < 0.3
        commits.append(
            ro.RevertCommit(
                rng.choice(prs).merge_sha if landed else _sha(rng),
                pr.merged_epoch + rng.choice([9, DAY]),
                f'Revert "{pr.title} (#{pr.number})"',
                _body(rng, [pr]),
            )
        )
    return prs, commits, {n: ro.IssueText(tuple(p)) for n, p in issues.items()}


def for_sdk(prs: list, commits: list, issues: dict) -> dict:
    """Write one history as the SDK's records."""
    refs = {}
    for pr in prs:
        first = {}
        for number, issue in issues.items():
            stamps = [
                at
                for at, text in issue.posts
                if pr.number in {n for n, _ in ro.cited_numbers(text, REPO)}
            ]
            if stamps:
                first[number] = min(stamps)
        refs[pr.number] = [
            {"createdAtEpoch": at, "url": f"https://github.com/{REPO}/issues/{n}"}
            for n, at in first.items()
        ]
    return {
        "repo": REPO,
        "prs": [
            {
                "repo": REPO,
                "pr_number": pr.number,
                "merged_at": _iso(pr.merged_epoch),
                "pr_url": f"https://github.com/{REPO}/pull/{pr.number}",
                "merge_sha": pr.merge_sha,
                "landed_sha": pr.merge_sha,
                "head_sha": pr.head_sha,
                "base_sha": "0" * 40,
                "labels": pr.labels,
                "closing_issues": pr.closing_issues,
                "title": pr.title,
                "body": pr.body,
                "author_login": pr.author_login,
                "relanded_merge_shas": [],
            }
            for pr in prs
        ],
        "commits": [
            {"sha": c.sha, "parents": [], "epoch": c.epoch, "subject": c.subject, "body": c.body}
            for c in commits
        ],
        "refs": list(refs.items()),
    }


def main() -> None:
    """Compare both labellers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk", type=Path, required=True)
    parser.add_argument("--repos", type=int, default=400)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    rng = random.Random(args.seed)
    cases = [history(rng) for _ in range(args.repos)]
    module = (args.sdk / "packages/scan/dist/corpus/corrective.js").resolve(strict=True)
    done = subprocess.run(  # noqa: S603
        ["node", "--input-type=module", "-e", NODE, str(module)],  # noqa: S603, S607
        input=json.dumps([for_sdk(*case) for case in cases]),
        capture_output=True,
        text=True,
        check=True,
    )
    positives = 0
    for (prs, commits, issues), expected in zip(cases, json.loads(done.stdout), strict=True):
        got = sorted(ro.corrected_prs(REPO, prs, commits, issues))
        positives += len(got)
        if got != expected:
            print(json.dumps({"python": got, "sdk": expected}))  # noqa: T201
            for item in (*prs, *commits, *issues.items()):
                print(item)  # noqa: T201
            raise SystemExit(1)
    total = sum(len(prs) for prs, _, _ in cases)
    print(json.dumps({"repos": len(cases), "prs": total, "corrected": positives}))  # noqa: T201


if __name__ == "__main__":
    main()
