"""PostgreSQL runner state. An authenticated command holds its bench row until commit."""

import argparse
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from crat_contracts import api
from crat_contracts.attempts import VersionRef
from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_contracts.rest import Audience
from crat_contracts.runs import Run, RunStatus, StudentOrigin, TestOrigin
from crat_scenario.hardware import HardwareError, check_hardware

from . import instrument_health, pa1, run_budget
from .assignment_queue import available_channels, select_attempt
from .authorization import Principal
from .content import Content
from .database import database
from .home_exchange import DEMO_LAB
from .queue_policy import choose_category, priority_limit
from .rest import ApiProblem, negotiate
from .runner_protocol import RegistrationGrant, RunProtocol, check_ready
from .trial_queue import expire_pending, select_trial

type Mode = Literal["virtual", "monitor", "physical"]

TIMING = api.RunnerTiming()
ACTIVE = "status IN ('ASSIGNED','PREPARING','FLASHING','EXECUTING','UPLOADING')"


def now(db: Connection) -> datetime:
    return db.execute(text("SELECT clock_timestamp()")).scalar_one()


def profile_allowed(db: Connection, lab: UUID, profile: UUID, *, trusted: bool = False) -> bool:
    # Console provisioning also uses unscoped service profiles. A staff-owned
    # profile must be shared with the bench's laboratory even on that path.
    return bool(
        db.scalar(
            text("""
        SELECT 1 FROM published_versions p LEFT JOIN staff_content s USING(item_id)
        WHERE p.id=:id AND p.kind='hardware_profile' AND (
            s.visibility='GLOBAL' OR (s.visibility='LABORATORY' AND s.lab_id=:lab)
            OR (s.item_id IS NULL AND :trusted))
    """),
            {"id": profile, "lab": lab, "trusted": trusted},
        )
    )


def issue_invitation(
    db: Connection, bench_id: UUID, lab_id: UUID, profile_id: UUID, *, mode: Mode = "virtual"
) -> str:
    """Provision one fixed mode and profile. Never repurpose another enrollment."""
    if (mode == "physical") != (lab_id == pa1.LAB):
        raise ValueError("Physical mode requires the dedicated PA1 lab")
    if lab_id == DEMO_LAB or not profile_allowed(db, lab_id, profile_id, trusted=True):
        raise ValueError("Expected a non-demo lab and published hardware profile")
    token = token_urlsafe(32)
    issued = db.scalar(
        text("""
        INSERT INTO runner_benches(bench_id,lab_id,profile_id,invite_digest,invite_expires,
            mode,maintenance,name)
        VALUES(:bench,:lab,:profile,:digest,clock_timestamp()+interval '10 minutes',
            :mode,:monitor,:name)
        ON CONFLICT(bench_id) DO UPDATE
        SET invite_digest=excluded.invite_digest,invite_expires=excluded.invite_expires,
            revision=runner_benches.revision+1
        WHERE runner_benches.lab_id=excluded.lab_id AND runner_benches.mode=excluded.mode
          AND runner_benches.profile_id=excluded.profile_id AND runner_benches.token_digest IS NULL
          AND NOT EXISTS (SELECT FROM bench_operations WHERE bench_id=excluded.bench_id
              AND status='PENDING' AND drain_run_id IS NOT NULL)
          AND (runner_benches.invite_expires IS NULL
               OR runner_benches.invite_expires<=clock_timestamp())
        RETURNING bench_id
    """),
        {
            "bench": bench_id,
            "lab": lab_id,
            "profile": profile_id,
            "mode": mode,
            "monitor": mode == "monitor",
            "name": "Контроль PA1"
            if mode == "physical"
            else "Пассивное наблюдение"
            if mode == "monitor"
            else "Виртуальный стенд",
            "digest": sha256(token.encode()).digest(),
        },
    )
    if issued is None:
        raise ValueError("Revoke the old credential first or use a new bench")
    return token


def revoke(db: Connection, bench_id: UUID) -> None:
    # A disconnected runner can still act until its last confirmed deadline.
    # Never free its attempt early when the server revokes its credential.
    if not db.scalar(
        text("""
        UPDATE runner_benches SET invite_digest=NULL,invite_expires=NULL,token_digest=NULL,
            registered_at=NULL,revision=revision+1,heartbeat=NULL,heartbeat_at=NULL,
            monitor_heartbeat=NULL
        WHERE bench_id=:id RETURNING bench_id
    """),
        {"id": bench_id},
    ):
        raise KeyError(bench_id)
    cancel_operation(db, bench_id)


def register(
    db: Connection, request: api.Registration, *, mode: Mode = "virtual"
) -> api.RunnerCredentials:
    bench = (
        db.execute(
            text("""
        SELECT * FROM runner_benches WHERE invite_digest=:digest AND mode=:mode FOR UPDATE
    """),
            {"digest": sha256(request.token.encode()).digest(), "mode": mode},
        )
        .mappings()
        .one_or_none()
    )
    if not bench:
        raise ApiProblem(401, "unauthenticated")
    if mode == "physical":
        if negotiate(request) != "1.1":
            raise ApiProblem(409, "incompatible_version")
        pa1.require_permit(db, bench["bench_id"])
    grant = RegistrationGrant(
        bench["bench_id"],
        Content(db).version(bench["profile_id"]).reference(),
        bench["invite_digest"],
        bench["invite_expires"],
    )
    credentials = grant.exchange(now(db), request)
    db.execute(
        text("""
        UPDATE runner_benches SET invite_digest=NULL,invite_expires=NULL,
           token_digest=:digest,runner_id=:runner,heartbeat=NULL,heartbeat_at=NULL,
           monitor_heartbeat=NULL,
           protocol_version=:protocol,revision=revision+1,registered_at=clock_timestamp()
        WHERE bench_id=:bench
    """),
        {
            "bench": credentials.bench_id,
            "runner": credentials.runner_id,
            "protocol": credentials.protocol_version,
            "digest": sha256(credentials.token.encode()).digest(),
        },
    )
    return credentials


def monitor_heartbeat(
    db: Connection, runner_id: UUID, body: api.MonitorHeartbeat
) -> api.HeartbeatAck:
    """Store only the exact, passive instrument map for this enrollment."""
    negotiate(body)
    row = db.execute(
        text("""
        SELECT b.profile_id,b.protocol_version,p.version_number,p.sha256,p.document_jsonb
        FROM runner_benches b JOIN published_versions p ON p.id=b.profile_id
        WHERE runner_id=:runner AND mode='monitor' AND token_digest IS NOT NULL FOR UPDATE OF b
    """),
        {"runner": runner_id},
    ).one_or_none()
    if not row:
        raise ApiProblem(401, "unauthenticated")
    if row.protocol_version not in body.supported_protocols:
        raise ApiProblem(409, "incompatible_version")
    profile = VersionRef(id=row.profile_id, version=row.version_number, sha256=row.sha256)
    hardware = HardwareProfile.model_validate(row.document_jsonb)
    expected = {name: instrument.driver for name, instrument in hardware.instruments.items()}
    if body.profile != profile or {i.instrument: i.driver for i in body.instruments} != expected:
        raise ApiProblem(409, "profile_mismatch")
    # No paths, device identifiers, versions supplied by the host, or free text.
    snapshot = body.model_dump_json(include={"state", "self_test", "profile", "instruments"})
    db.execute(
        text("""
        UPDATE runner_benches SET monitor_heartbeat=CAST(:body AS jsonb),
           heartbeat_at=clock_timestamp() WHERE runner_id=:runner AND mode='monitor'
    """),
        {"runner": runner_id, "body": snapshot},
    )
    return api.HeartbeatAck(
        schema_version="1.0",
        profile=profile,
        protocol_version=row.protocol_version,
        timing=TIMING,
        action="MAINTENANCE",
    )


def verify(
    db: Connection, audience: Audience, token: str, *, mode: Mode | None = "virtual"
) -> Principal | None:
    if audience != "runner":
        return None
    runner = db.scalar(
        text("""
        SELECT runner_id FROM runner_benches WHERE token_digest=:digest
          AND ((CAST(:mode AS text) IS NULL AND mode<>'physical') OR mode=:mode) FOR UPDATE
    """),
        {"digest": sha256(token.encode()).digest(), "mode": mode},
    )
    return Principal(audience, runner) if runner else None


def finish_drain(db: Connection, run_id: UUID) -> None:
    """Transition to maintenance inside the terminal K2 transaction, keeping all faults."""
    db.execute(
        text("""
        WITH closed AS (
            UPDATE bench_operations o SET status='SUCCEEDED'
            FROM runner_runs r
            WHERE r.id=:run AND o.drain_run_id=r.id AND o.bench_id=r.bench_id
              AND o.status='PENDING' AND o.action='maintenance'
              AND r.status IN ('COMPLETED','FAILED','EXPIRED','CANCELLED')
            RETURNING o.bench_id
        )
        UPDATE runner_benches SET maintenance=true,revision=revision+1
        FROM closed WHERE runner_benches.bench_id=closed.bench_id
    """),
        {"run": run_id},
    )


def _release(db: Connection, run_id: UUID, flashed: bool) -> None:
    finish_drain(db, run_id)
    db.execute(
        text("UPDATE test_requests SET status='FAILED' WHERE id=:id AND status='RUNNING'"),
        {"id": run_id},
    )
    attempt, mode = db.execute(
        text("SELECT attempt_id,mode FROM runner_runs WHERE id=:id"), {"id": run_id}
    ).one()
    if mode == "physical":
        db.execute(
            text("""
            UPDATE attempts SET status='TECHNICAL_ERROR',
            feedback='Физический запуск не завершён. Автоматический повтор запрещён.',
            assignment_losses=assignment_losses+:lost
            WHERE id=:attempt AND status='RUNNING'
        """),
            {"attempt": attempt, "lost": int(not flashed)},
        )
    elif attempt:
        run_budget.load(db, attempt, lock=True).release(db, flashed=flashed)
    db.execute(
        text("""
        UPDATE runner_benches SET heartbeat=NULL,heartbeat_at=NULL
        WHERE bench_id=(SELECT bench_id FROM runner_runs WHERE id=:id)
    """),
        {"id": run_id},
    )


def expire_runs(db: Connection) -> int:
    """May be invoked by the scheduler or opportunistically before selecting work."""
    expire_pending(db)
    pa1.expire_permits(db)
    rows = db.execute(
        text(f"""
        SELECT r.id,r.status FROM runner_runs r JOIN runner_benches b USING(bench_id)
        WHERE {ACTIVE} AND expires_at<=clock_timestamp()
        ORDER BY expires_at LIMIT 100 FOR UPDATE OF b SKIP LOCKED
    """)
    ).all()
    expired = 0
    for row in rows:
        # A renewal or completion may have committed while this sweep was
        # acquiring bench locks. Recheck the deadline after taking the lock.
        if db.scalar(
            text(f"""
            UPDATE runner_runs SET status='EXPIRED'
            WHERE id=:id AND {ACTIVE} AND expires_at<=clock_timestamp() RETURNING id
        """),
            {"id": row.id},
        ):
            _release(db, row.id, row.status not in ("ASSIGNED", "PREPARING"))
            expired += 1
    return expired


@dataclass
class _Pool:
    hardware: HardwareProfile
    registered: set[UUID] = field(default_factory=set[UUID])
    ready: dict[UUID, dict[str, tuple[str, ...]]] = field(
        default_factory=dict[UUID, dict[str, tuple[str, ...]]]
    )


class Capacity:
    """Point-in-time virtual bench counts. Only the claim transaction reserves a bench."""

    def __init__(self, db: Connection, labs: set[UUID]):
        self.pools: dict[UUID, dict[tuple[UUID, str, frozenset[str]], _Pool]] = {}
        if not labs:
            return
        rows = db.execute(
            text(f"""
            SELECT b.bench_id,b.lab_id,b.profile_id,b.protocol_version,b.queue_tags,b.faults,
                   p.version_number,p.sha256,p.document_jsonb,
                CASE WHEN NOT b.maintenance AND b.heartbeat_at + :ttl > statement_timestamp()
                AND NOT EXISTS (
                    SELECT 1 FROM bench_operations WHERE bench_id=b.bench_id
                    AND status IN ('PENDING','RUNNING') AND NOT (action='self_test'
                    AND status='PENDING' AND b.priority_streak>=:quota)
                ) AND NOT EXISTS (
                    SELECT 1 FROM runner_runs WHERE bench_id=b.bench_id AND {ACTIVE}
                ) THEN b.heartbeat END AS health
            FROM runner_benches b JOIN published_versions p ON p.id=b.profile_id
            WHERE b.lab_id=ANY(CAST(:labs AS uuid[])) AND b.token_digest IS NOT NULL
              AND b.mode='virtual'
        """),
            {
                "quota": priority_limit(),
                "labs": list(labs),
                "ttl": timedelta(seconds=TIMING.offline_seconds),
            },
        )
        for row in rows:
            profiles = self.pools.setdefault(row.lab_id, {})
            key = (row.profile_id, row.protocol_version, frozenset(row.queue_tags))
            if key not in profiles:
                profiles[key] = _Pool(HardwareProfile.model_validate(row.document_jsonb))
            pool = profiles[key]
            pool.registered.add(row.bench_id)
            if row.health:
                health = api.Heartbeat.model_validate(row.health)
                if health.profile == VersionRef(
                    id=row.profile_id, version=row.version_number, sha256=row.sha256
                ):
                    effective = instrument_health.Health.model_validate(row.faults).effective(
                        health
                    )
                    channels = available_channels(pool.hardware, effective)
                    if channels:
                        pool.ready[row.bench_id] = channels

    def counts(
        self,
        lab: UUID,
        requirements: HardwareRequirements,
        *,
        phase_journal: bool = False,
        required_tags: frozenset[str] = frozenset(),
    ) -> tuple[int, int]:
        compatible, available = self.match(
            lab, requirements, phase_journal=phase_journal, required_tags=required_tags
        )
        return len(compatible), available

    def trial(
        self,
        lab: UUID,
        profile: UUID,
        bench: UUID | None,
        channels: dict[str, list[str]],
        phases: bool,
    ) -> tuple[set[UUID], int]:
        compatible: set[UUID] = set()
        available = 0
        for (target, protocol, _), pool in self.pools.get(lab, {}).items():
            if profile != target or (phases and protocol != "1.1"):
                continue
            compatible.update(pool.registered & {bench} if bench else pool.registered)
            available += sum(
                all(
                    set(required) <= set(current.get(name, ()))
                    for name, required in channels.items()
                )
                for key, current in pool.ready.items()
                if not bench or key == bench
            )
        return compatible, available

    def match(
        self,
        lab: UUID,
        requirements: HardwareRequirements,
        *,
        phase_journal: bool,
        required_tags: frozenset[str],
    ) -> tuple[set[UUID], int]:
        compatible: set[UUID] = set()
        available = 0
        for (_, protocol, tags), pool in self.pools.get(lab, {}).items():
            if not required_tags <= tags:
                continue
            if phase_journal and protocol != "1.1":
                continue
            try:
                bindings = check_hardware(pool.hardware, requirements)
            except HardwareError:
                continue
            compatible.update(pool.registered)
            available += sum(
                all(b.channel in channels.get(b.instrument, ()) for b in bindings)
                for channels in pool.ready.values()
            )
        return compatible, available


def cancel_operation(db: Connection, bench: UUID) -> None:
    db.execute(
        text("""
        UPDATE bench_operations SET status='FAILED'
        WHERE bench_id=:bench AND status IN ('PENDING','RUNNING') AND drain_run_id IS NULL
    """),
        {"bench": bench},
    )


def diagnostic(db: Connection, bench: UUID) -> UUID | None:
    return db.scalar(
        text("""
        SELECT id FROM bench_operations WHERE bench_id=:bench AND status IN ('PENDING','RUNNING')
    """),
        {"bench": bench},
    )


class Runner:
    def __init__(self, db: Connection, runner_id: UUID):
        self.db = db
        self.id = runner_id
        self.bench = (
            db.execute(text("SELECT * FROM runner_benches WHERE runner_id=:id"), {"id": runner_id})
            .mappings()
            .one()
        )
        self.physical = self.bench["mode"] == "physical"
        if self.bench["mode"] == "monitor" or (self.physical and not self.bench["token_digest"]):
            raise ApiProblem(401, "unauthenticated")
        self.health = instrument_health.Health.model_validate(self.bench["faults"])
        self.profile = Content(db).version(self.bench["profile_id"]).reference()

    def _action(
        self, body: api.Heartbeat
    ) -> Literal["CONTINUE", "SELF_TEST", "RELOAD_PROFILE", "MAINTENANCE"]:
        if body.profile != self.profile:
            return "RELOAD_PROFILE"
        if self.bench["maintenance"]:
            return "MAINTENANCE"
        # The heartbeat that receives the request cannot confirm it. Require a
        # subsequent diagnosis and continue blocking claims until it arrives.
        operation = self.db.execute(
            text("""
            SELECT id,status,action FROM bench_operations WHERE bench_id=:bench
            AND status IN ('PENDING','RUNNING')
        """),
            {"bench": self.bench["bench_id"]},
        ).one_or_none()
        if not operation:
            return "MAINTENANCE" if self.health.bench.quarantined else "CONTINUE"
        if operation.action == "maintenance":
            # A drain leaves the active lease untouched, including final uploads.
            return "CONTINUE"
        if operation.status == "PENDING":
            if self.db.scalar(
                text(f"""
                    SELECT 1 FROM runner_runs WHERE bench_id=:bench AND {ACTIVE}
                """),
                {"bench": self.bench["bench_id"]},
            ):
                return "CONTINUE"
            if operation.action == "self_test" and body.state == "READY":
                available = tuple(i.instrument for i in body.instruments if i.status == "AVAILABLE")
                request = api.Claim(
                    schema_version="1.0", request_id=uuid4(), available_instruments=available
                )
                student = select_attempt(
                    self.db,
                    self.bench["lab_id"],
                    self.profile,
                    body,
                    request,
                    virtual_queue=True,
                    protocol_version=self.bench["protocol_version"],
                    bench_id=self.bench["bench_id"],
                    tags=frozenset(self.bench["queue_tags"]),
                )
                if (
                    student
                    and choose_category(
                        {"DIAGNOSTIC", "STUDENT"}, self.bench["priority_streak"], priority_limit()
                    )
                    == "STUDENT"
                ):
                    return "CONTINUE"
                self.db.execute(
                    text("""
                    UPDATE runner_benches SET priority_streak=
                    CASE WHEN :student THEN priority_streak+1 ELSE 0 END WHERE bench_id=:bench
                """),
                    {"bench": self.bench["bench_id"], "student": student is not None},
                )
            status = "RUNNING"
        elif body.state == "READY" and body.self_test == "PASSED":
            status = (
                "SUCCEEDED"
                if instrument_health.confirm(
                    self.db,
                    self.bench["bench_id"],
                    operation.id,
                    self.profile.id,
                    body,
                    self.health,
                )
                else "FAILED"
            )
        elif body.state == "FAULTED" or body.self_test == "FAILED":
            status = "FAILED"
        else:
            return "SELF_TEST"
        self.db.execute(
            text("UPDATE bench_operations SET status=:status WHERE id=:id"),
            {"id": operation.id, "status": status},
        )
        return "SELF_TEST" if status == "RUNNING" else "CONTINUE"

    def heartbeat(self, body: api.Heartbeat) -> api.HeartbeatAck:
        negotiate(body)
        protocol = self.bench["protocol_version"]
        if protocol not in body.supported_protocols:
            raise ApiProblem(409, "incompatible_version")
        if body.run_id is not None:
            self.load(body.run_id)
        elif body.profile == self.profile:
            hardware = HardwareProfile.model_validate(
                Content(self.db).version(self.profile.id).document_jsonb
            )
            health = self.health.heartbeat(body, hardware)
            if health != self.health:
                health.save(self.db, self.bench["bench_id"])
                self.health = health
        self.db.execute(
            text("""
            UPDATE runner_benches SET heartbeat=CAST(:body AS jsonb),heartbeat_at=clock_timestamp()
            WHERE runner_id=:id
        """),
            {"id": self.id, "body": body.model_dump_json()},
        )
        return api.HeartbeatAck(
            schema_version="1.0",
            profile=self.profile,
            protocol_version=protocol,
            timing=TIMING,
            action=self._action(body),
        )

    def announce(self, body: api.Claim) -> int | None:
        """Make a real outstanding POST visible before serializing lab-wide dispatch."""
        params = {
            "runner": self.id,
            "bench": self.bench["bench_id"],
            "request": body.request_id,
            "body": body.model_dump_json(),
            "heartbeat": self.bench["heartbeat_at"],
        }
        if self.db.scalar(
            text("""
            SELECT 1 FROM runner_claims WHERE runner_id=:runner AND request_id=:request
        """),
            params,
        ):
            return None
        if not self.bench["heartbeat"]:
            raise ApiProblem(409, "bench_not_ready")
        check_ready(api.Heartbeat.model_validate(self.bench["heartbeat"]), self.profile, body)
        if self.physical:
            return None
        self.db.execute(
            text("""
            DELETE FROM runner_waiters WHERE bench_id=:bench AND
              (expires_at<=clock_timestamp() OR runner_id<>:runner OR heartbeat_at<>:heartbeat)
        """),
            params,
        )
        self.db.execute(
            text("""
            INSERT INTO runner_waiters(bench_id,runner_id,request_id,request,heartbeat_at)
            VALUES(:bench,:runner,:request,CAST(:body AS jsonb),:heartbeat)
            ON CONFLICT(bench_id) DO NOTHING
        """),
            params,
        )
        waiting = self.db.execute(
            text("""
            SELECT request_id,request,ticket FROM runner_waiters WHERE bench_id=:bench
        """),
            params,
        ).one()
        if waiting.request_id != body.request_id:
            raise ApiProblem(409, "bench_busy")
        if api.Claim.model_validate(waiting.request) != body:
            raise ApiProblem(409, "request_conflict")
        return waiting.ticket

    def claim(self, body: api.Claim, *, ticket: int | None = None) -> api.Assignment | None:
        params = {"runner": self.id, "request": body.request_id, "bench": self.bench["bench_id"]}
        previous = (
            self.db.execute(
                text("""
            SELECT body,run_id FROM runner_claims WHERE runner_id=:runner AND request_id=:request
        """),
                params,
            )
            .mappings()
            .one_or_none()
        )
        if previous:
            if api.Claim.model_validate(previous["body"]) != body:
                raise ApiProblem(409, "request_conflict")
            if previous["run_id"] is None:
                return None
            existing = self.load(previous["run_id"])
            if self.physical and existing.status == RunStatus.ASSIGNED:
                pa1.require_permit(self.db, self.bench["bench_id"], running=True)
            return existing.replay_claim(now(self.db), body)
        if ticket is not None:
            self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lab,0))"),
                {"lab": "allocation:" + str(self.bench["lab_id"])},
            )
            if not self.db.scalar(
                text("""
                SELECT 1 FROM runner_waiters w JOIN runner_benches b
                USING(bench_id,runner_id,heartbeat_at)
                WHERE w.ticket=:ticket AND w.runner_id=:runner AND w.request_id=:request
                AND w.expires_at>clock_timestamp()
            """),
                params | {"ticket": ticket},
            ):
                raise ApiProblem(409, "bench_not_ready")
        if self.db.scalar(
            text(f"""
            SELECT 1 FROM runner_runs WHERE bench_id=:bench AND {ACTIVE}
        """),
            params,
        ):
            raise ApiProblem(409, "bench_busy")
        if (
            self.health.bench.quarantined
            or self.bench["maintenance"]
            or self.db.scalar(
                text("""
            SELECT 1 FROM bench_operations WHERE bench_id=:bench AND status IN ('PENDING','RUNNING')
            AND NOT (status='PENDING' AND action='self_test' AND :streak>=:quota)
        """),
                params | {"streak": self.bench["priority_streak"], "quota": priority_limit()},
            )
        ):
            raise ApiProblem(409, "bench_not_ready")
        if not self.bench["heartbeat"] or (
            self.bench["heartbeat_at"] + timedelta(seconds=TIMING.offline_seconds) <= now(self.db)
        ):
            raise ApiProblem(409, "bench_not_ready")
        heartbeat = api.Heartbeat.model_validate(self.bench["heartbeat"])
        if self.physical:
            check_ready(heartbeat, self.profile, body)
            candidate = pa1.require_permit(self.db, self.bench["bench_id"])
            hardware = HardwareProfile.model_validate(
                Content(self.db).version(self.profile.id).document_jsonb
            )
            channels = available_channels(hardware, self.health.effective(heartbeat), body)
            check = Content(self.db).check_version(candidate.submission.check_version_id)
            requirements = HardwareRequirements.model_validate(
                Content(self.db).version(check.hardware_requirements.id).document_jsonb
            )
            if any(
                b.channel not in channels.get(b.instrument, ())
                for b in check_hardware(hardware, requirements)
            ):
                raise ApiProblem(409, "bench_not_ready")
        else:
            candidate = select_attempt(
                self.db,
                self.bench["lab_id"],
                self.profile,
                heartbeat,
                body,
                virtual_queue=True,
                protocol_version=self.bench["protocol_version"],
                bench_id=self.bench["bench_id"],
                tags=frozenset(self.bench["queue_tags"]),
                ticket=ticket,
            )
        trial = None
        streak = self.bench["priority_streak"]
        if not self.physical and (
            candidate is None
            or choose_category({"TEST", "STUDENT"}, streak, priority_limit()) == "TEST"
        ):
            trial = select_trial(
                self.db,
                self.bench["lab_id"],
                self.bench["bench_id"],
                self.profile,
                self.health.effective(heartbeat),
                body,
                self.bench["protocol_version"],
            )
        assignment = None
        if trial or candidate:
            self.db.execute(
                text("UPDATE runner_benches SET priority_streak=:streak WHERE bench_id=:bench"),
                params | {"streak": streak + 1 if trial and candidate else 0},
            )
            if trial:
                run_id = trial.id
                number = 1
                origin = TestOrigin(type="TEST", request_id=trial.id)
                scenario, firmware = trial.scenario, trial.firmware
                self.db.execute(
                    text("UPDATE test_requests SET status='RUNNING' WHERE id=:id"), {"id": run_id}
                )
            else:
                assert candidate
                run_id = uuid4()
                check = Content(self.db).check_version(candidate.submission.check_version_id)
                number = self.db.execute(
                    text("SELECT count(*)+1 FROM runner_runs WHERE attempt_id=:id"),
                    {"id": candidate.id},
                ).scalar_one()
                origin = StudentOrigin(type="STUDENT", attempt_id=candidate.id)
                scenario, firmware = check.scenario, candidate.submission.firmware
                self.db.execute(
                    text("UPDATE attempts SET status='RUNNING' WHERE id=:id"), {"id": candidate.id}
                )
            stamp = now(self.db)
            if ticket is not None and not self.db.scalar(
                text("SELECT 1 FROM runner_waiters WHERE ticket=:ticket AND expires_at>:now"),
                {"ticket": ticket, "now": stamp},
            ):
                raise ApiProblem(409, "bench_not_ready")
            assignment = api.Assignment(
                schema_version="1.0",
                request_id=body.request_id,
                run=Run(
                    schema_version="1.0",
                    id=run_id,
                    number=number,
                    origin=origin,
                    bench_id=self.bench["bench_id"],
                    status=RunStatus.ASSIGNED,
                    assigned_at=stamp,
                ),
                lease=api.Lease(
                    schema_version="1.0",
                    run_id=run_id,
                    lease_id=uuid4(),
                    server_time=stamp,
                    expires_at=stamp + timedelta(seconds=TIMING.lease_seconds),
                ),
                profile=self.profile,
                scenario=scenario,
                firmware=firmware,
            )
            self.db.execute(
                text("""
                INSERT INTO runner_runs(id,runner_id,bench_id,attempt_id,test_id,number,assignment,
                    expires_at,status,protocol_version,mode,runner_version)
                VALUES(:id,:runner,:bench,:attempt,:test,:number,CAST(:body AS jsonb),
                       :expiry,'ASSIGNED',:protocol,:mode,:version)
            """),
                params
                | {
                    "id": run_id,
                    "attempt": origin.attempt_id if isinstance(origin, StudentOrigin) else None,
                    "test": trial.id if trial else None,
                    "number": number,
                    "body": assignment.model_dump_json(),
                    "expiry": assignment.lease.expires_at,
                    "protocol": self.bench["protocol_version"],
                    "mode": self.bench["mode"],
                    "version": heartbeat.runner_version,
                },
            )
        self.db.execute(
            text("""
            INSERT INTO runner_claims(runner_id,request_id,body,run_id)
            VALUES(:runner,:request,CAST(:body AS jsonb),:id)
        """),
            params
            | {"id": assignment.run.id if assignment else None, "body": body.model_dump_json()},
        )
        return assignment

    def load(self, run_id: UUID) -> RunProtocol:
        row = (
            self.db.execute(
                text("""
            SELECT r.*,c.body FROM runner_runs r JOIN runner_claims c ON r.id=c.run_id
            WHERE r.id=:id AND r.runner_id=:runner AND r.bench_id=:bench FOR UPDATE OF r
        """),
                {"id": run_id, "runner": self.id, "bench": self.bench["bench_id"]},
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            raise ApiProblem(404, "not_found")
        run = RunProtocol(
            self.id,
            api.Claim.model_validate(row["body"]),
            api.Assignment.model_validate(row["assignment"]),
            protocol_version=row["protocol_version"],
        )
        run.status = RunStatus(row["status"])
        run.expiry = row["expires_at"]
        if row["progress"]:
            run.progress = api.Progress.model_validate(row["progress"])
        if row["failure"]:
            run.failure = api.RunFailure.model_validate(row["failure"])
        if row["receipt"]:
            run.receipt = api.Receipt.model_validate(row["receipt"])
        return run

    def renew(self, run_id: UUID, body: api.Renewal) -> api.Lease:
        run = self.load(run_id)
        if self.physical and run.status in (RunStatus.ASSIGNED, RunStatus.PREPARING):
            pa1.require_permit(self.db, self.bench["bench_id"], running=True)
        params = {"id": run_id, "request": body.request_id}
        if not self.db.scalar(
            text("""
            INSERT INTO runner_renewals(run_id,request_id) VALUES(:id,:request)
            ON CONFLICT DO NOTHING RETURNING run_id
        """),
            params,
        ):
            run.renewals.add(body.request_id)
        lease = run.renew(now(self.db), body)
        self.db.execute(
            text("UPDATE runner_runs SET expires_at=:expiry WHERE id=:id"),
            params | {"expiry": lease.expires_at},
        )
        return lease

    def progress(self, run_id: UUID, body: api.Progress) -> None:
        run = self.load(run_id)
        run.report(now(self.db), body)
        self.db.execute(
            text("""
            UPDATE runner_runs SET status=:status,progress=CAST(:body AS jsonb) WHERE id=:id
        """),
            {"status": run.status, "body": body.model_dump_json(), "id": run_id},
        )

    def flashing(self, run_id: UUID, body: api.LeaseRequest) -> api.Lease:
        run = self.load(run_id)
        previous = run.status
        if self.physical:
            if previous != RunStatus.PREPARING:
                raise ApiProblem(409, "invalid_transition")
            attempt = pa1.require_permit(self.db, self.bench["bench_id"], running=True)
            origin = run.assignment.run.origin
            if (
                not isinstance(origin, StudentOrigin)
                or origin.attempt_id != attempt.id
                or run.assignment.firmware != attempt.submission.firmware
            ):
                raise ApiProblem(403, "forbidden")
        lease = run.start_flashing(now(self.db), body)
        if previous == RunStatus.PREPARING:
            self.db.execute(
                text("UPDATE runner_runs SET status='FLASHING' WHERE id=:id"), {"id": run_id}
            )
            origin = run.assignment.run.origin
            if isinstance(origin, StudentOrigin):
                run_budget.load(self.db, origin.attempt_id, lock=True).consume(self.db, run_id)
        return lease

    def fail(self, run_id: UUID, body: api.RunFailure) -> api.RunSnapshot:
        run = self.load(run_id)
        previous = run.status
        snapshot = run.fail(now(self.db), body)
        if previous != RunStatus.FAILED:
            hardware = HardwareProfile.model_validate(
                Content(self.db).version(run.assignment.profile.id).document_jsonb
            )
            instrument_health.failure(self.db, self.bench["bench_id"], hardware, self.health, body)
            self.db.execute(
                text("""
                UPDATE runner_runs SET status='FAILED',failure=CAST(:body AS jsonb) WHERE id=:id
            """),
                {"id": run_id, "body": body.model_dump_json()},
            )
            _release(self.db, run_id, previous not in (RunStatus.ASSIGNED, RunStatus.PREPARING))
        return snapshot


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Регистрация виртуального стенда или пассивного монитора"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    invite = actions.add_parser("invite")
    invite.add_argument("bench", type=UUID)
    invite.add_argument("lab", type=UUID)
    invite.add_argument("profile", type=UUID)
    invite.add_argument("output", type=Path)
    invite.add_argument("--monitor", action="store_true", help="Только пассивная инвентаризация")
    actions.add_parser("revoke").add_argument("bench", type=UUID)
    with database().begin() as db:
        args = parser.parse_args()
        if args.action == "revoke":
            if (
                db.scalar(
                    text("SELECT mode FROM runner_benches WHERE bench_id=:id"), {"id": args.bench}
                )
                == "physical"
            ):
                parser.error(
                    "Используйте pa1_admin revoke с идентификатором оператора и основанием"
                )
            revoke(db, args.bench)
        else:
            token = issue_invitation(
                db,
                args.bench,
                args.lab,
                args.profile,
                mode="monitor" if args.monitor else "virtual",
            )
            fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(token)
                f.flush()
                os.fsync(f.fileno())


if __name__ == "__main__":
    main()
