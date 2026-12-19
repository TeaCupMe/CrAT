"""One teacher-authorized flash after the automatic cycle. No counter reset on grant."""

from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from crat_contracts import api, staff
from crat_runner.demo import DEMO_LAB_ID, samples
from crat_scenario.hardware import get_platform

from . import pa1
from .rest import ApiProblem

FLASH_LIMIT = 3
LOSS_LIMIT = 5


@dataclass(frozen=True)
class Budget:
    attempt_id: UUID
    status: str
    flash_count: int
    assignment_losses: int
    losses_before: int | None
    flashes_before: int | None
    consumed_by: UUID | None

    @property
    def granted(self) -> bool:
        return self.losses_before is not None

    @property
    def losses(self) -> int:
        if self.consumed_by:
            return 0
        return self.assignment_losses - (self.losses_before or 0)

    @property
    def remaining(self) -> bool:
        if self.granted:
            return self.consumed_by is None and self.flash_count == self.flashes_before
        return self.flash_count < FLASH_LIMIT

    def view(self, db: Connection, lab: UUID) -> staff.RunBudget:
        reason = None
        if self.granted:
            reason = "already_granted"
        elif self.status not in ("TECHNICAL_ERROR", "INCONCLUSIVE"):
            reason = "invalid_status"
        elif lab in (DEMO_LAB_ID, pa1.LAB) or not self._sample(db):
            reason = "not_virtual"
        return staff.RunBudget(
            schema_version="1.0",
            attempt_id=self.attempt_id,
            automatic_limit=1 if lab == pa1.LAB else FLASH_LIMIT,
            flash_count=self.flash_count,
            assignment_limit=1 if lab == pa1.LAB else LOSS_LIMIT,
            assignment_losses=self.assignment_losses,
            extra_granted=self.granted,
            extra_consumed=self.consumed_by is not None,
            extra_assignment_losses=self.losses if self.granted else None,
            can_request_extra=reason is None,
            reason_code=reason,
        )

    def _sample(self, db: Connection) -> bool:
        image, platform = db.execute(
            text("""
            SELECT i.metadata->'firmware'->>'sha256',r.document_jsonb->'target'->>'platform'
            FROM submission_inputs i JOIN assignment_bindings b USING(instance_id,binding_id)
            JOIN published_versions c ON c.id=b.check_version_id
            JOIN published_versions r ON r.id=c.requirements_version_id
            WHERE i.attempt_id=:id
        """),
            {"id": self.attempt_id},
        ).one()
        return any(
            sha256(data).hexdigest() == image for data in samples(get_platform(platform)).values()
        )

    def grant(self, db: Connection, actor: UUID, lab: UUID) -> UUID:
        if not self.view(db, lab).can_request_extra:
            raise ApiProblem(409, "invalid_transition")
        operation_id = uuid4()
        db.execute(
            text("""
            INSERT INTO extra_runs(attempt_id,operation_id,actor_id,losses_before,flashes_before)
            VALUES(:id,:op,:actor,:losses,:flashes)
        """),
            {
                "id": self.attempt_id,
                "op": operation_id,
                "actor": actor,
                "losses": self.assignment_losses,
                "flashes": self.flash_count,
            },
        )
        db.execute(
            text("""
            UPDATE attempts SET status='QUEUED',available_at=clock_timestamp(),feedback=NULL,
            queued_at=clock_timestamp()
            WHERE id=:id
        """),
            {"id": self.attempt_id},
        )
        return operation_id

    def consume(self, db: Connection, run_id: UUID) -> None:
        if self.status != "RUNNING" or not self.remaining or self.losses >= LOSS_LIMIT:
            raise ApiProblem(409, "invalid_transition")
        if self.granted:
            db.execute(
                text("UPDATE extra_runs SET consumed_by=:run WHERE attempt_id=:id"),
                {"run": run_id, "id": self.attempt_id},
            )
        db.execute(
            text("""
            UPDATE attempts SET assignment_losses=0,flash_count=flash_count+1 WHERE id=:id
        """),
            {"id": self.attempt_id},
        )

    def release(self, db: Connection, *, flashed: bool) -> None:
        if self.status != "RUNNING":
            return
        stop = not self.remaining or (not flashed and self.losses + 1 >= LOSS_LIMIT)
        db.execute(
            text("""
            UPDATE attempts SET status=:status,assignment_losses=assignment_losses+:delta,
            available_at=clock_timestamp()+interval '1 second'*:delay WHERE id=:id
        """),
            {
                "id": self.attempt_id,
                "status": "TECHNICAL_ERROR" if stop else "QUEUED",
                "delta": 0 if flashed else 1,
                "delay": 0 if flashed or stop else 2**self.losses,
            },
        )


def load(db: Connection, attempt: UUID, *, lock: bool = False) -> Budget:
    # Take a new statement snapshot after waiting for a concurrent grant.
    if lock:
        db.execute(text("SELECT 1 FROM attempts WHERE id=:id FOR UPDATE"), {"id": attempt})
    row = db.execute(
        text("""
        SELECT a.id,a.status,a.flash_count,a.assignment_losses,e.losses_before,
               e.flashes_before,e.consumed_by
        FROM attempts a LEFT JOIN extra_runs e ON e.attempt_id=a.id WHERE a.id=:id
    """),
        {"id": attempt},
    ).one_or_none()
    if not row:
        raise ApiProblem(404, "not_found")
    return Budget(*row)


def approved(operation: UUID) -> api.Operation:
    return api.Operation(
        schema_version="1.0", id=operation, status="SUCCEEDED", total=1, processed=1
    )
