# ruff: noqa: ANN101 - self needs no annotation
"""Shadow pilot for live Rework Risk scoring (HOK-2833).

A scheduled job scores open PRs through the public route, the way a customer
would: ``POST /api/v1/models/rework-risk/predict`` with the head SHA, then polls.
It records what happened to each request and posts nothing anywhere.

    python -m src.arbiter.rework_shadow init --holdout-view PATH --start-at T --days 7
    python -m src.arbiter.rework_shadow run      # one scheduled run
    python -m src.arbiter.rework_shadow report   # pooled numbers over all runs

The config, rows and state live under one private S3 prefix (or a local folder,
for tests and dry runs). The config names the target repos, including HOK-3612's
held-out repos, so it never goes to git. Logs print counts only: no repo name,
PR number, head SHA or PR text, so a held-out repo cannot be identified from them.

Provider cost is not in the route's response. The spend cap counts every
accepted request at a conservative estimate; the true cost is joined later from
the inference log ids.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

import httpx
import numpy as np

PILOT = "hok-2833"
MODEL_PATH = "/api/v1/models/rework-risk"
GITHUB_GRAPHQL = "https://api.github.com/graphql"
HOKUSAI_ARM = "hokusai"
HOLDOUT_ARM = "holdout"
POLL_SECONDS = 5.0
POLL_LIMIT_SECONDS = 600.0
WORKERS = 4

# Outcomes of one request, as recorded.
SCORED, ABSTAINED, FAILED, REFUSED, TIMED_OUT = (
    "scored",
    "abstained",
    "failed",
    "refused",
    "timed_out",
)
_ELIGIBILITY_REASONS = frozenset({"repository_too_large", "pr_not_open", "private_repository"})
_ERROR_CODE = re.compile(r"(?:[a-z][a-z0-9_]{0,63}|transport:[A-Za-z]{1,64})")


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class Target:
    """One repo to watch, its arm, and the share of its open PRs to score."""

    repo: str
    arm: str
    sample: float = 1.0


@dataclass(frozen=True)
class Config:
    """The pilot's settings, read from the private prefix at every run."""

    api_base: str
    start_at: datetime
    end_at: datetime
    targets: tuple[Target, ...]
    # Provider spend cap per arm, so a held-out backlog cannot starve our own PRs.
    max_provider_usd: Mapping[str, float] = field(
        default_factory=lambda: {HOKUSAI_ARM: 10.0, HOLDOUT_ARM: 40.0}
    )
    estimated_usd_per_request: float = 0.06
    max_requests_per_run: int = 60
    max_heads_per_pr: int = 3
    active_days: int = 7
    skip_drafts: bool = True

    @classmethod
    def parse(cls, raw: Mapping[str, Any]) -> Config:  # noqa: ANN102
        """Build a config from its JSON form; unknown keys are refused."""
        known = set(cls.__dataclass_fields__)
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"Unknown config keys: {sorted(unknown)}")
        targets = tuple(Target(**t) for t in raw["targets"])
        for t in targets:
            if t.arm not in (HOKUSAI_ARM, HOLDOUT_ARM) or not 0 < t.sample <= 1:
                raise ValueError("Each target needs a known arm and a sample in (0, 1]")
        return cls(
            **{
                **raw,
                "start_at": _parse_time(raw["start_at"]),
                "end_at": _parse_time(raw["end_at"]),
                "targets": targets,
            }
        )


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(stamp: datetime) -> str:
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sample_order(repo: str, pr_number: int) -> float:
    """Return a PR's fixed place in [0, 1); a PR is sampled when it falls below the share."""
    digest = hashlib.sha256(f"{PILOT}:{repo.casefold()}#{pr_number}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


# --------------------------------------------------------------------------- storage


class Store(Protocol):
    """Where the config, rows and state live."""

    def read(self, name: str) -> bytes | None: ...

    def write(self, name: str, data: bytes) -> None: ...

    def names(self, prefix: str) -> list[str]: ...


@dataclass
class LocalStore:
    """A folder, for tests and dry runs."""

    root: Path

    def read(self, name: str) -> bytes | None:
        path = self.root / name
        return path.read_bytes() if path.exists() else None

    def write(self, name: str, data: bytes) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def names(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.exists():
            return []
        return sorted(str(p.relative_to(self.root)) for p in base.rglob("*") if p.is_file())


@dataclass
class S3Store:
    """A private S3 prefix such as ``s3://bucket/arbiter-shadow/hok-2833/``."""

    bucket: str
    prefix: str
    client: Any = None

    @classmethod
    def from_uri(cls, uri: str) -> S3Store:  # noqa: ANN102
        """Parse ``s3://bucket/prefix``."""
        import boto3

        bucket, _, prefix = uri.removeprefix("s3://").partition("/")
        return cls(bucket=bucket, prefix=prefix.rstrip("/") + "/", client=boto3.client("s3"))

    def read(self, name: str) -> bytes | None:
        try:
            found = self.client.get_object(Bucket=self.bucket, Key=self.prefix + name)
        except self.client.exceptions.NoSuchKey:
            return None
        return found["Body"].read()

    def write(self, name: str, data: bytes) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=self.prefix + name,
            Body=data,
            ServerSideEncryption="AES256",
        )

    def names(self, prefix: str) -> list[str]:
        names = []
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self.prefix + prefix
        )
        for page in pages:
            names.extend(o["Key"].removeprefix(self.prefix) for o in page.get("Contents", []))
        return sorted(names)


def open_store(location: str) -> Store:
    """Return the store a location names: ``s3://...`` or a local folder."""
    if location.startswith("s3://"):
        return S3Store.from_uri(location)
    return LocalStore(Path(location).expanduser())


@dataclass
class State:
    """What earlier runs did: the heads already requested and the estimated spend."""

    requested: dict[str, str] = field(default_factory=dict)  # head key -> run id
    estimated_usd: dict[str, float] = field(default_factory=dict)  # per arm

    @classmethod
    def load(cls, store: Store) -> State:  # noqa: ANN102
        """Read the state, or start empty."""
        raw = store.read("state.json")
        return cls(**json.loads(raw)) if raw else cls()

    def save(self, store: Store) -> None:
        """Write the state."""
        payload = {"requested": self.requested, "estimated_usd": self.estimated_usd}
        store.write("state.json", json.dumps(payload, sort_keys=True).encode())

    def heads_for(self, repo: str, pr_number: int) -> int:
        """Return how many heads of a PR were already requested."""
        prefix = f"{repo.casefold()}#{pr_number}@"
        return sum(1 for key in self.requested if key.startswith(prefix))


def head_key(repo: str, pr_number: int, head_sha: str) -> str:
    """Identify one revision of one PR."""
    return f"{repo.casefold()}#{pr_number}@{head_sha}"


# --------------------------------------------------------------------------- discovery


@dataclass(frozen=True)
class OpenPr:
    """An open PR as GitHub lists it: identity and state only, never its text."""

    repo: str
    arm: str
    pr_number: int
    head_sha: str
    is_draft: bool
    is_bot: bool
    updated_at: datetime


OPEN_PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $cursor,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes { number isDraft updatedAt headRefOid author { login __typename } }
    }
  }
}
"""

GraphQL = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]


def github_graphql(client: httpx.Client, token: str) -> GraphQL:
    """Return a GraphQL caller with the pilot's GitHub token."""

    def run(query: str, variables: Mapping[str, Any]) -> Mapping[str, Any]:
        response = client.post(
            GITHUB_GRAPHQL,
            json={"query": query, "variables": dict(variables)},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        response.raise_for_status()
        return response.json()

    return run


def open_prs(target: Target, since: datetime, graphql: GraphQL, max_pages: int = 5) -> list[OpenPr]:
    """List a repo's open PRs updated since ``since``, newest first."""
    owner, name = target.repo.split("/", 1)
    found: list[OpenPr] = []
    cursor = None
    for _ in range(max_pages):
        data = graphql(OPEN_PRS_QUERY, {"owner": owner, "name": name, "cursor": cursor})
        pulls = ((data.get("data") or {}).get("repository") or {}).get("pullRequests") or {}
        for node in pulls.get("nodes") or []:
            updated = _parse_time(node["updatedAt"])
            if updated < since:
                return found
            author = node.get("author") or {}
            login = author.get("login") or ""
            found.append(
                OpenPr(
                    repo=target.repo,
                    arm=target.arm,
                    pr_number=int(node["number"]),
                    head_sha=node["headRefOid"],
                    is_draft=bool(node.get("isDraft")),
                    is_bot=author.get("__typename") == "Bot" or login.endswith("[bot]"),
                    updated_at=updated,
                )
            )
        info = pulls.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        cursor = info.get("endCursor")
    return found


def candidates(
    prs: Iterable[OpenPr], targets: Mapping[str, Target], state: State, config: Config
) -> tuple[list[OpenPr], Counter]:
    """Return the PRs to score this run, in order, and why the others were skipped."""
    skipped: Counter = Counter()
    chosen = []
    for pr in prs:
        target = targets[pr.repo]
        if config.skip_drafts and pr.is_draft:
            skipped["draft"] += 1
        elif pr.is_bot:
            skipped["bot"] += 1
        elif sample_order(pr.repo, pr.pr_number) >= target.sample:
            skipped["not_sampled"] += 1
        elif head_key(pr.repo, pr.pr_number, pr.head_sha) in state.requested:
            skipped["already_requested"] += 1
        elif state.heads_for(pr.repo, pr.pr_number) >= config.max_heads_per_pr:
            skipped["head_limit"] += 1
        else:
            chosen.append(pr)
    # Our own repos first (small and always scored), then a fixed order that
    # spreads the run across held-out repos instead of exhausting one.
    chosen.sort(key=lambda p: (p.arm != HOKUSAI_ARM, sample_order(p.repo, p.pr_number)))
    return chosen, skipped


# --------------------------------------------------------------------------- scoring


@dataclass
class Scorer:
    """Calls the public route as a customer would."""

    client: httpx.Client
    api_base: str
    api_key: str
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    poll_limit_seconds: float = POLL_LIMIT_SECONDS

    def _call(self, method: str, url: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        response = self.client.request(
            method,
            url,
            json=body,
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=60,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        return response.status_code, payload if isinstance(payload, dict) else {}

    def score(self, pr: OpenPr, now: Callable[[], datetime]) -> dict[str, Any]:
        """Request a score for one revision and wait for it. Returns the row to record."""
        row: dict[str, Any] = {
            "pilot": PILOT,
            "arm": pr.arm,
            "repo": pr.repo,
            "pr_number": pr.pr_number,
            "head_sha": pr.head_sha,
            "requested_at": _iso(now()),
        }
        started = self.clock()
        inputs = {"repo": pr.repo, "pr_number": pr.pr_number, "expected_head_sha": pr.head_sha}
        try:
            status, body = self._call(
                "POST", f"{self.api_base}{MODEL_PATH}/predict", {"inputs": inputs}
            )
            row["post_status"] = status
            row["accepted"] = status in (200, 202)
            while status == 202 and body.get("poll_url"):
                if self.clock() - started > self.poll_limit_seconds:
                    row["outcome"] = TIMED_OUT
                    break
                self.sleep(float(body.get("retry_after_seconds") or POLL_SECONDS))
                poll = body["poll_url"]
                url = poll if poll.startswith("http") else f"{self.api_base}{poll}"
                status, body = self._call("GET", url)
        except httpx.HTTPError as error:
            row.update(outcome=FAILED, error=f"transport:{type(error).__name__}")
            row.setdefault("accepted", False)
            row["latency_ms"] = int((self.clock() - started) * 1000)
            row["finished_at"] = _iso(now())
            return row
        row["latency_ms"] = int((self.clock() - started) * 1000)
        row["finished_at"] = _iso(now())
        row["final_status"] = status
        row["inference_log_id"] = body.get("inference_log_id")
        row["model_version"] = body.get("model_version")
        if "outcome" in row:
            return row
        result = body.get("result") or {}
        if status == 200 and result.get("score_status") == SCORED:
            row.update(
                outcome=SCORED,
                probability=result.get("probability"),
                risk_band=result.get("risk_band"),
                flagged=result.get("flagged"),
                threshold=result.get("threshold"),
                reader_answer_obtained=result.get("reader_answer_obtained"),
                diff_truncated=result.get("diff_truncated"),
                in_training_set=result.get("in_training_set"),
                as_of=result.get("as_of"),
            )
        elif status == 200 and result.get("score_status") == ABSTAINED:
            row.update(outcome=ABSTAINED, abstention_reason=result.get("abstention_reason"))
        elif row["accepted"]:
            row.update(outcome=FAILED, error=body.get("error") or body.get("last_error"))
        else:
            row.update(outcome=REFUSED, error=body.get("error") or f"http_{status}")
        return row


# --------------------------------------------------------------------------- one run


def run_once(
    store: Store,
    graphql: GraphQL,
    scorer: Scorer,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    log: Callable[[str], None] = print,
    workers: int = WORKERS,
) -> dict[str, Any]:
    """Score this run's PRs, record them, and return a summary of counts only."""
    raw = store.read("config.json")
    if raw is None:
        raise RuntimeError("No config.json under the pilot prefix")
    config = Config.parse(json.loads(raw))
    state = State.load(store)
    started = now()
    summary: dict[str, Any] = {"run_at": _iso(started)}
    if not config.start_at <= started < config.end_at:
        summary["skipped"] = "outside_pilot_window"
        log(json.dumps(summary))
        return summary

    targets = {t.repo: t for t in config.targets}
    since = started - timedelta(days=config.active_days)
    listed: list[OpenPr] = []
    list_failures = 0
    for target in config.targets:
        try:
            listed.extend(open_prs(target, since, graphql))
        except (httpx.HTTPError, KeyError, ValueError):
            list_failures += 1  # counted, never named
    chosen, skipped = candidates(listed, targets, state, config)

    kept: list[OpenPr] = []
    for arm in (HOKUSAI_ARM, HOLDOUT_ARM):
        mine = [p for p in chosen if p.arm == arm]
        remaining = config.max_provider_usd.get(arm, 0.0) - state.estimated_usd.get(arm, 0.0)
        affordable = max(int(remaining / config.estimated_usd_per_request + 1e-9), 0)
        room = config.max_requests_per_run - len(kept)
        take = min(affordable, room, len(mine))
        if len(mine) > take:
            skipped["over_budget" if affordable < room else "run_limit"] += len(mine) - take
        kept.extend(mine[:take])
    chosen = kept

    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(lambda pr: scorer.score(pr, now), chosen))

    run_id = f"{started.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    if rows:
        body = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
        store.write(f"rows/{run_id}.jsonl", body.encode())
    for row in rows:
        state.requested[head_key(row["repo"], row["pr_number"], row["head_sha"])] = run_id
        if row.get("accepted"):
            arm = row["arm"]
            state.estimated_usd[arm] = (
                state.estimated_usd.get(arm, 0.0) + config.estimated_usd_per_request
            )
    state.save(store)

    summary.update(
        targets=len(config.targets),
        list_failures=list_failures,
        open_prs=len(listed),
        skipped=dict(skipped),
        requested=len(rows),
        outcomes=dict(Counter(f"{r['arm']}:{r['outcome']}" for r in rows)),
        estimated_usd={k: round(v, 2) for k, v in state.estimated_usd.items()},
    )
    log(json.dumps(summary, sort_keys=True))
    return summary


# --------------------------------------------------------------------------- report


def read_rows(store: Store) -> list[dict[str, Any]]:
    """Every row of every run."""
    rows = []
    for name in store.names("rows/"):
        data = store.read(name) or b""
        rows.extend(json.loads(line) for line in data.decode().splitlines() if line.strip())
    return rows


def _quantiles(values: Sequence[float]) -> dict[str, float | None]:
    if not values:
        return {"p50": None, "p95": None, "max": None}
    array = np.asarray(values, dtype=float)
    return {
        "p50": float(np.percentile(array, 50)),
        "p95": float(np.percentile(array, 95)),
        "max": float(array.max()),
    }


def _rate(rows: Sequence[Mapping[str, Any]], key: str) -> float | None:
    """Return how often ``key`` is true, over the rows whose model reports it."""
    known = [bool(r[key]) for r in rows if r.get(key) is not None]
    return float(np.mean(known)) if known else None


def _failure_breakdown(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, int | None, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        outcome = row["outcome"]
        if outcome in (SCORED, ABSTAINED):
            continue
        status = row.get("final_status")
        if status is None and outcome == REFUSED:
            status = row.get("post_status")
        error = row.get("error")
        reason = "unknown"
        if (
            isinstance(error, str)
            and not error.startswith("http_")
            and _ERROR_CODE.fullmatch(error)
        ):
            reason = error
        if outcome in (FAILED, TIMED_OUT) or (status is not None and status >= 500):
            category = "operational_failure"
        elif reason in _ELIGIBILITY_REASONS:
            category = "eligibility_rejection"
        elif status == 422 and reason != "unknown":
            category = "validation_rejection"
        else:
            category = "other_refusal"
        groups[(category, status, reason)].append(row)

    return [
        {
            "category": category,
            "http_status": status,
            "reason": reason,
            "requests": len(mine),
            "prs": len({(r["repo"].casefold(), r["pr_number"]) for r in mine}),
            "repos": len({r["repo"].casefold() for r in mine}),
        }
        for (category, status, reason), mine in sorted(
            groups.items(), key=lambda item: (item[0][0], item[0][1] or 0, item[0][2])
        )
    ]


def summarize(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Pooled numbers per arm: no repo, PR or head is named."""
    out: dict[str, Any] = {}
    for arm in sorted({r["arm"] for r in rows}):
        mine = [r for r in rows if r["arm"] == arm]
        outcomes = Counter(r["outcome"] for r in mine)
        scored = [r for r in mine if r["outcome"] == SCORED]
        terminal = [r for r in mine if r["outcome"] in (SCORED, ABSTAINED)]
        n = len(mine)
        # Admission confirms eligibility. Keep legacy successful rows in this denominator.
        eligible = sum(r.get("accepted", r["outcome"] in (SCORED, ABSTAINED)) for r in mine)
        failures = _failure_breakdown(mine)
        failure_counts: Counter[str] = Counter()
        errors: Counter[str] = Counter()
        for group in failures:
            failure_counts[group["category"]] += group["requests"]
            errors[group["reason"]] += group["requests"]
        out[arm] = {
            "requests": n,
            "prs": len({(r["repo"].casefold(), r["pr_number"]) for r in mine}),
            "repos": len({r["repo"].casefold() for r in mine}),
            "outcomes": dict(outcomes),
            "eligible_attempts": eligible,
            "successful_scores": len(scored),
            "eligible_score_rate": len(scored) / eligible if eligible else None,
            "rejected_attempts": outcomes[REFUSED],
            "rejected_prs": len(
                {(r["repo"].casefold(), r["pr_number"]) for r in mine if r["outcome"] == REFUSED}
            ),
            "failure_counts": dict(failure_counts),
            "failure_breakdown": failures,
            "abstention_rate": outcomes[ABSTAINED] / n if n else None,
            "error_rate": (outcomes[FAILED] + outcomes[TIMED_OUT] + outcomes[REFUSED]) / n
            if n
            else None,
            "errors": dict(errors),
            "abstention_reasons": dict(
                Counter(str(r.get("abstention_reason")) for r in mine if r["outcome"] == ABSTAINED)
            ),
            "flag_rate": _rate(scored, "flagged"),
            "mean_probability": float(np.mean([r["probability"] for r in scored]))
            if scored
            else None,
            "reader_answer_rate": _rate(scored, "reader_answer_obtained"),
            "latency_ms_terminal": _quantiles([r["latency_ms"] for r in terminal]),
        }
    return out


def pilot_report(
    rows: Sequence[Mapping[str, Any]], start: datetime | None, end: datetime | None
) -> dict[str, Any]:
    """Summarize requests in the UTC interval [start, end)."""
    selected = []
    timestamps = []
    excluded_without_timestamp = 0
    for row in rows:
        requested_at = row.get("requested_at")
        if requested_at:
            stamp = _parse_time(requested_at)
            if (start is not None and stamp < start) or (end is not None and stamp >= end):
                continue
            timestamps.append(stamp)
        elif start is not None or end is not None:
            excluded_without_timestamp += 1
            continue
        selected.append(row)

    return {
        "window": {
            "start_inclusive": start.isoformat() if start is not None else None,
            "end_exclusive": end.isoformat() if end is not None else None,
            "first_request_at": min(timestamps).isoformat() if timestamps else None,
            "last_request_at": max(timestamps).isoformat() if timestamps else None,
            "excluded_without_timestamp": excluded_without_timestamp,
        },
        **summarize(selected),
    }


# --------------------------------------------------------------------------- init

HOKUSAI_REPOS = ("Hokusai-protocol/hokusai-sdk", "Hokusai-protocol/hokusai-data-pipeline")
HOLDOUT_SAMPLE = 0.2


def pilot_config(
    holdout_repos: Iterable[str], start_at: datetime, days: int, api_base: str
) -> dict[str, Any]:
    """Return the pilot's config: our public repos in full, held-out repos sampled."""
    targets = [{"repo": r, "arm": HOKUSAI_ARM, "sample": 1.0} for r in HOKUSAI_REPOS]
    targets += [
        {"repo": r, "arm": HOLDOUT_ARM, "sample": HOLDOUT_SAMPLE}
        for r in sorted(set(holdout_repos))
    ]
    return {
        "api_base": api_base,
        "start_at": _iso(start_at),
        "end_at": _iso(start_at + timedelta(days=days)),
        "targets": targets,
    }


# --------------------------------------------------------------------------- entry point


def _secret(secret_id: str) -> str:
    import boto3

    return boto3.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"]


def _report_bound(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected an ISO timestamp with a UTC offset") from error
    if stamp.tzinfo is None:
        raise argparse.ArgumentTypeError("expected an ISO timestamp with a UTC offset")
    return stamp.astimezone(timezone.utc)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one phase. The run fails soft: an error is logged by type and exits 0."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("phase", choices=("init", "run", "report"))
    parser.add_argument("--holdout-view", help="init: the HOK-3612 held-out view (parquet)")
    parser.add_argument("--start-at", help="init: when the pilot starts (ISO time)")
    parser.add_argument(
        "--from", dest="report_start", type=_report_bound, help="report: inclusive UTC start"
    )
    parser.add_argument(
        "--until", dest="report_end", type=_report_bound, help="report: exclusive UTC end"
    )
    parser.add_argument("--days", type=int, default=7, help="init: pilot length")
    parser.add_argument("--api-base", default="https://api.hokus.ai", help="init: the API")
    parser.add_argument(
        "--store",
        default=os.getenv("REWORK_SHADOW_STORE", ""),
        help="s3://bucket/prefix or a local folder (env REWORK_SHADOW_STORE)",
    )
    args = parser.parse_args(argv)
    if not args.store:
        parser.error("--store or REWORK_SHADOW_STORE is required")
    store = open_store(args.store)
    if args.phase == "init":
        import pandas as pd

        repos = pd.read_parquet(args.holdout_view, columns=["repo"])["repo"]
        config = pilot_config(repos, _parse_time(args.start_at), args.days, args.api_base)
        Config.parse(config)  # refuse to write a config the run would refuse
        store.write("config.json", json.dumps(config, indent=2).encode())
        arms = Counter(t["arm"] for t in config["targets"])
        print(json.dumps({"written": "config.json", "targets": dict(arms)}))  # noqa: T201
        return 0
    if args.phase == "report":
        start, end = args.report_start, args.report_end
        if start is not None and end is not None and start >= end:
            parser.error("--from must precede --until")
        report = pilot_report(read_rows(store), start, end)
        print(json.dumps(report, indent=2, sort_keys=True))  # noqa: T201
        return 0
    try:
        raw = store.read("config.json")
        api_base = json.loads(raw)["api_base"] if raw else ""
        api_key = os.getenv("REWORK_SHADOW_API_KEY") or _secret(
            os.environ["REWORK_SHADOW_API_KEY_SECRET_ID"]
        )
        token = os.environ["REWORK_RISK_GITHUB_TOKEN"]
        with httpx.Client() as client:
            run_once(
                store,
                github_graphql(client, token),
                Scorer(client=client, api_base=api_base, api_key=api_key),
            )
    except Exception as error:  # noqa: BLE001 - a shadow run never fails loudly or names a repo
        print(json.dumps({"error": type(error).__name__}))  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
