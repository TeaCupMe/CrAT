"""Scoped K5 monitoring of K2 work and technical alerts."""

from itertools import islice
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import Connection, text

from crat_contracts import staff
from crat_contracts.common import Contract
from crat_contracts.rest import API_PREFIX, ErrorResponse, PageQuery
from crat_runner.demo import DEMO_LAB_ID

from . import staff_access as access
from .idempotency import command_key, execute_once
from .pagination import Pagination, Position
from .queue_view import QueueQuery, entries
from .rest import ApiProblem
from .runner_store import now
from .staff_benches import session

router = APIRouter(
    prefix=API_PREFIX + "/staff/laboratories/{lab}",
    dependencies=[Depends(access.private_response)],
    responses={422: {"model": ErrorResponse}},
)


class NotificationQuery(PageQuery):
    severity: staff.Severity | None = None
    unread: bool | None = None


class ReadScope(Contract):
    lab: UUID


def _filters(lab: UUID, query: PageQuery) -> dict[str, str]:
    filters = query.model_dump(mode="json", exclude_none=True, exclude={"cursor", "limit"})
    return {"lab": str(lab)} | {key: str(val) for key, val in filters.items()}


@router.get("/queue", operation_id="listQueue")
def queue(request: Request, lab: UUID, query: Annotated[QueueQuery, Query()]) -> staff.QueuePage:
    with session(request) as (db, actor):
        access.require(db, actor, lab, "manage_benches")
        pager = Pagination(access.cursor_secret(), actor, "listQueue", _filters(lab, query))
        observed = now(db)
        rows = list(islice(entries(db, lab, query, pager.after(query)), query.limit + 1))
        page = pager.page(query, rows, lambda item: Position(created_at=item.since, id=item.id))
        options = tuple(
            db.scalars(
                text("""
            SELECT DISTINCT b.binding_id FROM submission_inputs i
            JOIN assignment_bindings b USING(instance_id,binding_id)
            WHERE b.lab_id=:lab AND b.lab_id<>:demo ORDER BY 1
        """),
                {"lab": lab, "demo": DEMO_LAB_ID},
            )
        )
        return staff.QueuePage(
            schema_version="1.0",
            items=page.items,
            next_cursor=page.next_cursor,
            observed_at=observed,
            binding_ids=options,
        )


NOTICES = """
    SELECT '1.0' AS schema_version,n.id,n.severity,n.code,n.created_at,n.resolved_at,r.read_at,
        CASE WHEN n.code IN ('BENCH_FAULT','INSTRUMENT_FAULT') THEN n.target_id END AS bench_id,
        CASE WHEN n.code IN ('NO_CAPACITY','LONG_WAIT') THEN n.target_id END AS work_id,
        nullif(n.instrument,'') AS instrument
    FROM queue_notifications n LEFT JOIN notification_reads r
        ON r.notification_id=n.id AND r.staff_id=:staff
    WHERE n.lab_id=:lab
"""


@router.get("/notifications", operation_id="listNotifications")
def notifications(
    request: Request, lab: UUID, query: Annotated[NotificationQuery, Query()]
) -> staff.NotificationPage:
    with session(request) as (db, actor):
        access.require(db, actor, lab, "manage_benches")
        pager = Pagination(access.cursor_secret(), actor, "listNotifications", _filters(lab, query))
        point = pager.after(query)
        params = {
            "lab": lab,
            "staff": actor.id,
            "severity": query.severity,
            "unread": query.unread,
            "time": point.created_at if point else None,
            "id": point.id if point else None,
            "limit": query.limit + 1,
        }
        rows = db.execute(
            text(
                NOTICES
                + """
            AND (CAST(:severity AS text) IS NULL OR n.severity=:severity)
            AND (CAST(:unread AS boolean) IS NULL OR (r.read_at IS NULL)=:unread)
            AND (CAST(:time AS timestamptz) IS NULL OR (n.created_at,n.id)<(:time,:id))
            ORDER BY n.created_at DESC,n.id DESC LIMIT :limit
        """
            ),
            params,
        )
        items = [staff.StaffNotification.model_validate(row) for row in rows.mappings()]
        page = pager.page(
            query, items, lambda item: Position(created_at=item.created_at, id=item.id)
        )
        count = db.execute(
            text("""
            SELECT count(*) FROM queue_notifications n WHERE n.lab_id=:lab AND NOT EXISTS (
                SELECT FROM notification_reads r WHERE r.staff_id=:staff AND r.notification_id=n.id
            )
        """),
            params,
        ).scalar_one()
        return staff.NotificationPage(
            schema_version="1.0", items=page.items, next_cursor=page.next_cursor, unread_count=count
        )


def _mark(db: Connection, lab: UUID, actor: UUID, notification: UUID) -> staff.StaffNotification:
    params = {"lab": lab, "id": notification, "staff": actor}
    db.execute(
        text("""
        INSERT INTO notification_reads(notification_id,staff_id)
        SELECT id,:staff FROM queue_notifications WHERE id=:id AND lab_id=:lab
        ON CONFLICT DO NOTHING
    """),
        params,
    )
    row = db.execute(text(NOTICES + " AND n.id=:id"), params).mappings().one_or_none()
    if row is None:
        raise ApiProblem(404, "not_found")
    return staff.StaffNotification.model_validate(row)


@router.post("/notifications/{notification}/read", operation_id="markNotificationRead")
def mark_read(request: Request, lab: UUID, notification: UUID) -> staff.StaffNotification:
    with session(request) as (db, actor):
        access.require(db, actor, lab, "manage_benches")
        return execute_once(
            db,
            actor,
            "markNotificationRead",
            command_key(request),
            notification,
            ReadScope(lab=lab),
            staff.StaffNotification,
            lambda: _mark(db, lab, actor.id, notification),
        )
