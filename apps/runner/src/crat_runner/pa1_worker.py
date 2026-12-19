"""PA1 worker for one explicitly selected Moodle attempt. Runs without network access."""

import argparse
import json
from pathlib import Path
from uuid import UUID

from .instruments import DriverError
from .pa1_exchange import ExchangeError, Worker
from .pa1_trial import ready_for_attempt, trial


class _Observer:
    def __init__(self, worker: Worker):
        self.worker = worker

    def prepared(self) -> None:
        self.check()

    def executing(self) -> None:
        self.worker.executing()

    def iteration(self, test: str, number: int) -> None:
        self.check()

    def check(self) -> None:
        self.worker.check()


def run(inbox: Path, outbox: Path, attempt: UUID) -> UUID:
    if not attempt.int or not inbox.is_absolute() or not outbox.is_absolute():
        raise ValueError("Invalid PA1 invocation")
    worker = Worker(inbox, outbox, attempt)
    job = worker.receive(ready=lambda: ready_for_attempt(attempt))
    try:
        if job.attempt_id != attempt or not job.run_id.int or attempt == job.run_id:
            raise ExchangeError("Wrong assignment")
        _, result = trial(
            attempt,
            profile=job.profile,
            image=job.image,
            observer=_Observer(worker),
            run_id=job.run_id,
        )
        worker.complete(result)
    except (OSError, RuntimeError, ValueError):
        worker.fail()
        raise
    return job.run_id


def main() -> int:
    parser = argparse.ArgumentParser(description="Одно разрешённое задание Moodle на PA1")
    parser.add_argument("--attempt-id", type=UUID, required=True)
    parser.add_argument("--inbox", type=Path, default=Path("/var/lib/crat-pa1/inbox"))
    parser.add_argument("--outbox", type=Path, default=Path("/var/lib/crat-pa1/outbox"))
    args = parser.parse_args()
    try:
        run_id = run(args.inbox, args.outbox, args.attempt_id)
    except DriverError as error:
        print(json.dumps({"status": "technical_error", "problem": error.reason}))
        return 1
    except (OSError, ValueError, RuntimeError):
        print(json.dumps({"status": "refused", "problem": "check_approval_and_mailboxes"}))
        return 2
    print(json.dumps({"status": "recorded", "run_id": str(run_id)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
