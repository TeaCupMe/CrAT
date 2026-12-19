"""HTTP v1 response handling shared by live routes and the design catalog."""

from typing import Any, Literal
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint

from crat_contracts.api import Heartbeat, MonitorHeartbeat, Registration
from crat_contracts.rest import REQUEST_ID, SUPPORTED, ErrorResponse, FieldIssue, select_protocol

REQUEST_HEADERS = {REQUEST_ID: {"required": True, "schema": {"type": "string", "format": "uuid"}}}

# Keep bodies stable across framework upgrades. Never expose exception text or input.
ERRORS = {
    400: ("bad_request", "Некорректный запрос"),
    401: ("unauthenticated", "Требуется аутентификация"),
    403: ("forbidden", "Доступ запрещён"),
    404: ("not_found", "Ресурс не найден"),
    405: ("method_not_allowed", "Метод не поддерживается"),
    409: ("conflict", "Конфликт с текущим состоянием"),
    413: ("payload_too_large", "Превышен допустимый размер данных"),
    415: ("unsupported_media_type", "Неподдерживаемый формат данных"),
    422: ("validation_error", "Проверьте параметры запроса"),
    429: ("rate_limited", "Превышен лимит запросов"),
    500: ("internal_error", "Внутренняя ошибка сервера"),
    503: ("unavailable", "Сервис временно недоступен"),
}


def error_spec(status: int) -> dict[str, Any]:
    headers: dict[str, Any] = dict(REQUEST_HEADERS)
    if status in (429, 503):
        headers["Retry-After"] = {"schema": {"type": "integer", "minimum": 0}}
    if status == 401:
        headers["WWW-Authenticate"] = {"schema": {"type": "string"}}
    return {"description": ERRORS[status][1], "headers": headers}


def public_responses() -> dict[int | str, dict[str, Any]]:
    return {
        200: {"headers": REQUEST_HEADERS},
        **{
            status: {**error_spec(status), "model": ErrorResponse}
            for status in (404, 405, 500, 503)
        },
    }


class ApiProblem(HTTPException):
    """Use only public, constant error codes. The message is supplied by the server."""

    def __init__(self, status: int, code: str, *, headers: dict[str, str] | None = None):
        super().__init__(status, headers=headers)
        self.code = code


def negotiate(registration: Registration | Heartbeat | MonitorHeartbeat) -> str:
    protocol = select_protocol(registration.supported_protocols)
    if protocol is None or SUPPORTED.schema_version not in registration.supported_schemas:
        raise ApiProblem(409, "incompatible_version")
    return protocol


def _issue(error: dict[str, Any]) -> FieldIssue:
    loc = error.get("loc", ())
    source: Literal["body", "query", "path", "header", "cookie"] = "body"
    if loc and loc[0] in ("body", "query", "path", "header", "cookie"):
        source = loc[0]
    # Unknown field names can contain user data. Do not return arbitrary input keys.
    path = (
        tuple(loc[1:])
        if error["type"]
        in ("missing", "int_parsing", "greater_than_equal", "less_than_equal", "uuid_parsing")
        else ()
    )
    return FieldIssue(source=source, path=path, code=error["type"])


async def error_response(request: Request, exc: Exception) -> Response:
    headers: dict[str, str] = {}
    issues: tuple[FieldIssue, ...] = ()
    if isinstance(exc, RequestValidationError):
        status = 400 if any(e["type"] == "json_invalid" for e in exc.errors()) else 422
        issues = tuple(_issue(dict(error)) for error in exc.errors()[:32])
    elif isinstance(exc, HTTPException):
        status = exc.status_code
        headers = {
            name: value
            for name, value in (exc.headers or {}).items()
            if name.lower() in ("www-authenticate", "retry-after", "allow")
        }
    else:
        status = 500
    code, message = ERRORS.get(status, ("request_failed", "Ошибка запроса"))
    request_id = request.state.request_id
    body = ErrorResponse(
        code=exc.code if isinstance(exc, ApiProblem) else code,
        message=message,
        request_id=request_id,
        issues=issues,
        retryable=status in (429, 503),
    )
    headers[REQUEST_ID] = str(request_id)
    headers["Cache-Control"] = "no-store"
    return JSONResponse(body.model_dump(mode="json"), status_code=status, headers=headers)


async def identify(request: Request, call_next: RequestResponseEndpoint) -> Response:
    request.state.request_id = uuid4()
    response = await call_next(request)
    response.headers[REQUEST_ID] = str(request.state.request_id)
    return response


def install_rest(app: FastAPI) -> None:
    app.middleware("http")(identify)
    for error in (HTTPException, RequestValidationError, Exception):
        app.add_exception_handler(error, error_response)
