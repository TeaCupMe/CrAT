"""Keyset pagination by (created_at, id), newest first."""

import base64
import binascii
import hmac
import json
from collections.abc import Callable, Sequence
from uuid import UUID

from pydantic import AwareDatetime

from crat_contracts.common import Contract
from crat_contracts.rest import Page, PageQuery

from .authorization import Principal
from .rest import ApiProblem


class Position(Contract):
    created_at: AwareDatetime
    id: UUID


class Pagination:
    def __init__(
        self, secret: bytes, principal: Principal, operation: str, filters: dict[str, str]
    ):
        if not secret:
            raise ValueError("Не задан ключ подписи курсора")
        context = json.dumps(
            ["v1", principal.audience, str(principal.id), operation, filters],
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        self._key = hmac.digest(secret, context, "sha256")

    def _encode(self, point: Position) -> str:
        raw = point.model_dump_json().encode()
        return (
            base64.urlsafe_b64encode(raw + hmac.digest(self._key, raw, "sha256"))
            .rstrip(b"=")
            .decode()
        )

    def after(self, query: PageQuery) -> Position | None:
        if query.cursor is None:
            return None
        try:
            encoded = query.cursor
            signed = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            raw, mac = signed[:-32], signed[-32:]
            if not hmac.compare_digest(mac, hmac.digest(self._key, raw, "sha256")):
                raise ValueError
            point = Position.model_validate_json(raw)
            if self._encode(point) != encoded:
                raise ValueError
            return point
        except (ValueError, binascii.Error):
            raise ApiProblem(400, "invalid_cursor") from None

    def page[T](
        self, query: PageQuery, rows: Sequence[T], position: Callable[[T], Position]
    ) -> Page[T]:
        """The caller has already filtered authorized rows and selected limit + 1."""
        items = tuple(rows[: query.limit])
        cursor = self._encode(position(items[-1])) if len(rows) > query.limit else None
        return Page(schema_version="1.0", items=items, next_cursor=cursor)
