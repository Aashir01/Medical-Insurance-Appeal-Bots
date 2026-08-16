"""Background worker.

    python -m app.worker            # long-running: process jobs as they arrive
    python -m app.worker --drain    # run everything queued, then exit (CI/cron)
    python -m app.worker --sweep    # enqueue the scheduled sweeps, then drain

Run at least one long-running worker alongside the web process in production;
without it, uploaded denials sit in `uploaded` forever.
"""

from __future__ import annotations

import argparse
import logging
import sys

from app.db import SessionLocal, init_db

# Importing these registers their @handler decorators. Without them the queue
# would reject its own job kinds at enqueue time.
from app.services import maintenance, pipeline  # noqa: F401
from app.services.jobs import drain, enqueue, reclaim_stalled, run_forever

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("worker")

SWEEPS = ("sweep.deadlines", "sweep.follow_ups", "sweep.retention_purge")


def enqueue_sweeps() -> int:
    """Queue the scheduled maintenance jobs. Safe to call repeatedly."""
    queued = 0
    with SessionLocal() as db:
        for kind in SWEEPS:
            # dedupe_key keeps an over-eager cron from stacking duplicates.
            if enqueue(db, kind, {}, dedupe_key=f"{kind}:pending") is not None:
                queued += 1
        db.commit()
    logger.info("Queued %d sweep job(s)", queued)
    return queued


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Appeals background worker")
    parser.add_argument("--drain", action="store_true", help="Run queued jobs and exit")
    parser.add_argument("--sweep", action="store_true", help="Enqueue scheduled sweeps")
    parser.add_argument("--limit", type=int, default=500, help="Max jobs when draining")
    args = parser.parse_args(argv)

    init_db()

    if args.sweep:
        enqueue_sweeps()

    if args.drain or args.sweep:
        with SessionLocal() as db:
            reclaim_stalled(db)
            processed = drain(db, limit=args.limit)
        logger.info("Processed %d job(s)", processed)
        return 0

    run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
