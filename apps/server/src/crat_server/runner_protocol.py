"""K2 transitions for one assignment, shared by the reference model and HTTP service."""

from datetime import datetime, timedelta
from hashlib import sha256
from secrets import compare_digest, token_urlsafe
from uuid import UUID, uuid4

from pydantic import ValidationError

from crat_contracts import api
from crat_contracts.attempts import VersionRef
from crat_contracts.bundle import Bundle
from crat_contracts.common import Artifact
from crat_contracts.measurements import ResultManifest
from crat_contracts.runs import RunStatus
from crat_contracts.transfer import part_bounds, part_count, run_file

from .rest import ApiProblem, negotiate


class RegistrationGrant:
    """Reference exchange of a single invitation. S3 persists and locks the grant."""

    def __init__(
        self, bench_id: UUID, profile: VersionRef, token_hash: bytes, expires_at: datetime
    ):
        self.bench_id = bench_id
        self.profile = profile
        self.token_hash = token_hash
        self.expires_at = expires_at
        self.used = False

    def exchange(self, now: datetime, request: api.Registration) -> api.RunnerCredentials:
        supplied = sha256(request.token.encode()).digest()
        if self.used or now >= self.expires_at or not compare_digest(supplied, self.token_hash):
            raise ApiProblem(401, "unauthenticated")
        protocol = negotiate(request)
        credentials = api.RunnerCredentials(
            schema_version="1.0",
            runner_id=uuid4(),
            bench_id=self.bench_id,
            token=token_urlsafe(32),
            protocol_version=protocol,
            profile=self.profile,
            timing=api.RunnerTiming(),
        )
        self.used = True
        return credentials


def check_ready(heartbeat: api.Heartbeat, profile: VersionRef, claim: api.Claim) -> None:
    negotiate(heartbeat)
    if heartbeat.profile != profile:
        raise ApiProblem(409, "profile_mismatch")
    available = {i.instrument for i in heartbeat.instruments if i.status == "AVAILABLE"}
    if heartbeat.state != "READY" or not available.issuperset(claim.available_instruments):
        raise ApiProblem(409, "bench_not_ready")


def check_digest(data: bytes, digest: str) -> None:
    if sha256(data).hexdigest() != digest:
        raise ApiProblem(422, "checksum_mismatch")


class Upload:
    """One upload plan. S5 persists bytes and applies quotas in runner_results."""

    def __init__(self, manifest: ResultManifest, data: bytes, block_size: int):
        self.manifest = data
        self.digest = sha256(data).hexdigest()
        self.run_id = manifest.run_id
        self.objects = {o.object_id: o for o in manifest.objects}
        self.block_size = block_size
        self.parts: dict[tuple[UUID, int], bytes] = {}
        if sum(part_count(o.size_bytes, block_size) for o in manifest.objects) > 65536:
            raise ApiProblem(413, "payload_too_large")

    def bundle(self) -> Bundle:
        return Bundle(
            self.manifest,
            {
                key: b"".join(
                    self.parts[key, i] for i in range(part_count(obj.size_bytes, self.block_size))
                )
                for key, obj in self.objects.items()
            },
        )

    def plan(self, received: set[tuple[UUID, int]] | None = None) -> api.UploadPlan:
        known = self.parts.keys() if received is None else received
        missing: list[api.MissingParts] = []
        for key, obj in self.objects.items():
            indices = tuple(
                i
                for i in range(part_count(obj.size_bytes, self.block_size))
                if (key, i) not in known
            )
            if indices:
                missing.append(api.MissingParts(object_id=key, indices=indices))
        return api.UploadPlan(
            schema_version="1.0",
            run_id=self.run_id,
            manifest_sha256=self.digest,
            block_size_bytes=self.block_size,
            missing=tuple(missing),
        )

    def put(self, key: UUID, index: int, data: bytes, digest: str) -> None:
        if key not in self.objects:
            raise ApiProblem(404, "not_found")
        try:
            start, end = part_bounds(self.objects[key].size_bytes, self.block_size, index)
        except ValueError as exc:
            raise ApiProblem(422, "invalid_block") from exc
        if len(data) != end - start:
            raise ApiProblem(422, "invalid_block")
        check_digest(data, digest)
        if self.parts.setdefault((key, index), data) != data:
            raise ApiProblem(409, "block_conflict")

    def verify(self) -> None:
        for key, obj in self.objects.items():
            checksum = sha256()
            for i in range(part_count(obj.size_bytes, self.block_size)):
                if (key, i) not in self.parts:
                    raise ApiProblem(409, "result_incomplete")
                checksum.update(self.parts[key, i])
            if checksum.hexdigest() != obj.sha256:
                raise ApiProblem(422, "checksum_mismatch")


class RunProtocol:
    """One authenticated runner's assignment, with explicit server timestamps."""

    def __init__(
        self,
        runner_id: UUID,
        claim: api.Claim,
        assignment: api.Assignment,
        *,
        timing: api.RunnerTiming | None = None,
        protocol_version: str = "1.0",
        block_size: int = 4 * 1024 * 1024,
    ):
        if assignment.request_id != claim.request_id or block_size <= 0:
            raise ValueError("Invalid assignment or block size")
        self.runner_id = runner_id
        self.claim = claim
        self.assignment = assignment
        self.protocol_version = protocol_version
        self.timing = timing or api.RunnerTiming()
        self.block_size = block_size
        self.expiry = assignment.lease.expires_at
        self.status = RunStatus.ASSIGNED
        self.progress: api.Progress | None = None
        self.renewals: set[UUID] = set()
        self.upload: Upload | None = None
        self.receipt: api.Receipt | None = None
        self.failure: api.RunFailure | None = None

    def authorize(self, runner_id: UUID, run_id: UUID) -> None:
        if runner_id != self.runner_id or run_id != self.assignment.run.id:
            raise ApiProblem(404, "not_found")

    def _identify(self, lease_id: UUID) -> None:
        if self.assignment.lease.lease_id != lease_id:
            raise ApiProblem(409, "lease_mismatch")

    def _active(self, now: datetime) -> bool:
        if self.receipt or self.failure or self.status == RunStatus.CANCELLED:
            return False
        if now >= self.expiry:
            self.status = RunStatus.EXPIRED
        return self.status != RunStatus.EXPIRED

    def _lease(self, now: datetime, lease_id: UUID) -> api.Lease:
        self._identify(lease_id)
        if not self._active(now):
            code = "lease_expired" if self.status == RunStatus.EXPIRED else "invalid_transition"
            raise ApiProblem(409, code)
        return api.Lease(
            schema_version="1.0",
            run_id=self.assignment.run.id,
            lease_id=lease_id,
            server_time=now,
            expires_at=self.expiry,
        )

    def snapshot(self, now: datetime) -> api.RunSnapshot:
        lease = self._lease(now, self.assignment.lease.lease_id) if self._active(now) else None
        return api.RunSnapshot(
            schema_version="1.0",
            run=self.assignment.run.model_copy(update={"status": self.status}),
            lease=lease,
            receipt=self.receipt,
            last_sequence=self.progress.sequence if self.progress else 0,
        )

    def replay_claim(self, now: datetime, claim: api.Claim) -> api.Assignment:
        if claim != self.claim:
            code = "request_conflict" if claim.request_id == self.claim.request_id else "bench_busy"
            raise ApiProblem(409, code)
        lease = self._lease(now, self.assignment.lease.lease_id)
        if self.status != RunStatus.ASSIGNED:
            raise ApiProblem(409, "invalid_transition")
        return self.assignment.model_copy(update={"lease": lease})

    def download(self, now: datetime, lease_id: UUID, kind: str) -> VersionRef | Artifact:
        self._lease(now, lease_id)
        try:
            return run_file(self.assignment, kind)
        except ValueError as exc:
            raise ApiProblem(404, "not_found") from exc

    def renew(self, now: datetime, request: api.Renewal) -> api.Lease:
        self._lease(now, request.lease_id)
        if request.request_id not in self.renewals:
            self.expiry = max(self.expiry, now + timedelta(seconds=self.timing.lease_seconds))
            self.renewals.add(request.request_id)
        return self._lease(now, request.lease_id)

    def report(self, now: datetime, request: api.Progress) -> None:
        self._lease(now, request.lease_id)
        if request == self.progress:
            return
        if self.progress and request.sequence <= self.progress.sequence:
            raise ApiProblem(409, "sequence_conflict")
        target = RunStatus(request.status)
        allowed = {
            (RunStatus.ASSIGNED, RunStatus.PREPARING),
            (RunStatus.FLASHING, RunStatus.EXECUTING),
            (RunStatus.EXECUTING, RunStatus.UPLOADING),
        }
        if target != self.status and (self.status, target) not in allowed:
            raise ApiProblem(409, "invalid_transition")
        self.status = target
        self.progress = request

    def start_flashing(self, now: datetime, request: api.LeaseRequest) -> api.Lease:
        lease = self._lease(now, request.lease_id)
        if self.status not in (RunStatus.PREPARING, RunStatus.FLASHING):
            raise ApiProblem(409, "invalid_transition")
        self.status = RunStatus.FLASHING
        return lease

    def fail(self, now: datetime, request: api.RunFailure) -> api.RunSnapshot:
        self._identify(request.lease_id)
        if self.failure != request:
            self._lease(now, request.lease_id)
            if self.status != request.stage:
                raise ApiProblem(409, "invalid_transition")
            self.failure = request
            self.status = RunStatus.FAILED
        return self.snapshot(now)

    def require_upload(self, now: datetime, lease_id: UUID) -> None:
        self._lease(now, lease_id)
        if self.status != RunStatus.UPLOADING:
            raise ApiProblem(409, "invalid_transition")

    def put_manifest(
        self, now: datetime, lease_id: UUID, data: bytes, digest: str
    ) -> api.UploadPlan:
        self.require_upload(now, lease_id)
        check_digest(data, digest)
        if self.upload is None:
            try:
                manifest = ResultManifest.model_validate_json(data)
            except ValidationError as exc:
                raise ApiProblem(422, "validation_error") from exc
            if (
                manifest.run_id != self.assignment.run.id
                or manifest.hardware.profile != self.assignment.profile
            ):
                raise ApiProblem(409, "manifest_conflict")
            self.upload = Upload(manifest, data, self.block_size)
        if self.upload.digest != digest:
            raise ApiProblem(409, "manifest_conflict")
        return self.upload.plan()

    def put_block(
        self, now: datetime, lease_id: UUID, key: UUID, index: int, data: bytes, digest: str
    ) -> None:
        self.require_upload(now, lease_id)
        if self.upload is None:
            raise ApiProblem(409, "invalid_transition")
        self.upload.put(key, index, data, digest)

    def accepted_bundle(self) -> Bundle:
        """Reassemble the accepted bytes from the server's blocks for offline analysis."""
        if not self.receipt or not self.upload:
            raise ApiProblem(409, "result_incomplete")
        return self.upload.bundle()

    def complete(self, now: datetime, request: api.Completion) -> api.Receipt:
        self._identify(request.lease_id)
        if self.receipt:
            if self.receipt.manifest_sha256 != request.manifest_sha256:
                raise ApiProblem(409, "manifest_conflict")
            return self.receipt
        self.require_upload(now, request.lease_id)
        if not self.upload:
            raise ApiProblem(409, "result_incomplete")
        if self.upload.digest != request.manifest_sha256:
            raise ApiProblem(409, "manifest_conflict")
        self.upload.verify()
        self.receipt = api.Receipt(
            schema_version="1.0",
            run_id=self.assignment.run.id,
            manifest_sha256=request.manifest_sha256,
            accepted_at=now,
        )
        self.status = RunStatus.COMPLETED
        return self.receipt
