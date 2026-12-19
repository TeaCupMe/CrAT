"""Shared REST v1 wire conventions, independent of FastAPI and the database."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from .common import Contract, Document, Text

API_PREFIX = "/api/v1"
REQUEST_ID = "X-Request-ID"
CSRF_HEADER = "X-CSRF-Token"
SESSION_COOKIE = "crat_session"
IDEMPOTENCY_KEY = "Idempotency-Key"
type Version = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")]
type Versions = Annotated[tuple[Version, ...], Field(min_length=1)]
type Audience = Literal["lms", "runner", "staff"]
type Cursor = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=1024)]


class ApiVersions(Document):
    api_major: Literal[1]
    document_versions: Versions
    runner_protocols: Versions


SUPPORTED = ApiVersions(
    schema_version="1.0", api_major=1, document_versions=("1.0",), runner_protocols=("1.1", "1.0")
)


def select_protocol(
    offered: tuple[str, ...], supported: tuple[str, ...] = SUPPORTED.runner_protocols
) -> str | None:
    """Server preference order. Only explicitly supported versions may be selected."""
    return next((version for version in supported if version in offered), None)


class ApiError(Contract):
    code: Text
    message: Text


class FieldIssue(Contract):
    source: Literal["body", "query", "path", "header", "cookie"]
    path: tuple[str | int, ...]
    code: Text


class ErrorResponse(ApiError):
    request_id: UUID
    retryable: bool
    issues: tuple[FieldIssue, ...] = ()


class PageQuery(Contract):
    limit: Annotated[int, Field(ge=1, le=100)] = 50
    cursor: Cursor | None = None


class Page[T](Document):
    items: tuple[T, ...]
    next_cursor: Cursor | None
