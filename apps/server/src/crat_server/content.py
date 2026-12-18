"""Versioned content. The caller owns one SQLAlchemy transaction per operation."""

import hashlib
import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from crat_contracts.attempts import CheckVersion, VersionRef
from crat_contracts.common import Contract, Sha256
from crat_contracts.hardware import HardwareRequirements
from crat_scenario import parse_scenario
from crat_scenario.values import REF

from .documents import Check, Kind, validate_document


class RevisionConflict(ValueError):
    """The caller must reload the draft before changing it."""


class Draft(Contract):
    item_id: UUID
    kind: Kind
    revision: int
    source_yaml: str
    updated_at: datetime


class Version(Contract):
    id: UUID
    item_id: UUID
    kind: Kind
    version_number: int
    draft_revision: int
    schema_version: str
    source_yaml: str
    document_jsonb: dict[str, Any]
    sha256: Sha256
    published_at: datetime
    comment: str
    scenario_version_id: UUID | None
    rubric_version_id: UUID | None
    requirements_version_id: UUID | None

    def reference(self) -> VersionRef:
        return VersionRef(id=self.id, version=self.version_number, sha256=self.sha256)


class Content:
    def __init__(self, connection: Connection):
        self.db = connection

    def create(self, kind: Kind, source: str = "") -> Draft:
        item_id = uuid4()
        self.db.execute(
            text("INSERT INTO content_items (id, kind) VALUES (:id, :kind)"),
            {"id": item_id, "kind": kind},
        )
        self.db.execute(
            text("""
            INSERT INTO drafts (item_id, revision, source_yaml) VALUES (:id, 1, :source)
        """),
            {"id": item_id, "source": source},
        )
        return self.draft(item_id)

    def draft(self, item_id: UUID, *, lock: bool = False) -> Draft:
        query = """
            SELECT d.*, c.kind FROM drafts d JOIN content_items c ON d.item_id = c.id
            WHERE d.item_id = :id
        """
        if lock:
            query += " FOR UPDATE OF d"
        row = self.db.execute(text(query), {"id": item_id}).mappings().one_or_none()
        if row is None:
            raise KeyError(item_id)
        return Draft.model_validate(row)

    def save(self, item_id: UUID, source: str, *, expected_revision: int) -> Draft:
        updated = self.db.scalar(
            text("""
            UPDATE drafts SET revision = revision + 1, source_yaml = :source,
                              updated_at = clock_timestamp()
            WHERE item_id = :id AND revision = :expected RETURNING revision
        """),
            {"id": item_id, "expected": expected_revision, "source": source},
        )
        if updated is None:
            raise RevisionConflict(f"Черновик {item_id}, ревизия {expected_revision} устарела")
        return self.draft(item_id)

    def version(self, version_id: UUID) -> Version:
        row = (
            self.db.execute(
                text("SELECT * FROM published_versions WHERE id = :id"), {"id": version_id}
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise KeyError(version_id)
        return Version.model_validate(row)

    def history(self, item_id: UUID) -> list[VersionRef]:
        rows = self.db.execute(
            text("""
            SELECT id, version_number AS version, sha256 FROM published_versions
            WHERE item_id = :id ORDER BY version_number
        """),
            {"id": item_id},
        ).mappings()
        return [VersionRef.model_validate(row) for row in rows]

    def restore(self, version_id: UUID, *, expected_revision: int) -> Draft:
        original = self.version(version_id)
        return self.save(
            original.item_id, original.source_yaml, expected_revision=expected_revision
        )

    def _dependencies(self, check: Check) -> tuple[Version, Version, Version]:
        scenario = self.version(check.scenario_version_id)
        rubric = self.version(check.rubric_version_id)
        requirements = self.version(check.requirements_version_id)
        if (scenario.kind, rubric.kind, requirements.kind) != (
            "scenario",
            "rubric",
            "hardware_requirements",
        ):
            raise ValueError("Неверный тип версии в конфигурации проверки")
        return scenario, rubric, requirements

    def _validate_check(self, check: Check) -> None:
        scenario, rubric, requirements = self._dependencies(check)
        parsed = parse_scenario(scenario.source_yaml)
        actual = HardwareRequirements.model_validate(requirements.document_jsonb)
        if actual.target != parsed.requirements.target or set(actual.requirements) != set(
            parsed.requirements.requirements
        ):
            raise ValueError("Требования к оборудованию не соответствуют сценарию")
        functions = {m.function for m in parsed.model.metrics}
        specified = {a.function for a in check.analysis}
        if specified != functions or len(check.analysis) != len(specified):
            raise ValueError("Для каждой функции анализа нужна ровно одна версия")
        ids = {m.id for m in parsed.model.metrics}
        for match in REF.finditer(json.dumps(rubric.document_jsonb)):
            scope, name, *_ = match[1].split(".")
            if scope != "metrics" or name not in ids:
                raise ValueError(f"Неизвестная метрика рубрики {match[1]}")

    def check_version(self, version_id: UUID) -> CheckVersion:
        version = self.version(version_id)
        check = Check.model_validate(version.document_jsonb)
        scenario, rubric, requirements = self._dependencies(check)
        return CheckVersion(
            schema_version="1.0",
            id=version.id,
            version=version.version_number,
            sha256=version.sha256,
            published_at=version.published_at,
            analysis=check.analysis,
            scenario=scenario.reference(),
            rubric=rubric.reference(),
            hardware_requirements=requirements.reference(),
        )

    def publish(self, item_id: UUID, *, expected_revision: int, comment: str = "") -> Version:
        # The draft row serializes publication and saves, including the first publication.
        draft = self.draft(item_id, lock=True)
        if draft.revision != expected_revision:
            raise RevisionConflict(
                f"Ожидалась ревизия {expected_revision}, получена {draft.revision}"
            )
        previous = (
            self.db.execute(
                text("""
            SELECT * FROM published_versions WHERE item_id = :id
            ORDER BY version_number DESC LIMIT 1
        """),
                {"id": item_id},
            )
            .mappings()
            .one_or_none()
        )
        if previous is not None and previous["draft_revision"] == draft.revision:
            return Version.model_validate(previous)
        doc = validate_document(draft.kind, draft.source_yaml)
        if isinstance(doc, Check):
            self._validate_check(doc)
        row = (
            self.db.execute(
                text("""
            INSERT INTO published_versions (
                id, item_id, kind, version_number, draft_revision, schema_version,
                source_yaml, document_jsonb, sha256, comment,
                scenario_version_id, rubric_version_id, requirements_version_id
            ) VALUES (
                :id, :item, :kind, :number, :revision, :schema,
                :source, CAST(:document AS jsonb), :sha256, :comment,
                :scenario, :rubric, :requirements
            ) RETURNING *
        """),
                {
                    "id": uuid4(),
                    "item": item_id,
                    "kind": draft.kind,
                    "number": 1 if previous is None else previous["version_number"] + 1,
                    "revision": draft.revision,
                    "schema": doc.schema_version,
                    "source": draft.source_yaml,
                    "document": doc.model_dump_json(by_alias=True, exclude_none=True),
                    "sha256": hashlib.sha256(draft.source_yaml.encode("utf8")).hexdigest(),
                    "comment": comment,
                    "scenario": doc.scenario_version_id if isinstance(doc, Check) else None,
                    "rubric": doc.rubric_version_id if isinstance(doc, Check) else None,
                    "requirements": doc.requirements_version_id if isinstance(doc, Check) else None,
                },
            )
            .mappings()
            .one()
        )
        return Version.model_validate(row)
