"""S5. Persist exact K3 bytes under private artifact IDs and accept atomically."""

from hashlib import sha256
from io import BytesIO
from uuid import UUID

from sqlalchemy import Connection, text

from crat_contracts import api
from crat_contracts.bundle import Bundle, require_journal_id, requires_phase_journal
from crat_contracts.hardware import HardwareProfile
from crat_contracts.measurements import ResultManifest
from crat_scenario import parse_scenario

from . import pa1
from .analysis.bundle import restore_physical_report, restore_report
from .artifacts import Artifacts, ArtifactWriter, BlobStore
from .attempts import load_attempt
from .content import Content
from .instrument_health import successful_run
from .jobs import Jobs, primary_request
from .rest import ApiProblem
from .runner_protocol import RunProtocol, Upload
from .runner_store import finish_drain, now
from .trial_queue import scenario_source

MAX_BODY = 4 * 1024 * 1024
MAX_RESULT = 64 * 1024 * 1024
MAX_OBJECTS = 512


def _manifest(store: Artifacts, run_id: UUID) -> bytes | None:
    key = store.db.scalar(
        text("SELECT artifact_id FROM runner_manifests WHERE run_id=:id"), {"id": run_id}
    )
    if key is None:
        return None
    with store.verified(key) as source:
        return source.read()


def store_manifest(
    writer: ArtifactWriter, run: RunProtocol, lease: UUID, data: bytes, digest: str
) -> api.UploadPlan:
    plan = run.put_manifest(now(writer.db), lease, data, digest)
    assert run.upload
    objects = run.upload.objects
    if len(objects) > MAX_OBJECTS or sum(o.size_bytes for o in objects.values()) > MAX_RESULT:
        raise ApiProblem(413, "payload_too_large")
    previous = _manifest(writer, plan.run_id)
    if previous is None:
        manifest = ResultManifest.model_validate_json(data)
        content = Content(writer.db)
        hardware = HardwareProfile.model_validate(
            content.version(run.assignment.profile.id).document_jsonb
        )
        lab = parse_scenario(scenario_source(writer.db, run.assignment))
        try:
            require_journal_id(
                plan.run_id,
                set(objects),
                phase_journal=run.protocol_version == "1.1" and requires_phase_journal(lab.model),
            )
        except ValueError as exc:
            raise ApiProblem(409, "manifest_conflict") from exc
        expected = lab.check_profile(hardware)
        mode, version = writer.db.execute(
            text("SELECT mode,runner_version FROM runner_runs WHERE id=:id"), {"id": plan.run_id}
        ).one()
        physical = mode == "physical"
        if physical and (
            manifest.hardware.runner_version != version
            or any(
                m.root.clock_id != "linux.monotonic"
                or (
                    m.root.source.instrument == "host_gpio"
                    and (
                        "uncalibrated_gpio" not in m.root.quality.warnings
                        or m.root.quality.timing_uncertainty_ns is not None
                    )
                )
                for m in manifest.measurements
            )
        ):
            raise ApiProblem(409, "manifest_conflict")
        devices = {d.instrument: d for d in manifest.hardware.instruments}
        if set(devices) != {b.instrument for b in expected} or any(
            device.driver
            != (
                pa1.DRIVERS.get(name)
                if physical
                else "virtual." + hardware.instruments[name].driver
            )
            or set(device.channels) != {b.channel for b in expected if b.instrument == name}
            for name, device in devices.items()
        ):
            raise ApiProblem(409, "manifest_conflict")
        artifact = writer.put(BytesIO(data), max_bytes=MAX_BODY, expected_sha256=digest)
        writer.db.execute(
            text("""
            INSERT INTO runner_manifests(run_id,artifact_id) VALUES(:id,:key)
        """),
            {"id": plan.run_id, "key": artifact.object_id},
        )
        return plan
    if previous != data:
        raise ApiProblem(409, "manifest_conflict")
    received = {
        (obj, index)
        for obj, index in writer.db.execute(
            text("""
        SELECT object_id,part_index FROM runner_parts WHERE run_id=:id
    """),
            {"id": plan.run_id},
        )
    }
    return run.upload.plan(received)


def store_part(
    writer: ArtifactWriter,
    run: RunProtocol,
    lease: UUID,
    data: bytes,
    digest: str,
    object_id: UUID,
    index: int,
) -> None:
    run.require_upload(now(writer.db), lease)
    run_id = run.assignment.run.id
    manifest = _manifest(writer, run_id)
    if manifest is None:
        raise ApiProblem(409, "invalid_transition")
    run.put_manifest(now(writer.db), lease, manifest, sha256(manifest).hexdigest())
    run.put_block(now(writer.db), lease, object_id, index, data, digest)
    params = {"id": run_id, "obj": object_id, "idx": index}
    existing = writer.db.scalar(
        text("""
        SELECT artifact_id FROM runner_parts WHERE run_id=:id AND object_id=:obj AND part_index=:idx
    """),
        params,
    )
    if existing is not None:
        with writer.verified(existing) as source:
            if source.read() != data:
                raise ApiProblem(409, "block_conflict")
        return
    artifact = writer.put(BytesIO(data), max_bytes=MAX_BODY, expected_sha256=digest)
    writer.db.execute(
        text("""
        INSERT INTO runner_parts(run_id,object_id,part_index,artifact_id) VALUES(:id,:obj,:idx,:key)
    """),
        params | {"key": artifact.object_id},
    )


def _load_upload(store: Artifacts, run_id: UUID) -> Upload:
    raw = _manifest(store, run_id)
    if raw is None:
        raise ApiProblem(409, "result_incomplete")
    manifest = ResultManifest.model_validate_json(raw)
    if manifest.run_id != run_id:
        raise ApiProblem(409, "manifest_conflict")
    upload = Upload(manifest, raw, MAX_BODY)
    for obj, index, key in store.db.execute(
        text("""
        SELECT object_id,part_index,artifact_id FROM runner_parts WHERE run_id=:id
    """),
        {"id": run_id},
    ):
        with store.verified(key) as source:
            upload.parts[obj, index] = source.read()
    return upload


def accepted_bundle(db: Connection, files: BlobStore, receipt: api.Receipt) -> Bundle:
    """S6 reads an accepted bundle by the exact durable receipt, including accepted_at."""
    persisted = db.scalar(
        text("SELECT receipt FROM runner_runs WHERE id=:id"), {"id": receipt.run_id}
    )
    if not persisted or api.Receipt.model_validate(persisted) != receipt:
        raise ValueError("Unknown receipt")
    upload = _load_upload(Artifacts(db, files), receipt.run_id)
    if upload.digest != receipt.manifest_sha256:
        raise ValueError("Changed manifest")
    upload.verify()
    return upload.bundle()


def complete(
    db: Connection, files: BlobStore, run: RunProtocol, body: api.Completion
) -> api.Receipt:
    if run.receipt:
        return run.complete(now(db), body)
    run.require_upload(now(db), body.lease_id)
    run_id = run.assignment.run.id
    run.upload = _load_upload(Artifacts(db, files), run_id)
    receipt = run.complete(now(db), body)
    content = Content(db)
    scenario = scenario_source(db, run.assignment)
    profile = content.version(run.assignment.profile.id).source_yaml.encode()
    try:
        if (
            db.scalar(text("SELECT mode FROM runner_runs WHERE id=:id"), {"id": run_id})
            == "physical"
        ):
            restored = restore_physical_report(
                run.accepted_bundle(),
                run.assignment,
                parse_scenario(scenario),
                profile,
                manifest_sha256=receipt.manifest_sha256,
            )
            if restored["clock_id"] != "linux.monotonic":
                raise ValueError("Incorrect physical clock")
        else:
            restored = restore_report(
                run.accepted_bundle(),
                run.assignment,
                receipt,
                parse_scenario(scenario),
                profile,
                protocol_version=run.protocol_version,
            )
    except (ValueError, KeyError, OverflowError) as exc:
        raise ApiProblem(422, "checksum_mismatch") from exc

    # Check the actual server clock after the last byte and the K3 journal were verified.
    run.receipt = receipt.model_copy(update={"accepted_at": now(db)})
    accepted = db.execute(
        text("""
        UPDATE runner_runs SET status='COMPLETED',receipt=CAST(:body AS jsonb)
        WHERE id=:id AND status='UPLOADING' AND expires_at>clock_timestamp()
        RETURNING attempt_id,test_id
    """),
        {"id": run_id, "body": run.receipt.model_dump_json()},
    ).one_or_none()
    if not accepted:
        raise ApiProblem(409, "lease_expired")
    if restored["status"] == "completed":
        successful_run(
            db,
            run.assignment.run.bench_id,
            {binding["instrument"] for binding in restored["bindings"]},
        )
    finish_drain(db, run_id)
    if accepted.test_id:
        db.execute(
            text("UPDATE test_requests SET status='SUCCEEDED' WHERE id=:id"),
            {"id": accepted.test_id},
        )
        return run.receipt
    attempt = accepted.attempt_id
    db.execute(
        text("UPDATE attempts SET status='EVALUATING' WHERE id=:id AND status='RUNNING'"),
        {"id": attempt},
    )
    Jobs(db).enqueue(primary_request(run.snapshot(now(db)), load_attempt(db, attempt)))
    return run.receipt
