"""HOK-3613: agent reliability method — raw and adjusted rework rates per coding agent.

Reads the HOK-3612 per-PR leaderboard export (attribution and ``cr-0.2.0``
outcomes) plus per-PR shape features from the corpus, and writes aggregate
statistics only: no PR numbers, repo names or text leave this module.

Method 1.1 (see ``docs/arbiter/hok-3613-agent-reliability-method.md``):

* **Eligible:** merged in the scan window, not a dependency bot, outcome
  resolved at the horizon.
* **Agent group:** PRs with a named-agent attribution, whoever authored them
  (Copilot and Cursor PRs are mostly bot-authored).
* **Several agents:** a PR that several tools marked is an agent PR named
  ``multiple``. It is reported, never ranked, and counts toward no single agent.
* **Comparison group:** unmarked PRs not authored by any bot, without PRs whose
  only mark is one an editor adds by itself. Unmarked means provenance unknown,
  not human.
* **Adjustment:** each agent PR's expected rework is the comparison group's
  rate in the same repo and change-size stratum, shrunk toward the repo rate
  and the repo rate toward the pooled rate. Per repo, the agent's
  observed/expected ratio is pooled across repos with a DerSimonian–Laird
  random-effects model, so no single repo sets an agent's number. The adjusted
  rate is that ratio times the pooled comparison rate.
* **Intervals:** 95% percentile intervals from a bootstrap that resamples
  repos (the unit that clusters outcomes).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

METHOD_VERSION = "agent-reliability-1.1.0"
HORIZONS = (14, 30, 60)
COMPARISON = "unmarked"
MULTIPLE = "multiple"  # several tools marked the PR
UNRELIABLE = "unreliable_marker"  # the only mark is one an editor adds by itself
EXCLUDED_BOT = "excluded_bot"
EXCLUDED_MARKER = "excluded_marker"
EXCLUDED = (EXCLUDED_BOT, EXCLUDED_MARKER)
SHRINK_K = 20.0  # pseudo-PRs used to shrink sparse stratum and repo rates
Z95 = 1.959963984540054


# ---------------------------------------------------------------- loading


def load_export(path: Path) -> pd.DataFrame:
    """One row per PR from the leaderboard export, outcome text-free."""
    rows = []
    with open(path) as fh:
        for line in fh:
            r = json.loads(line)
            a, o = r["attribution"], r["outcomes"]
            row = {
                "repo": r["repo"],
                "pr": r["pr_number"],
                "merged_at": r["merged_at"],
                "dependency_bot": bool(r["dependency_bot"]),
                "bot": bool(r["bot"]),
                "agent": a.get("agent") or COMPARISON,
                "unreliable_marker": a.get("unknownReason") == UNRELIABLE,
                "signals": ",".join(sorted(a.get("signals") or [])),
            }
            for h in HORIZONS:
                out = o.get(str(h)) or {}
                row[f"resolved_{h}"] = out.get("status") == "resolved"
                row[f"rework_{h}"] = bool(out.get("corrective"))
            rows.append(row)
    return pd.DataFrame(rows)


SHAPE_KEYS = {
    "loc_touched": "feature.shape.loc_touched",
    "files_touched": "feature.shape.files_touched",
    "tests_changed": "feature.shape.tests_changed",
    "file_fix_commits_90d": "feature.history.file_fix_commits_90d",
}


def load_shapes(corpus: Path, repos: Iterable[str]) -> pd.DataFrame:
    """Shape features for every PR, bot-authored included, from the corpus."""
    rows = []
    for repo in sorted(set(repos)):
        path = corpus / repo.replace("/", "__") / "features.jsonl.gz"
        if not path.exists():
            continue
        with gzip.open(path, "rt") as fh:
            for line in fh:
                r = json.loads(line)
                f = r.get("features") or {}
                rows.append(
                    {
                        "repo": repo,
                        "pr": r["pr_number"],
                        **{k: f.get(v) for k, v in SHAPE_KEYS.items()},
                    }
                )
    cols = ["repo", "pr", *SHAPE_KEYS]
    return pd.DataFrame(rows, columns=cols).drop_duplicates(["repo", "pr"])


def prepare(export: pd.DataFrame, shapes: pd.DataFrame, window: tuple[str, str]) -> pd.DataFrame:
    """Join shapes, apply the population rules and add stratum keys."""
    df = export.merge(shapes, on=["repo", "pr"], how="left")
    merged = pd.to_datetime(df["merged_at"], utc=True, format="ISO8601")
    lo, hi = (pd.Timestamp(x, tz="UTC") for x in window)
    df = df[(merged >= lo) & (merged < hi) & ~df["dependency_bot"]].copy()
    df["month"] = pd.to_datetime(df["merged_at"], utc=True, format="ISO8601").dt.strftime("%Y-%m")
    # Comparison PRs exclude bots (release and sync bots are not a task mix
    # an agent competes on). Agent PRs keep bot authors: that is the agent.
    # Neither group can hold a PR whose only mark an editor may have added.
    df["group"] = np.select(
        [df["agent"] != COMPARISON, df["bot"], df["unreliable_marker"]],
        [df["agent"], EXCLUDED_BOT, EXCLUDED_MARKER],
        default=COMPARISON,
    )
    df["size"] = size_bucket(df["loc_touched"])
    df["tests"] = df["tests_changed"].map({True: "tests", False: "no_tests"}).fillna("unknown")
    df["hot"] = np.where(
        df["file_fix_commits_90d"].isna(),
        "unknown",
        np.where(df["file_fix_commits_90d"].fillna(0) > 0, "hot", "cold"),
    )
    return df


SIZE_EDGES = (10, 50, 200, 1000)  # lines touched; fixed so months are comparable


def size_bucket(loc: pd.Series) -> pd.Series:
    """Bucket lines touched with fixed edges; missing size is "unknown"."""
    labels = ["xs", "s", "m", "l", "xl"]
    out = pd.cut(loc, bins=[-np.inf, *[e - 0.5 for e in SIZE_EDGES], np.inf], labels=labels)
    return out.astype(object).where(loc.notna(), "unknown")


# ---------------------------------------------------------------- statistics


def wilson(k: float, n: float, z: float = Z95) -> tuple[float | None, float | None]:
    """Wilson score interval for k successes in n trials."""
    if n <= 0:
        return None, None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return float(max(0.0, c - h)), float(min(1.0, c + h))


def expected_rework(df: pd.DataFrame, horizon: int, strata: Sequence[str]) -> pd.Series:
    """Return expected rework per row from the comparison group in the same stratum.

    Stratum rate is shrunk toward the repo rate, and the repo rate toward the
    pooled comparison rate, each with ``SHRINK_K`` pseudo-PRs.
    """
    y = f"rework_{horizon}"
    comp = df[df["group"] == COMPARISON]
    p0 = comp[y].mean()
    repo = comp.groupby("repo")[y].agg(["sum", "count"])
    repo_rate = (repo["sum"] + SHRINK_K * p0) / (repo["count"] + SHRINK_K)
    keys = ["repo", *strata]
    if strata:
        st = comp.groupby(keys)[y].agg(["sum", "count"]).reset_index()
        st["prior"] = st["repo"].map(repo_rate).fillna(p0)
        st["rate"] = (st["sum"] + SHRINK_K * st["prior"]) / (st["count"] + SHRINK_K)
        rate = df[keys].merge(st[[*keys, "rate"]], on=keys, how="left")["rate"].to_numpy()
    else:
        rate = np.full(len(df), np.nan)
    fallback = df["repo"].map(repo_rate).fillna(p0).to_numpy()
    return pd.Series(np.where(np.isnan(rate), fallback, rate), index=df.index)


def dersimonian_laird(log_rr: np.ndarray, var: np.ndarray) -> float:
    """Random-effects pooled log ratio."""
    if len(log_rr) == 0:
        return float("nan")
    w = 1.0 / var
    fixed = np.sum(w * log_rr) / np.sum(w)
    q = np.sum(w * (log_rr - fixed) ** 2)
    c = np.sum(w) - np.sum(w * w) / np.sum(w)
    tau2 = max(0.0, (q - (len(log_rr) - 1)) / c) if c > 0 else 0.0
    w_re = 1.0 / (var + tau2)
    return float(np.sum(w_re * log_rr) / np.sum(w_re))


def pooled_ratio(o: np.ndarray, e: np.ndarray) -> float:
    """Repo-pooled observed/expected ratio (0.5 continuity correction)."""
    keep = e > 0
    o, e = o[keep], e[keep]
    log_rr = np.log((o + 0.5) / (e + 0.5))
    var = 1.0 / (o + 0.5) + 1.0 / (e + 0.5)
    return float(np.exp(dersimonian_laird(log_rr, var)))


@dataclass
class RepoTable:
    """Per (repo, group) counts that every statistic is computed from."""

    table: pd.DataFrame  # columns: repo, group, n, o, e
    comparison_rate: float


def repo_table(df: pd.DataFrame, horizon: int, strata: Sequence[str]) -> RepoTable:
    """Count PRs, observed and expected rework per repo and group at a horizon."""
    d = df[df[f"resolved_{horizon}"] & ~df["group"].isin(EXCLUDED)].copy()
    d["e"] = expected_rework(d, horizon, strata)
    t = (
        d.groupby(["repo", "group"])
        .agg(n=(f"rework_{horizon}", "size"), o=(f"rework_{horizon}", "sum"), e=("e", "sum"))
        .reset_index()
    )
    comp = t[t["group"] == COMPARISON]
    return RepoTable(t, float(comp["o"].sum() / comp["n"].sum()))


def agent_stats(t: pd.DataFrame, comparison_rate: float, group: str) -> dict:
    """Raw rate, repo-pooled ratio and adjusted rate for one group."""
    g = t[t["group"] == group]
    n, o, e = g["n"].sum(), g["o"].sum(), g["e"].sum()
    rr = (
        pooled_ratio(g["o"].to_numpy(float), g["e"].to_numpy(float)) if group != COMPARISON else 1.0
    )
    return {
        "n": int(n),
        "rework": int(o),
        "raw_rate": float(o / n) if n else None,
        "expected": float(e),
        "oe_fixed": float(o / e) if e else None,
        "ratio": rr,
        "adjusted_rate": rr * comparison_rate,
        "repos": int((g["n"] > 0).sum()),
        "top_repo_share": float(g["n"].max() / n) if n else None,
    }


def bootstrap(
    rt: RepoTable, groups: Sequence[str], b: int, seed: int
) -> dict[str, dict[str, np.ndarray]]:
    """Resamples repos with replacement; returns draws per group and statistic."""
    rng = np.random.default_rng(seed)
    t = rt.table
    repos = t["repo"].unique()
    by_repo = dict(tuple(t.groupby("repo")))
    draws = {g: {"raw_rate": [], "ratio": [], "adjusted_rate": []} for g in groups}
    for _ in range(b):
        pick = rng.choice(repos, size=len(repos), replace=True)
        s = pd.concat([by_repo[r] for r in pick], ignore_index=True)
        comp = s[s["group"] == COMPARISON]
        p0 = comp["o"].sum() / comp["n"].sum()
        for g in groups:
            x = s[s["group"] == g]
            if x["n"].sum() == 0:
                for k in draws[g]:
                    draws[g][k].append(np.nan)
                continue
            rr = (
                1.0
                if g == COMPARISON
                else pooled_ratio(x["o"].to_numpy(float), x["e"].to_numpy(float))
            )
            draws[g]["raw_rate"].append(x["o"].sum() / x["n"].sum())
            draws[g]["ratio"].append(rr)
            draws[g]["adjusted_rate"].append(rr * p0)
    return {g: {k: np.asarray(v, float) for k, v in d.items()} for g, d in draws.items()}


def interval(x: np.ndarray) -> list[float | None]:
    """95% percentile interval of bootstrap draws, ignoring NaN."""
    x = x[~np.isnan(x)]
    if len(x) == 0:
        return [None, None]
    lo, hi = np.percentile(x, [2.5, 97.5])
    return [float(lo), float(hi)]


LEADERBOARD_MIN_PRS = 1000
LEADERBOARD_MIN_REWORK = 30
LEADERBOARD_MIN_REPOS = 10


def leaderboard_eligible(s: dict) -> bool:
    """Proposed v1 rule: enough PRs, enough rework events and enough repos."""
    return (
        s["n"] >= LEADERBOARD_MIN_PRS
        and s["rework"] >= LEADERBOARD_MIN_REWORK
        and s["repos"] >= LEADERBOARD_MIN_REPOS
    )


def tied_with(pw: dict, agents: Sequence[str]) -> dict[str, list[str]]:
    """For each agent, the agents whose pairwise ratio interval includes 1."""
    out = {a: [] for a in agents}
    for key, v in pw.items():
        a, b = key.split("/")
        if not v["separated"]:
            out[a].append(b)
            out[b].append(a)
    return {a: sorted(v) for a, v in out.items()}


def tie_groups(stats: dict[str, dict]) -> list[list[str]]:
    """Orders agents by adjusted ratio and chains together any whose intervals overlap.

    Kept to document why the overlap rule is not used: chaining puts agents
    that differ clearly into one group whenever an imprecise agent sits
    between them.
    """
    order = sorted(stats, key=lambda g: stats[g]["ratio"])
    groups: list[list[str]] = []
    hi = -np.inf
    for g in order:
        lo_g, hi_g = stats[g]["ratio_ci"]
        if groups and lo_g <= hi:
            groups[-1].append(g)
            hi = max(hi, hi_g)
        else:
            groups.append([g])
            hi = hi_g
    return groups


def half_width_table(p: float, deff: float, ns: Sequence[int]) -> list[dict]:
    """95% half-width of a rate at sample size n, inflated by a design effect."""
    return [
        {
            "n": int(n),
            "expected_rework": p * n,
            "half_width_binomial": Z95 * np.sqrt(p * (1 - p) / n),
            "half_width_clustered": Z95 * np.sqrt(deff * p * (1 - p) / n),
        }
        for n in ns
    ]


# ---------------------------------------------------------------- report


STRATA_SETS = {
    "repo": [],
    "repo_size": ["size"],
    "repo_size_tests": ["size", "tests"],
    "repo_size_hot": ["size", "hot"],
}
PRIMARY_STRATA = "repo_size"


def analyse(df: pd.DataFrame, b: int = 1000, seed: int = 3613) -> dict:
    """Compute every published statistic for the prepared PR table."""
    agents = sorted(g for g in df["group"].unique() if g not in (COMPARISON, *EXCLUDED))
    groups = [*agents, COMPARISON]
    out: dict = {
        "method_version": METHOD_VERSION,
        "bootstrap": {"draws": b, "seed": seed, "unit": "repo"},
    }

    # Coverage disclosure: same cohort and period as every rate.
    elig = df
    out["coverage"] = {
        "eligible_prs": int(len(elig)),
        "named_agent_prs": int((elig["agent"] != COMPARISON).sum()),
        "unknown_prs": int((elig["agent"] == COMPARISON).sum()),
        "excluded_unmarked_bot_prs": int((elig["group"] == EXCLUDED_BOT).sum()),
        "excluded_unreliable_marker_prs": int((elig["group"] == EXCLUDED_MARKER).sum()),
        "size_known_share": {
            g: float(elig.loc[elig["group"] == g, "size"].ne("unknown").mean()) for g in groups
        },
        "per_agent": {g: int((elig["agent"] == g).sum()) for g in agents},
        "signals": {
            g: elig.loc[elig["agent"] == g, "signals"].value_counts().head(8).astype(int).to_dict()
            for g in agents
        },
    }

    out["horizons"] = {}
    for h in HORIZONS:
        rt = repo_table(df, h, STRATA_SETS[PRIMARY_STRATA])
        stats = {g: agent_stats(rt.table, rt.comparison_rate, g) for g in groups}
        draws = bootstrap(rt, groups, b if h == 30 else max(200, b // 5), seed + h)
        for g in groups:
            stats[g]["raw_wilson"] = list(wilson(stats[g]["rework"], stats[g]["n"]))
            stats[g]["raw_ci"] = interval(draws[g]["raw_rate"])
            stats[g]["ratio_ci"] = interval(draws[g]["ratio"])
            # The adjusted rate is read at the pooled comparison rate, so its
            # interval carries the agent's uncertainty, not the baseline's.
            stats[g]["adjusted_ci"] = [
                None if x is None else x * rt.comparison_rate for x in stats[g]["ratio_ci"]
            ]
            var_binom = stats[g]["raw_rate"] * (1 - stats[g]["raw_rate"]) / stats[g]["n"]
            stats[g]["design_effect"] = (
                float(np.nanvar(draws[g]["raw_rate"]) / var_binom) if var_binom else None
            )
            stats[g]["leaderboard_eligible"] = g != MULTIPLE and leaderboard_eligible(stats[g])
        ranked = [g for g in agents if stats[g]["leaderboard_eligible"]]
        pw = pairwise(draws, ranked)
        hz = {
            "comparison_rate": rt.comparison_rate,
            "agents": stats,
            "overlap_chain_groups": tie_groups({g: stats[g] for g in ranked}),
            "pairwise": pw,
            "tied_with": tied_with(pw, ranked),
        }
        out["horizons"][str(h)] = hz

    # Sensitivity to what is stratified on (30 days, point estimates).
    out["sensitivity_30"] = {}
    for name, strata in STRATA_SETS.items():
        rt = repo_table(df, 30, strata)
        out["sensitivity_30"][name] = {
            g: {
                "ratio": agent_stats(rt.table, rt.comparison_rate, g)["ratio"],
                "oe_fixed": agent_stats(rt.table, rt.comparison_rate, g)["oe_fixed"],
            }
            for g in agents
        }

    # Drift: per month, raw and fixed O/E, and the agent's share of eligible PRs.
    d30 = df[df["resolved_30"] & ~df["group"].isin(EXCLUDED)].copy()
    d30["e"] = expected_rework(d30, 30, STRATA_SETS[PRIMARY_STRATA])
    monthly = {}
    for (m, g), x in d30.groupby(["month", "group"]):
        if len(x) < 1:
            continue
        monthly.setdefault(m, {})[g] = {
            "n": int(len(x)),
            "rework": int(x["rework_30"].sum()),
            "raw_rate": float(x["rework_30"].mean()),
            "oe_fixed": float(x["rework_30"].sum() / x["e"].sum()),
        }
    for row in monthly.values():
        tot = sum(v["n"] for v in row.values())
        for v in row.values():
            v["share"] = v["n"] / tot
    out["monthly_30"] = dict(sorted(monthly.items()))

    # Threshold validation at the pooled agent rate and the median design effect.
    s30 = out["horizons"]["30"]["agents"]
    k = sum(s30[g]["rework"] for g in agents)
    n = sum(s30[g]["n"] for g in agents)
    deffs = [s30[g]["design_effect"] for g in agents if s30[g]["design_effect"]]
    p = k / n
    out["thresholds"] = {
        "pooled_agent_rate": p,
        "median_design_effect": float(np.median(deffs)),
        "table": half_width_table(
            p, float(np.median(deffs)), [20, 100, 250, 500, 1000, 2000, 5000, 10000]
        ),
    }
    return out


def pairwise(draws: dict, agents: Sequence[str]) -> dict:
    """Bootstrap interval of the ratio between two agents' adjusted rates."""
    out = {}
    for i, a in enumerate(agents):
        for bb in agents[i + 1 :]:
            r = draws[a]["ratio"] / draws[bb]["ratio"]
            lo, hi = interval(r)
            out[f"{a}/{bb}"] = {
                "ci": [lo, hi],
                "separated": bool(lo is not None and (lo > 1 or hi < 1)),
            }
    return out


def sha256(path: Path) -> str:
    """Hex SHA-256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line entry point."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--export", type=Path, required=True, help="leaderboard per-PR export (jsonl)")
    ap.add_argument(
        "--corpus",
        type=Path,
        required=True,
        help="corpus root with <owner>__<repo>/features.jsonl.gz",
    )
    ap.add_argument("--snapshot", required=True, help="pinned snapshot id the export belongs to")
    ap.add_argument("--window", nargs=2, default=("2026-04-01", "2026-08-01"))
    ap.add_argument("--bootstrap", type=int, default=1000)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)

    export = load_export(args.export)
    shapes = load_shapes(args.corpus, export["repo"].unique())
    df = prepare(export, shapes, tuple(args.window))
    result = analyse(df, b=args.bootstrap)
    result["inputs"] = {
        "snapshot": args.snapshot,
        "export_sha256": sha256(args.export),
        "window": list(args.window),
        "label_definition": "cr-0.2.0",
        "repos": int(df["repo"].nunique()),
    }
    args.out.write_text(json.dumps(result, indent=1, default=float) + "\n")


if __name__ == "__main__":
    main()
