"""Idempotent staff commands in the caller's PostgreSQL transaction."""

import hashlib
import json
from collections.abc import Callable
from uuid import UUID

from fastapi import Request
from sqlalchemy import Connection, text

from crat_contracts.common import Contract
from crat_contracts.rest import IDEMPOTENCY_KEY

from .authorization import Principal
from .rest import ApiProblem


def command_key(request: Request) -> UUID:
    keys = request.headers.getlist(IDEMPOTENCY_KEY)
    if len(keys) == 1:
        try:
            key = UUID(keys[0])
            if str(key) == keys[0].lower():
                return key
        except ValueError:
            pass
    raise ApiProblem(400, "invalid_idempotency_key")


def execute_once[T: Contract](
    db: Connection,
    actor: Principal,
    operation: str,
    key: UUID,
    target: UUID | None,
    body: Contract,
    result_type: type[T],
    action: Callable[[], T],
) -> T:
    """Run after authorization, including on retries. Only store safe, successful replies."""
    if actor.audience != "staff":
        raise ApiProblem(403, "forbidden")
    if not db.in_transaction():
        raise RuntimeError("Команда требует открытой транзакции")
    encoded = json.dumps(
        [str(target), body.model_dump(mode="json")],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    fingerprint = hashlib.sha256(encoded).hexdigest()
    params = {"actor": actor.id, "operation": operation, "key": key}
    # The lock also covers the first call, before a row exists. Hash collisions only serialize.
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"staff:{actor.id}:{operation}:{key}"},
    )
    previous = (
        db.execute(
            text("""
        SELECT fingerprint,response FROM staff_command_results
        WHERE actor_id=:actor AND operation=:operation AND request_key=:key
    """),
            params,
        )
        .mappings()
        .one_or_none()
    )
    if previous is not None:
        if previous["fingerprint"] != fingerprint:
            raise ApiProblem(409, "idempotency_conflict")
        return result_type.model_validate(previous["response"])
    with db.begin_nested():
        result = result_type.model_validate(action())
        db.execute(
            text("""
            INSERT INTO staff_command_results(actor_id,operation,request_key,fingerprint,response)
            VALUES (:actor,:operation,:key,:fingerprint,CAST(:response AS jsonb))
        """),
            params | {"fingerprint": fingerprint, "response": result.model_dump_json()},
        )
        return result
