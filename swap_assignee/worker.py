"""The background worker: runs the changes the web app queues (see jobs.py).

    python -m swap_assignee.worker [--config config.ini]

Uses the same settings as the web app. On the server it runs as its own
service (deploy/user-management-worker.service), and the web app is told
not to run jobs itself with ``SWAP_JOB_WORKER=external``. It needs the
shared database; without it the web app runs its own jobs, so the worker
exits and systemd tries again later.

On stop (a deploy) it finishes the card or stage in hand and puts the job
back in the queue, and the next start carries on from there.
"""
from __future__ import annotations

import argparse
import logging
import os
import signal


def main() -> int:
    parser = argparse.ArgumentParser(prog="swap-assignee-worker", description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config.ini")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    os.environ["SWAP_JOB_WORKER"] = "external"  # read the queue the web app fills

    from .web import create_app

    jobs = create_app(args.config, role="worker").extensions["swap_jobs"]
    runner = jobs["runner"]
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: runner.request_stop())
    logging.getLogger("swap_assignee.worker").info(
        "Worker %s reading queue %s", runner.worker_id, jobs["store"].queue)
    runner.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
