"""Bounded multipart reader for a raw DUT image and K4 or K5 metadata."""

from fastapi import Request
from pydantic import ValidationError
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header

from crat_contracts.common import Document
from crat_contracts.moodle import MoodleSubmission
from crat_scenario.image import MAX_FIRMWARE_BYTES

from .rest import ApiProblem

LIMITS = {b"metadata": 16 * 1024, b"firmware": MAX_FIRMWARE_BYTES}
MAX_BODY = sum(LIMITS.values()) + 16 * 1024


class _Parts:
    def __init__(self) -> None:
        self.headers: dict[bytes, bytes] = {}
        self.field = bytearray()
        self.value = bytearray()
        self.parts: dict[bytes, bytearray] = {}
        self.name = b""
        self.complete = False

    def header_field(self, data: bytes, start: int, end: int) -> None:
        self.field.extend(data[start:end])

    def header_value(self, data: bytes, start: int, end: int) -> None:
        self.value.extend(data[start:end])

    def header_end(self) -> None:
        field = bytes(self.field).lower()
        if field in self.headers:
            raise ApiProblem(400, "bad_request")
        self.headers[field] = bytes(self.value)
        self.field.clear()
        self.value.clear()

    def begin_data(self) -> None:
        disposition, options = parse_options_header(self.headers.get(b"content-disposition"))
        self.name = options.get(b"name", b"")
        if (
            disposition != b"form-data"
            or self.name not in LIMITS
            or self.name in self.parts
            or b"content-transfer-encoding" in self.headers
        ):
            raise ApiProblem(400, "bad_request")
        mime, params = parse_options_header(self.headers.get(b"content-type"))
        if self.name == b"metadata":
            if mime != b"application/json" or params.get(b"charset", b"utf-8").lower() != b"utf-8":
                raise ApiProblem(415, "unsupported_media_type")
        elif mime != b"application/octet-stream":
            raise ApiProblem(415, "unsupported_media_type")
        self.parts[self.name] = bytearray()
        self.headers.clear()

    def data(self, data: bytes, start: int, end: int) -> None:
        part = self.parts[self.name]
        if len(part) + end - start > LIMITS[self.name]:
            raise ApiProblem(413, "payload_too_large")
        part.extend(data[start:end])

    def finish(self) -> None:
        self.complete = True


async def read_form[T: Document](request: Request, model: type[T]) -> tuple[T, bytes]:
    if len(request.headers.getlist("content-type")) != 1 or "content-encoding" in request.headers:
        raise ApiProblem(415, "unsupported_media_type")
    mime, params = parse_options_header(request.headers["content-type"])
    if mime != b"multipart/form-data":
        raise ApiProblem(415, "unsupported_media_type")
    boundary = params.get(b"boundary")
    if not boundary:
        raise ApiProblem(400, "bad_request")
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal() or len(length) > 20:
            raise ApiProblem(400, "bad_request")
        if int(length) > MAX_BODY:
            raise ApiProblem(413, "payload_too_large")
    parts = _Parts()
    try:
        parser = MultipartParser(
            boundary,
            callbacks={
                "on_header_field": parts.header_field,
                "on_header_value": parts.header_value,
                "on_header_end": parts.header_end,
                "on_headers_finished": parts.begin_data,
                "on_part_data": parts.data,
                "on_end": parts.finish,
            },
            max_header_count=12,
            max_header_size=4096,
        )
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > MAX_BODY:
                raise ApiProblem(413, "payload_too_large")
            if chunk:
                parser.write(chunk)
        parser.finalize()
    except FormParserError:
        raise ApiProblem(400, "bad_request") from None
    if not parts.complete or parts.parts.keys() != LIMITS.keys():
        raise ApiProblem(400, "bad_request")
    try:
        metadata = model.model_validate_json(parts.parts[b"metadata"])
    except ValidationError:
        raise ApiProblem(422, "validation_error") from None
    return metadata, bytes(parts.parts[b"firmware"])


async def read_submission(request: Request) -> tuple[MoodleSubmission, bytes]:
    metadata, image = await read_form(request, MoodleSubmission)
    # PostgreSQL text and jsonb cannot contain U+0000. Keep the B-tree key bounded.
    for item in (
        metadata.course_id,
        metadata.assignment_id,
        metadata.student_id,
        metadata.external_attempt_id,
    ):
        if "\x00" in item or len(item.encode()) > 512:
            raise ApiProblem(422, "validation_error")
    return metadata, image
