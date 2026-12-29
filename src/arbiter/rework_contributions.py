"""Hand contributed PRs to a Rework Risk training run, or take them back (HOK-3646).

Run ``python -m src.arbiter.rework_contributions`` in the API's container, which has the
database and the training bucket::

    export --run <snapshot_id>    just before that run starts; safe to repeat
    release --run <snapshot_id>   if that run did not train after all
    purge                         retry deletions for withdrawn grants

Prints counts only.
"""

import argparse
import asyncio
import json

from src.api.services.rework_risk import get_rework_risk_service
from src.api.services.rework_training import TrainingError


def main() -> None:
    """Run one command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "release"):
        commands.add_parser(name).add_argument("--run", required=True)
    commands.add_parser("purge")
    args = parser.parse_args()
    training = get_rework_risk_service().training
    work = (
        training.purge() if args.command == "purge" else getattr(training, args.command)(args.run)
    )
    try:
        print(json.dumps(asyncio.run(work), sort_keys=True))  # noqa: T201 - counts only
    except TrainingError as error:
        raise SystemExit(error.code) from None


if __name__ == "__main__":
    main()
