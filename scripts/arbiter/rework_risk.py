#!/usr/bin/env python3
"""Fit or score with a Rework Risk model, or check a repo against its training data.

``score`` takes either model. ``--model`` ending in ``.json`` is the fine-tuned model's manifest,
the one the live API serves (HOK-3719, HOK-3722). Anything else is a fitted
``rework-risk/0.2.0`` file, which scores public repos only.

``overlap`` checks repos against the fine-tuned model's training list. It prints how many were
trained on and names only the others, so it never lists a training repo.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.arbiter import rework_report_scoring as fine_tuned  # noqa: E402
from src.arbiter.rework_model import fit_model, write_artifact  # noqa: E402
from src.arbiter.rework_scoring import score_repository  # noqa: E402

TRAINED_ON = 5  # exit code: the repo is in the model's training data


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
    score.add_argument(
        "--model",
        required=True,
        type=Path,
        help="The fine-tuned model's manifest (.json), or a trusted fitted 0.2.0 file",
    )
    score.add_argument("--from", required=True, dest="start")
    score.add_argument("--until", required=True, dest="end")
    score.add_argument("--cache-dir", required=True, type=Path)
    score.add_argument("--out", required=True, type=Path)
    score.add_argument(
        "--cap-usd",
        required=True,
        type=float,
        help="Fine-tuned: about $0.0026 a PR at list price, reserved exactly. "
        "0.2.0: batch reservation is $0.0375 a reading; allow about 2.3 times expected spend.",
    )
    overlap = commands.add_parser("overlap", help="Check repos against the training data")
    overlap.add_argument("--model", required=True, type=Path, help="The fine-tuned manifest")
    overlap.add_argument("--repo", action="append", default=[], help="owner/name; repeat")
    overlap.add_argument("--repos-file", type=Path, help="One owner/name a line")
    args = parser.parse_args(argv)
    try:
        if args.command == "fit":
            write_artifact(args.out, fit_model(args.dataset, args.answers), model=True)
            return 0
        if args.command == "overlap":
            repos = list(args.repo)
            if args.repos_file:
                repos += [r.strip() for r in args.repos_file.read_text().split() if r.strip()]
            print(json.dumps(fine_tuned.trained_on(args.model, repos)))  # noqa: T201
            return 0
        options = vars(args).copy()
        options.pop("command")
        scorer = (
            fine_tuned.score_repository_fine_tuned
            if fine_tuned.is_fine_tuned(args.model)
            else score_repository
        )
        return 0 if scorer(**options) else 2
    except fine_tuned.TrainingOverlapError as exc:
        parser.exit(TRAINED_ON, f"Scoring refused: {exc}\n")
    except (ValueError, OSError, KeyError) as exc:
        if args.command == "fit":
            parser.exit(1, f"Fitting failed ({type(exc).__name__}). Check development inputs.\n")
        parser.exit(1, f"Scoring failed: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
