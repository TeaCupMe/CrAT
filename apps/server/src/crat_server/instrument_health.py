"""Q3 infrastructure incidents. K2 serializes all changes on the bench row."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts import api, staff
from crat_contracts.common import Contract
from crat_contracts.hardware import GpioLink, HardwareProfile

from .content import Content
from .rest import ApiProblem

FAILURE_LIMIT = 3
CLEAR = staff.FailureCounter(failures=0, quarantined=False, last_failure=None)


class Health(Contract):
    bench: staff.FailureCounter = CLEAR
    instruments: dict[str, staff.FailureCounter] = {}

    def view(self, bench: UUID, hardware: HardwareProfile) -> staff.BenchHealth:
        return staff.BenchHealth(
            schema_version="1.0",
            bench_id=bench,
            failure_limit=FAILURE_LIMIT,
            **self.bench.model_dump(),
            instruments=tuple(
                staff.InstrumentCounter(
                    instrument=name, **self.instruments.get(name, CLEAR).model_dump()
                )
                for name in sorted(hardware.instruments)
            ),
        )

    def effective(self, body: api.Heartbeat) -> api.Heartbeat:
        # Preserve the original K2 heartbeat for checking the claimed instrument list.
        # Mask server-blocked instruments only when computing routable channels.
        if self.bench.quarantined:
            return body.model_copy(update={"state": "FAULTED"})
        if not self.instruments:
            return body
        devices = tuple(
            item.model_copy(update={"status": "FAILED"})
            if self.instruments.get(item.instrument, CLEAR).quarantined
            else item
            for item in body.instruments
        )
        state = body.state
        if state == "READY" and not any(d.status == "AVAILABLE" for d in devices):
            state = "FAULTED"
        return body.model_copy(update={"instruments": devices, "state": state})

    def save(self, db: Connection, key: UUID) -> None:
        db.execute(
            text("UPDATE runner_benches SET faults=CAST(:state AS jsonb) WHERE bench_id=:id"),
            {"state": self.model_dump_json(), "id": key},
        )

    def failed(self, code: str, instrument: str | None, *, critical: bool) -> "Health":
        old = self.instruments.get(instrument, CLEAR) if instrument else self.bench
        if old.quarantined:
            return self
        current = staff.FailureCounter(
            failures=old.failures + 1,
            quarantined=critical or old.failures + 1 >= FAILURE_LIMIT,
            last_failure=staff.FailureRecord(code=code, at=datetime.now(UTC)),
        )
        if instrument:
            return Health(bench=self.bench, instruments=self.instruments | {instrument: current})
        return Health(bench=current, instruments=self.instruments)

    def recovered(self, used: set[str], *, diagnosis: bool = False) -> "Health":
        def reset(counter: staff.FailureCounter) -> staff.FailureCounter:
            if counter.quarantined and not diagnosis:
                return counter
            return counter.model_copy(update={"failures": 0, "quarantined": False})

        return Health(
            bench=reset(self.bench),
            instruments={
                name: reset(value) if name in used else value
                for name, value in self.instruments.items()
                if name in used or not diagnosis
            },
        )

    def heartbeat(self, body: api.Heartbeat, hardware: HardwareProfile) -> "Health":
        # No event ID exists for repeated diagnostic heartbeats. A failed check
        # latches immediately, and identical observations cannot increment it.
        state = self
        for entry in body.instruments:
            if entry.instrument in hardware.instruments and (
                entry.status == "FAILED"
                or (
                    entry.status != "AVAILABLE"
                    and self.instruments.get(entry.instrument, CLEAR).failures > 0
                    and body.state == "READY"
                )
            ):
                state = state.failed("SELF_TEST_FAILED", entry.instrument, critical=True)
        if (body.self_test == "FAILED" or body.state == "FAULTED") and not any(
            i.status == "FAILED" and i.instrument in hardware.instruments for i in body.instruments
        ):
            state = state.failed("SELF_TEST_FAILED", None, critical=True)
        return state


def failure(
    db: Connection, bench: UUID, hardware: HardwareProfile, health: Health, body: api.RunFailure
) -> None:
    if body.instrument is not None and body.instrument not in hardware.instruments:
        raise ApiProblem(422, "validation_error")
    # No hardware attribution for an invalid image or an unspecified execution error.
    if body.code == "INVALID_FILE" or (body.code == "EXECUTION_FAILED" and not body.instrument):
        return
    updated = health.failed(
        body.code, body.instrument, critical=body.code in ("SELF_TEST_FAILED", "RECOVERY_FAILED")
    )
    if updated != health:
        updated.save(db, bench)


def successful_run(db: Connection, bench: UUID, used: set[str]) -> None:
    state = db.scalar(
        text("SELECT faults FROM runner_benches WHERE bench_id=:bench"), {"bench": bench}
    )
    if state:
        health = Health.model_validate(state)
        updated = health.recovered(used)
        if health != updated:
            updated.save(db, bench)


def confirm(
    db: Connection, bench: UUID, operation: UUID, profile: UUID, body: api.Heartbeat, health: Health
) -> bool:
    """Only a fresh, complete diagnostic requested by an authorized engineer clears locks."""
    if not health.bench.failures and not any(i.failures for i in health.instruments.values()):
        return True
    authorized = db.scalar(
        text("""
        SELECT 1 FROM bench_operations o JOIN runner_benches b USING(bench_id)
        JOIN lab_members m ON m.lab_id=b.lab_id AND m.staff_id=o.actor_id
        WHERE o.id=:operation AND b.bench_id=:bench AND o.status='RUNNING'
          AND m.roles && ARRAY['admin','engineer'] FOR SHARE OF m
    """),
        {"operation": operation, "bench": bench},
    )
    if not authorized:
        return False
    hardware = HardwareProfile.model_validate(Content(db).version(profile).document_jsonb)
    reported = {i.instrument: i for i in body.instruments if i.status == "AVAILABLE"}
    if any(
        name not in reported or reported[name].driver != driver.driver
        for name, driver in hardware.instruments.items()
    ):
        return False
    # Runners can report a subset of GPIO lines. Require programming and reset
    # and at least one routed channel on every affected instrument. Assignment
    # still checks every channel needed by each scenario separately.
    usable: set[str] = set()
    for endpoint, links in hardware.connections.items():
        for link in links:
            channel = link.channel if isinstance(link, GpioLink) else endpoint
            if channel in reported[link.instrument].channels:
                usable.add(link.instrument)
            elif endpoint in ("SWD", "NRST"):
                return False
    if any(
        name not in usable
        for name, counter in health.instruments.items()
        if counter.failures and name in hardware.instruments
    ):
        return False
    health.recovered(set(hardware.instruments), diagnosis=True).save(db, bench)
    return True
