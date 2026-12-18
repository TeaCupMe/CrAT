"""The multipart limits also apply without Content-Length or convenient chunk boundaries."""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import Request
from starlette.types import Message

from crat_contracts.moodle import MoodleSubmission
from crat_server.rest import ApiProblem
from crat_server.submission_form import MAX_BODY, read_submission


def _stream(pieces: Iterator[bytes]) -> Request:
    async def receive() -> Message:
        part = next(pieces, b"")
        return {"type": "http.request", "body": part, "more_body": bool(part)}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"content-type", b'multipart/form-data; boundary="XYZ"')],
        },
        receive,
    )


def test_chunked_moodle_submission() -> None:
    example = Path(__file__).resolve().parents[3] / "examples/contracts/moodle.json"
    item = json.loads(example.read_bytes())["submissions"][0]
    expected = MoodleSubmission.model_validate(item["metadata"])
    raw = bytes.fromhex(item["firmware_hex"])
    body = (
        b'--XYZ\r\nContent-Disposition: form-data; name="firmware"\r\n'
        b"Content-Type: application/octet-stream\r\n\r\n"
        + raw
        + b'\r\n--XYZ\r\nContent-Disposition: form-data; name="metadata"\r\n'
        b"Content-Type: application/json\r\n\r\n"
        + expected.model_dump_json().encode()
        + b"\r\n--XYZ--\r\n"
    )
    for size in (1, 7, 128):
        request = _stream(body[i : i + size] for i in range(0, len(body), size))
        assert asyncio.run(read_submission(request)) == (expected, raw)


def test_chunked_limit_stops_before_reading_next_chunk() -> None:
    def overflow() -> Iterator[bytes]:
        yield b"--XYZ\r\n"
        yield b"x" * MAX_BODY
        pytest.fail("The parser consumed the rest of an oversized upload")

    with pytest.raises(ApiProblem) as error:
        asyncio.run(read_submission(_stream(overflow())))
    assert error.value.status_code == 413
