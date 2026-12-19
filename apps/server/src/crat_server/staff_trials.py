"""K5 staff tests use immutable scenarios and virtual sample images only."""

import json
from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from sqlalchemy import Connection, text
from starlette.concurrency import run_in_threadpool

from crat_contracts import api, staff
from crat_contracts.attempts import GradeScale, VersionRef
from crat_contracts.bundle import requires_phase_journal
from crat_contracts.hardware import HardwareProfile
from crat_contracts.ipc import SOURCE_LIMIT
from crat_contracts.rest import API_PREFIX, ErrorResponse
from crat_contracts.runs import Run
from crat_runner.demo import identify
from crat_scenario import parse_scenario
from crat_scenario.hardware import validate_profile
from crat_scenario.image import MAX_FIRMWARE_BYTES, image_error

from . import staff_access as access
from .analysis import scalar_algorithms
from .analysis.bundle import analyze_bundle
from .artifacts import ArtifactWriter, artifact_transaction, configured_files
from .authorization import Principal
from .content import Version
from .documents import Rubric, validate_document
from .grading import ENGINE_VERSION, evaluate
from .grading.conditions import validate_rubric
from .idempotency import command_key, execute_once
from .rest import ApiProblem
from .runner_results import accepted_bundle
from .sessions import authenticate
from .staff_content import Library, library
from .submission_form import read_form
from .trial_queue import scenario_source

router = APIRouter(
    prefix=API_PREFIX + "/staff",
    dependencies=[Depends(access.private_response)],
    responses={422: {"model": ErrorResponse}},
)


def _version(store: Library, lab: UUID, key: UUID, kind: staff.ContentKind) -> Version:
    item = store.item(key, version=True)
    if item.kind != kind or (item.lab != lab and item.visibility != "GLOBAL"):
        raise ApiProblem(404, "not_found")
    return store.content.version(key)


def _scenario(store: Library, lab: UUID, body: staff.TestLaunch) -> tuple[UUID, VersionRef, str]:
    if body.scenario_version_id:
        version = _version(store, lab, body.scenario_version_id, "scenario")
        return version.item_id, version.reference(), version.source_yaml
    assert body.draft_item_id
    item = store.item(body.draft_item_id, edit=True)
    if item.lab != lab or item.kind != "scenario":
        raise ApiProblem(404, "not_found")
    draft = store.content.draft(item.id, lock=True)
    if draft.revision != body.draft_revision:
        raise ApiProblem(409, "revision_conflict")
    ref = VersionRef(
        id=uuid4(), version=draft.revision, sha256=sha256(draft.source_yaml.encode()).hexdigest()
    )
    return item.id, ref, draft.source_yaml


def _profile(db: Connection, lab: UUID, body: staff.TestLaunch, phases: bool) -> UUID:
    # Only an enrolled runner in this lab can serve the target. CLI profiles
    # need not have a staff_content entry, but are pinned by listBenches too.
    rows = db.execute(
        text("""
        SELECT profile_id,protocol_version,maintenance,token_digest IS NOT NULL AS registered
        FROM runner_benches WHERE lab_id=:lab AND mode='virtual'
          AND (bench_id=:bench OR profile_id=:profile)
    """),
        {"lab": lab, "bench": body.bench_id, "profile": body.profile_version_id},
    ).all()
    if not rows:
        raise ApiProblem(404, "not_found")
    for row in rows:
        if row.registered and not row.maintenance and (not phases or row.protocol_version == "1.1"):
            return row.profile_id
    raise ApiProblem(409, "bench_not_ready")


def _progress(key: UUID, status: str) -> api.Operation:
    return api.Operation.model_validate(
        {
            "schema_version": "1.0",
            "id": key,
            "status": status,
            "total": 1,
            "processed": int(status in ("SUCCEEDED", "FAILED")),
            "errors": [{"code": "test_failed", "message": "Тестовый запуск не завершён"}]
            if status == "FAILED"
            else [],
        }
    )


def operation(db: Connection, actor: Principal, key: UUID) -> api.Operation | None:
    row = db.execute(
        text("""
        SELECT lab_id,status FROM test_requests WHERE id=:key AND actor_id=:actor
    """),
        {"key": key, "actor": actor.id},
    ).one_or_none()
    if not row:
        return None
    access.require(db, actor, row.lab_id, "test_run")
    return _progress(key, row.status)


def _enqueue(
    writer: ArtifactWriter, store: Library, lab: UUID, body: staff.TestLaunch, image: bytes
) -> api.Operation:
    item, ref, source = _scenario(store, lab, body)
    rubric = (
        _version(store, lab, body.rubric_version_id, "rubric") if body.rubric_version_id else None
    )
    try:
        parsed = parse_scenario(source)
        parsed.check_execution()
        phases = requires_phase_journal(parsed.model)
        profile_id = _profile(writer.db, lab, body, phases)
        profile = store.content.version(profile_id)
        if max(len(source.encode()), len(profile.source_yaml.encode())) > SOURCE_LIMIT:
            raise ApiProblem(413, "payload_too_large")
        hardware = HardwareProfile.model_validate(profile.document_jsonb)
        if hardware.version != profile.version_number:
            raise ApiProblem(409, "profile_mismatch")
        bindings = parsed.check_profile(hardware)
        platform = validate_profile(hardware)
        identify(platform, image)
        if image_error(image, platform):
            raise ApiProblem(422, "validation_error")
        if rubric:
            document = validate_document("rubric", rubric.source_yaml)
            assert isinstance(document, Rubric)
            validate_rubric(document, scalar_algorithms(parsed))
    except (ValueError, KeyError) as exc:
        raise ApiProblem(422, "validation_error") from exc
    channels: dict[str, list[str]] = {}
    for binding in bindings:
        channels.setdefault(binding.instrument, []).append(binding.channel)
    firmware = writer.put(
        BytesIO(image),
        max_bytes=MAX_FIRMWARE_BYTES,
        expected_sha256=body.firmware.sha256,
        expected_size=body.firmware.size_bytes,
    )
    key = uuid4()
    writer.db.execute(
        text("""
        INSERT INTO test_requests(id,actor_id,lab_id,bench_id,profile_id,rubric_id,
            scenario_item,scenario_version_id,scenario_ref,source_yaml,channels,
            phase_journal,firmware_id,status)
        VALUES(:key,:actor,:lab,:bench,:profile,:rubric,:item,:version,CAST(:ref AS jsonb),
            :source,CAST(:channels AS jsonb),:phases,:firmware,'PENDING')
    """),
        {
            "key": key,
            "actor": store.actor.id,
            "lab": lab,
            "bench": body.bench_id,
            "profile": profile_id,
            "rubric": body.rubric_version_id,
            "item": item,
            "version": body.scenario_version_id,
            "ref": ref.model_dump_json(),
            "source": source,
            "channels": json.dumps(channels),
            "phases": phases,
            "firmware": firmware.object_id,
        },
    )
    access.audit(
        writer.db, store.actor, lab, "launchTest", key, f"scenario {ref.id} profile {profile_id}"
    )
    return _progress(key, "PENDING")


def _authorize(request: Request, lab: UUID) -> None:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    with access.staff_engine().begin() as db:
        access.require(db, authenticate(db, request), lab, "test_run")
        command_key(request)


def _save(request: Request, lab: UUID, body: staff.TestLaunch, image: bytes) -> api.Operation:
    if body.firmware.size_bytes != len(image) or body.firmware.sha256 != sha256(image).hexdigest():
        raise ApiProblem(422, "checksum_mismatch")
    with artifact_transaction(access.staff_engine(), configured_files()) as writer:
        actor = authenticate(writer.db, request)
        access.require(writer.db, actor, lab, "test_run")
        return execute_once(
            writer.db,
            actor,
            "launchTest",
            command_key(request),
            lab,
            body,
            api.Operation,
            lambda: _enqueue(writer, Library(writer.db, actor, request), lab, body, image),
        )


@router.post("/laboratories/{lab}/test-runs", operation_id="launchTest", status_code=202)
async def launch(request: Request, lab: UUID) -> api.Operation:
    await run_in_threadpool(_authorize, request, lab)
    body, image = await read_form(request, staff.TestLaunch)
    return await run_in_threadpool(_save, request, lab, body, image)


@router.get("/test-runs/{id}", operation_id="getTestRun")
def get_run(request: Request, id: UUID) -> Run:
    with library(request) as store:
        row = store.db.execute(
            text("""
            SELECT t.lab_id,r.assignment->'run' AS run,r.status FROM test_requests t
            JOIN runner_runs r ON r.test_id=t.id WHERE t.id=:id AND t.actor_id=:actor
        """),
            {"id": id, "actor": store.actor.id},
        ).one_or_none()
        if not row:
            raise ApiProblem(404, "not_found")
        access.require(store.db, store.actor, row.lab_id, "test_run")
        return Run.model_validate(row.run | {"status": row.status})


@router.get("/test-runs/{id}/score", operation_id="getTestScore")
def test_score(request: Request, id: UUID) -> staff.TestScore:
    """Re-evaluate the immutable test input on demand, outside the LMS grade pipeline."""
    with library(request) as store:
        current = operation(store.db, store.actor, id)
        if current is None:
            raise ApiProblem(404, "not_found")
        if current.status != "SUCCEEDED":
            raise ApiProblem(409, "result_incomplete")
        row = store.db.execute(
            text("""
            SELECT t.lab_id,t.rubric_id,r.assignment,r.receipt,r.protocol_version
            FROM test_requests t JOIN runner_runs r ON r.test_id=t.id
            WHERE t.id=:id AND t.actor_id=:actor AND r.status='COMPLETED'
        """),
            {"id": id, "actor": store.actor.id},
        ).one_or_none()
        if not row:
            raise ApiProblem(409, "result_incomplete")
        if row.rubric_id is None:
            return staff.TestScore(
                schema_version="1.0",
                test_id=id,
                rubric=None,
                engine_version=ENGINE_VERSION,
                status="NO_RUBRIC",
                grade=None,
                criteria=(),
            )
        rubric = _version(store, row.lab_id, row.rubric_id, "rubric")
        try:
            job = api.Assignment.model_validate(row.assignment)
            receipt = api.Receipt.model_validate(row.receipt)
            if (
                job.run.id != id
                or job.run.origin.type != "TEST"
                or job.run.origin.request_id != id
                or receipt.run_id != id
            ):
                raise ValueError("Mismatched test run")
            scenario = parse_scenario(scenario_source(store.db, job))
            profile = store.content.version(job.profile.id).source_yaml.encode()
            analysis = analyze_bundle(
                accepted_bundle(store.db, configured_files(), receipt),
                job,
                receipt,
                scenario,
                profile,
                protocol_version=row.protocol_version,
            )
        except (OSError, KeyError, ValueError, OverflowError) as exc:
            raise ApiProblem(503, "unavailable") from exc
        result = evaluate(analysis, rubric.source_yaml, scale=GradeScale(maximum="100"))
        return staff.TestScore(
            schema_version="1.0",
            test_id=id,
            rubric=rubric.reference(),
            engine_version=result.inputs.engine_version,
            status=result.status,
            grade=result.grade,
            criteria=tuple(
                staff.CriterionScore(
                    id=c.id,
                    name=c.name,
                    earned=format(c.earned, "f"),
                    maximum=format(c.maximum, "f"),
                    explanation=c.reason or "Выполнено",
                    visible=False,
                )
                for c in result.criteria
            ),
        )
