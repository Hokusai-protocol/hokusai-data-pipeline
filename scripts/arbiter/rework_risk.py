#!/usr/bin/env python3
"""Fit or score with the frozen Rework Risk 0.2.0 model."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter.rework_model import fit_model, write_artifact  # noqa: E402
from src.arbiter.rework_scoring import score_repository  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    """Run a fitted model operation."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fit = commands.add_parser("fit", help="Fit using only development data and existing readings")
    fit.add_argument("--dataset", required=True, type=Path)
    fit.add_argument("--answers", required=True, type=Path, action="append")
    fit.add_argument("--out", required=True, type=Path)
    score = commands.add_parser("score", help="Score all collected merges in one repository window")
    score.add_argument("--repo", required=True)
    score.add_argument("--visibility", choices=("public", "private"), required=True)
    score.add_argument(
        "--consent",
        type=Path,
        help="Private repo consent JSON: who, repo, when, disclosure_version",
    )
    score.add_argument("--corpus", required=True, type=Path)
    score.add_argument("--model", required=True, type=Path, help="Trusted locally fitted artifact")
    score.add_argument("--from", required=True, dest="start")
    score.add_argument("--until", required=True, dest="end")
    score.add_argument("--cache-dir", required=True, type=Path)
    score.add_argument("--out", required=True, type=Path)
    score.add_argument(
        "--cap-usd",
        required=True,
        type=float,
        help="Batch reservation is $0.0375 per reading. Allow about 2.3 times expected spend.",
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "fit":
            write_artifact(args.out, fit_model(args.dataset, args.answers), model=True)
            return 0
        options = vars(args).copy()
        options.pop("command")
        return 0 if score_repository(**options) else 2
    except (ValueError, OSError, KeyError) as exc:
        if args.command == "fit":
            parser.exit(1, f"Fitting failed ({type(exc).__name__}). Check development inputs.\n")
        parser.exit(1, f"Scoring failed: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
