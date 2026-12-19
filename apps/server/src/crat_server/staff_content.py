"""K5 staff editing. Content owns YAML and versions, staff_content owns visibility."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ValidationError
from sqlalchemy import Connection, text

from crat_contracts import api, staff
from crat_contracts.attempts import VersionRef
from crat_contracts.common import Contract, Document
from crat_contracts.hardware import HardwareProfile, HardwareRequirements
from crat_contracts.rest import API_PREFIX, ErrorResponse, PageQuery
from crat_scenario import ScenarioError, parse_scenario
from crat_scenario.hardware import HardwareError, check_hardware

from . import lms_catalog
from . import staff_access as access
from .analysis import VERSIONS, metric_plans
from .authorization import Principal
from .content import Content, Draft, RevisionConflict, Version
from .documents import Check, Rubric, validate_document
from .grading.conditions import validate_rubric
from .idempotency import command_key, execute_once
from .pagination import Pagination, Position
from .rest import ApiProblem
from .sessions import authenticate

router = APIRouter(
    prefix=API_PREFIX + "/staff",
    dependencies=[Depends(access.private_response)],
    responses={422: {"model": ErrorResponse}},
)

EDIT: dict[staff.ContentKind, staff.Permission] = {
    "scenario": "edit_scenarios",
    "hardware_requirements": "edit_scenarios",
    "hardware_profile": "manage_benches",
    "rubric": "edit_rubrics",
    "check": "publish_checks",
}


@dataclass(frozen=True)
class Item:
    id: UUID
    lab: UUID
    kind: staff.ContentKind
    name: str
    visibility: staff.Visibility
    editable: bool


def _source(value: str) -> None:
    if "\x00" in value:
        raise ApiProblem(422, "validation_error")


def _published(version: Version) -> staff.PublishedContent:
    return staff.PublishedContent(
        schema_version="1.0",
        item_id=version.item_id,
        kind=version.kind,
        reference=version.reference(),
        source_yaml=version.source_yaml,
        published_at=version.published_at,
        comment=version.comment,
    )


def _diagnostic(exc: ValueError) -> staff.Diagnostic:
    line = column = 1
    code = "invalid_document"
    message = str(exc)
    if isinstance(exc, ScenarioError):
        line, column, code, message = exc.line, exc.column, exc.code, exc.message
    elif isinstance(exc, ValidationError):
        error = exc.errors(include_input=False, include_url=False)[0]
        code = error["type"]
        path = ".".join(map(str, error["loc"]))
        message = f"{path} {error['msg']}".strip()
    elif isinstance(exc, HardwareError):
        code = exc.code
    else:
        mark = getattr(exc.__cause__, "problem_mark", None)
        if mark:
            line, column = mark.line + 1, mark.column + 1
    return staff.Diagnostic(
        line=line,
        column=column,
        code=code,
        severity="error",
        message=message.replace("\x00", "")[:1024] or "Некорректный документ",
    )


class Library:
    def __init__(self, db: Connection, actor: Principal, request: Request):
        self.db = db
        self.actor = actor
        self.request = request
        self.content = Content(db)
        self.rights = {
            lab: access.permissions(roles)
            for lab, roles in db.execute(
                text("""
                SELECT lab_id,roles FROM lab_members
                WHERE staff_id=:actor AND cardinality(roles)>0
                ORDER BY lab_id FOR SHARE
            """),
                {"actor": actor.id},
            )
        }

    def _editable(self, lab: UUID, author: UUID, kind: staff.ContentKind) -> bool:
        return author == self.actor.id and EDIT[kind] in self.rights.get(lab, ())

    def item(self, key: UUID, *, version: bool = False, edit: bool = False) -> Item:
        row = self.db.execute(
            text("""
            SELECT s.*, c.kind FROM staff_content s JOIN content_items c ON c.id=s.item_id
            WHERE s.item_id=CASE WHEN :version THEN
               (SELECT item_id FROM published_versions WHERE id=:id)
               ELSE :id END
        """),
            {"id": key, "version": version},
        ).one_or_none()
        if (
            not row
            or not self.rights
            or (row.visibility != "GLOBAL" and row.lab_id not in self.rights)
            or (row.visibility == "PRIVATE" and row.author_id != self.actor.id)
        ):
            raise ApiProblem(404, "not_found")
        editable = self._editable(row.lab_id, row.author_id, row.kind)
        if edit and not editable:
            raise ApiProblem(403, "forbidden")
        return Item(row.item_id, row.lab_id, row.kind, row.name, row.visibility, editable)

    def draft(self, item: Item, draft: Draft | None = None) -> staff.ContentDraft:
        current = draft or self.content.draft(item.id)
        latest = (
            self.db.execute(
                text("""
            SELECT id,version_number AS version,sha256 FROM published_versions
            WHERE item_id=:id ORDER BY version_number DESC LIMIT 1
        """),
                {"id": item.id},
            )
            .mappings()
            .one_or_none()
        )
        return staff.ContentDraft(
            schema_version="1.0",
            **current.model_dump(),
            name=item.name,
            visibility=item.visibility,
            editable=item.editable,
            published=VersionRef.model_validate(latest) if latest else None,
        )

    def cards(self, lab: UUID, query: PageQuery) -> staff.ContentPage:
        if lab not in self.rights:
            raise ApiProblem(404, "not_found")
        page = Pagination(access.cursor_secret(), self.actor, "listContent", {"lab": str(lab)})
        point = page.after(query)
        rows = self.db.execute(
            text("""
            SELECT s.*,c.kind,c.created_at,d.revision,d.updated_at,p.id,p.version_number,p.sha256
            FROM staff_content s JOIN content_items c ON c.id=s.item_id JOIN drafts d USING(item_id)
            LEFT JOIN LATERAL (
                SELECT id,version_number,sha256 FROM published_versions WHERE item_id=s.item_id
                ORDER BY version_number DESC LIMIT 1
            ) p ON true
            WHERE (s.visibility='GLOBAL' OR (s.lab_id=:lab AND (
                s.visibility='LABORATORY' OR s.author_id=:actor)))
            AND (CAST(:time AS timestamptz) IS NULL OR (c.created_at,c.id)<(:time,:id))
            ORDER BY c.created_at DESC,c.id DESC LIMIT :limit
        """),
            {
                "lab": lab,
                "actor": self.actor.id,
                "time": point.created_at if point else None,
                "id": point.id if point else None,
                "limit": query.limit + 1,
            },
        ).all()
        chunk = page.page(
            query, rows, lambda row: Position(created_at=row.created_at, id=row.item_id)
        )
        cards = tuple(
            staff.ContentCard(
                schema_version="1.0",
                item_id=row.item_id,
                kind=row.kind,
                name=row.name,
                visibility=row.visibility,
                revision=row.revision,
                updated_at=row.updated_at,
                editable=self._editable(row.lab_id, row.author_id, row.kind),
                published=VersionRef(id=row.id, version=row.version_number, sha256=row.sha256)
                if row.id
                else None,
            )
            for row in chunk.items
        )
        return staff.ContentPage(schema_version="1.0", items=cards, next_cursor=chunk.next_cursor)

    def versions(self, id: UUID, query: PageQuery) -> api.VersionPage:
        self.item(id)
        page = Pagination(access.cursor_secret(), self.actor, "listVersions", {"item": str(id)})
        point = page.after(query)
        rows = self.db.execute(
            text("""
            SELECT id,version_number,sha256,published_at FROM published_versions
            WHERE item_id=:item
            AND (CAST(:time AS timestamptz) IS NULL OR (published_at,id)<(:time,:id))
            ORDER BY published_at DESC,id DESC LIMIT :limit
        """),
            {
                "item": id,
                "time": point.created_at if point else None,
                "id": point.id if point else None,
                "limit": query.limit + 1,
            },
        ).all()
        chunk = page.page(query, rows, lambda row: Position(created_at=row.published_at, id=row.id))
        return api.VersionPage(
            schema_version="1.0",
            next_cursor=chunk.next_cursor,
            items=tuple(
                VersionRef(id=row.id, version=row.version_number, sha256=row.sha256)
                for row in chunk.items
            ),
        )

    def create(self, lab: UUID, body: staff.CreateContent) -> staff.ContentDraft:
        if lab not in self.rights:
            raise ApiProblem(404, "not_found")
        if EDIT[body.kind] not in self.rights[lab]:
            raise ApiProblem(403, "forbidden")
        _source(body.source_yaml)
        _source(body.name)
        if not body.name.strip():
            raise ApiProblem(422, "validation_error")

        def action() -> staff.ContentDraft:
            draft = self.content.create(body.kind, body.source_yaml)
            self.db.execute(
                text("""
                INSERT INTO staff_content(item_id,lab_id,author_id,name,visibility)
                VALUES(:id,:lab,:actor,:name,:visibility)
            """),
                {
                    "id": draft.item_id,
                    "lab": lab,
                    "actor": self.actor.id,
                    "name": body.name,
                    "visibility": body.visibility,
                },
            )
            access.audit(self.db, self.actor, lab, "createContent", draft.item_id, body.kind)
            return self.draft(self.item(draft.item_id), draft)

        return execute_once(
            self.db,
            self.actor,
            "createContent",
            command_key(self.request),
            lab,
            body,
            staff.ContentDraft,
            action,
        )

    def change[T: Contract](
        self,
        key: UUID,
        operation: str,
        body: staff.Revision,
        result: type[T],
        action: Callable[[Item], T],
    ) -> T:
        item = self.item(key, version=operation == "restoreDraft", edit=True)

        def apply() -> T:
            current = self.content.draft(item.id, lock=True)
            if current.revision != body.expected_revision:
                raise ApiProblem(409, "revision_conflict")
            try:
                reply = action(item)
            except RevisionConflict:
                raise ApiProblem(409, "revision_conflict") from None
            if operation != "validateDraft":
                access.audit(
                    self.db, self.actor, item.lab, operation, key, f"revision {current.revision}"
                )
            return reply

        return execute_once(
            self.db, self.actor, operation, command_key(self.request), key, body, result, apply
        )

    def _requirements(self, item: Item, source: str) -> HardwareRequirements | None:
        if item.kind == "scenario":
            parsed = parse_scenario(source)
            parsed.check_execution()
            return parsed.requirements
        document = validate_document(item.kind, source)
        if isinstance(document, HardwareRequirements):
            return document
        if not isinstance(document, Check):
            return None
        # Resolve every input in the target lab before reading versions or
        # returning diagnostics. Never publish a check wider than its inputs.
        ids = [
            document.scenario_version_id,
            document.rubric_version_id,
            document.requirements_version_id,
        ]
        visible = self.db.scalar(
            text("""
            SELECT count(*) FROM published_versions p JOIN staff_content s USING(item_id)
            WHERE p.id=ANY(CAST(:ids AS uuid[])) AND (
                s.visibility='GLOBAL' OR (s.lab_id=:lab AND :visibility<>'GLOBAL' AND
                (s.visibility='LABORATORY' OR (:visibility='PRIVATE' AND s.author_id=:actor)))
            )
        """),
            {"ids": ids, "lab": item.lab, "visibility": item.visibility, "actor": self.actor.id},
        )
        if visible != 3:
            raise ValueError("Проверьте доступность и видимость всех трёх версий")
        self.content.validate_check(document)
        for algorithm in document.analysis:
            if VERSIONS.get(algorithm.function) != algorithm:
                raise ValueError(f"Недоступная версия {algorithm.function} {algorithm.version}")
        scenario = parse_scenario(self.content.version(document.scenario_version_id).source_yaml)
        scenario.check_execution()
        plans = metric_plans(scenario)
        if any(plan.iterations != 1 for plan in plans):
            raise ValueError("Для оценивания нужна одна итерация измерения")
        rubric = validate_document(
            "rubric", self.content.version(document.rubric_version_id).source_yaml
        )
        assert isinstance(rubric, Rubric)
        validate_rubric(rubric, {plan.metric.id: VERSIONS[plan.metric.function] for plan in plans})
        return HardwareRequirements.model_validate(
            self.content.version(document.requirements_version_id).document_jsonb
        )

    def validate(self, item: Item) -> staff.ValidationResult:
        draft = self.content.draft(item.id)
        diagnostics: list[staff.Diagnostic] = []
        benches: list[UUID] = []
        try:
            requirements = self._requirements(item, draft.source_yaml)
        except ValueError as exc:
            diagnostics.append(_diagnostic(exc))
        else:
            if requirements:
                for bench, hardware in self.db.execute(
                    text("""
                    SELECT b.bench_id,p.document_jsonb FROM runner_benches b
                    JOIN published_versions p ON p.id=b.profile_id
                    WHERE b.lab_id=:lab AND b.token_digest IS NOT NULL
                      AND b.mode='virtual' ORDER BY b.bench_id
                """),
                    {"lab": item.lab},
                ):
                    try:
                        check_hardware(HardwareProfile.model_validate(hardware), requirements)
                    except HardwareError:
                        continue
                    benches.append(bench)
        return staff.ValidationResult(
            schema_version="1.0",
            revision=draft.revision,
            diagnostics=tuple(diagnostics),
            compatible_benches=tuple(benches),
        )

    def publish_moodle(self, id: UUID) -> staff.PublishedContent:
        item = self.item(id, version=True, edit=True)
        if item.kind != "check" or item.visibility == "PRIVATE":
            raise ApiProblem(403, "forbidden")
        # The author must still be a linked teacher when retrying a command.
        lms_catalog.require_linked_teacher(self.db, self.actor.id, item.lab)

        def apply() -> staff.PublishedContent:
            version = self.content.version(id)
            try:
                self._requirements(item, version.source_yaml)
                lms_catalog.publish_check(self.db, item.lab, id, item.name)
            except ValueError:
                raise ApiProblem(422, "validation_error") from None
            access.audit(
                self.db,
                self.actor,
                item.lab,
                "publishMoodleCheck",
                id,
                f"check {item.id} version {version.version_number}",
            )
            return _published(version)

        return execute_once(
            self.db,
            self.actor,
            "publishMoodleCheck",
            command_key(self.request),
            id,
            Document(schema_version="1.0"),
            staff.PublishedContent,
            apply,
        )

    def publish(self, item: Item, body: staff.PublishDraft) -> staff.PublishedContent:
        _source(body.comment)
        try:
            if item.kind == "check":
                self._requirements(item, self.content.draft(item.id).source_yaml)
            return _published(
                self.content.publish(
                    item.id, expected_revision=body.expected_revision, comment=body.comment
                )
            )
        except ValueError:
            raise ApiProblem(422, "validation_error") from None


@contextmanager
def library(request: Request) -> Generator[Library, None, None]:
    if request.url.scheme != "https":
        raise ApiProblem(403, "forbidden")
    with access.staff_engine().begin() as db:
        yield Library(db, authenticate(db, request), request)


@router.get("/laboratories/{lab}/content", operation_id="listContent")
def cards(request: Request, lab: UUID, query: Annotated[PageQuery, Query()]) -> staff.ContentPage:
    with library(request) as store:
        return store.cards(lab, query)


@router.post("/laboratories/{lab}/content", operation_id="createContent")
def create(request: Request, lab: UUID, body: staff.CreateContent) -> staff.ContentDraft:
    with library(request) as store:
        return store.create(lab, body)


@router.get("/content/{id}/draft", operation_id="getDraft")
def read(request: Request, id: UUID) -> staff.ContentDraft:
    with library(request) as store:
        return store.draft(store.item(id))


@router.put("/content/{id}/draft", operation_id="saveDraft")
def save(request: Request, id: UUID, body: staff.SaveDraft) -> staff.ContentDraft:
    with library(request) as store:

        def apply(item: Item) -> staff.ContentDraft:
            _source(body.source_yaml)
            return store.draft(
                item,
                store.content.save(id, body.source_yaml, expected_revision=body.expected_revision),
            )

        return store.change(id, "saveDraft", body, staff.ContentDraft, apply)


@router.post("/content/{id}/validate", operation_id="validateDraft")
def validate(request: Request, id: UUID, body: staff.Revision) -> staff.ValidationResult:
    with library(request) as store:
        return store.change(id, "validateDraft", body, staff.ValidationResult, store.validate)


@router.post("/content/{id}/versions", operation_id="publishDraft")
def publish(request: Request, id: UUID, body: staff.PublishDraft) -> staff.PublishedContent:
    with library(request) as store:
        return store.change(
            id, "publishDraft", body, staff.PublishedContent, lambda item: store.publish(item, body)
        )


@router.get("/content/{id}/versions", operation_id="listVersions")
def history(request: Request, id: UUID, query: Annotated[PageQuery, Query()]) -> api.VersionPage:
    with library(request) as store:
        return store.versions(id, query)


@router.get("/versions/{id}", operation_id="getVersion")
def version(request: Request, id: UUID) -> staff.PublishedContent:
    with library(request) as store:
        store.item(id, version=True)
        return _published(store.content.version(id))


@router.post("/versions/{id}/moodle", operation_id="publishMoodleCheck")
def publish_moodle(request: Request, id: UUID) -> staff.PublishedContent:
    with library(request) as store:
        return store.publish_moodle(id)


@router.post("/versions/{id}/restore", operation_id="restoreDraft")
def restore(request: Request, id: UUID, body: staff.Revision) -> staff.ContentDraft:
    with library(request) as store:

        def apply(item: Item) -> staff.ContentDraft:
            return store.draft(
                item, store.content.restore(id, expected_revision=body.expected_revision)
            )

        return store.change(id, "restoreDraft", body, staff.ContentDraft, apply)
