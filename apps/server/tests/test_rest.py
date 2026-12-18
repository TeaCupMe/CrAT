from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from crat_contracts.api import Registration
from crat_contracts.rest import (
    REQUEST_ID,
    SUPPORTED,
    Audience,
    ErrorResponse,
    PageQuery,
    select_protocol,
)
from crat_server.authorization import Principal, authorize
from crat_server.idempotency import command_key
from crat_server.main import app
from crat_server.pagination import Pagination, Position
from crat_server.rest import ApiProblem, install_rest, negotiate


def test_public_versions_and_error_correlation() -> None:
    with TestClient(app) as client:
        response = client.get("/api/v1/system/versions")
        assert response.json() == SUPPORTED.model_dump(mode="json")
        old = UUID(response.headers[REQUEST_ID])
        for url, method, status in [
            ("/api/v1/not-found", "GET", 404),
            ("/api/v1/system/health", "POST", 405),
        ]:
            reply = client.request(method, url, headers={REQUEST_ID: str(old)})
            assert reply.status_code == status
            error = ErrorResponse.model_validate(reply.json())
            assert error.request_id == UUID(reply.headers[REQUEST_ID]) != old
            assert not error.retryable and reply.headers["cache-control"] == "no-store"
            if status == 405:
                assert "GET" in reply.headers["allow"]


def test_validation_and_unexpected_failures_do_not_echo_input() -> None:
    api = FastAPI()
    install_rest(api)

    @api.post("/query")
    def query(body: PageQuery) -> PageQuery:
        return body

    @api.get("/failure")
    def failure() -> None:
        raise RuntimeError("test-secret")

    @api.get("/busy")
    def busy() -> None:
        raise HTTPException(
            429, "test-secret", headers={"Retry-After": "30", "X-Unsafe": "test-secret"}
        )

    with TestClient(api, raise_server_exceptions=False) as client:
        invalid = client.post("/query", json={"limit": 101, "test-secret": "test-secret"})
        assert invalid.status_code == 422
        assert invalid.json()["issues"][0]["path"] == ["limit"]
        broken = client.post("/query", content="{", headers={"Content-Type": "application/json"})
        assert broken.status_code == 400
        busy_response = client.get("/busy")
        assert busy_response.headers["retry-after"] == "30" and busy_response.json()["retryable"]
        assert "x-unsafe" not in busy_response.headers
        failed = client.get("/failure")
        assert failed.status_code == 500
        for response in (invalid, broken, busy_response, failed):
            error = ErrorResponse.model_validate(response.json())
            assert str(error.request_id) == response.headers[REQUEST_ID]
            assert "test-secret" not in response.text


def test_credential_namespaces_and_staff_command_headers() -> None:
    api = FastAPI()
    install_rest(api)
    staff = Principal("staff", uuid4(), "csrf-value")
    runner = Principal("runner", uuid4())
    lms = Principal("lms", uuid4())

    def verify(audience: Audience, token: str) -> Principal | None:
        return {"cookie": staff, "probe": runner, "moodle": lms}.get(token)

    @api.get("/{group}")
    def read(group: Audience, request: Request) -> UUID:
        return authorize(request, group, verify).id

    @api.post("/staff")
    def write(request: Request) -> UUID:
        authorize(request, "staff", verify)
        return command_key(request)

    with TestClient(api) as client:
        for group, token, expected in (("runner", "probe", runner), ("lms", "moodle", lms)):
            assert client.get(
                "/" + group, headers={"Authorization": "Bearer " + token}
            ).json() == str(expected.id)
        denied = client.get("/lms", headers={"Authorization": "Bearer probe"})
        assert denied.status_code == 401 and "Bearer" in denied.headers["www-authenticate"]
        assert (
            client.get("/runner", headers=[("Authorization", "Bearer probe")] * 2).status_code
            == 401
        )
        assert client.get("/staff", headers={"Authorization": "Bearer cookie"}).status_code == 401
        client.cookies.set("crat_session", "cookie")
        assert client.get("/staff").json() == str(staff.id)
        assert client.get("/runner").status_code == 401
        assert client.post("/staff").status_code == 403
        assert client.post("/staff", headers={"X-CSRF-Token": "wrong"}).status_code == 403
        csrf = {"X-CSRF-Token": "csrf-value"}
        assert client.post("/staff", headers=csrf).status_code == 400
        assert client.post("/staff", headers=csrf | {"Idempotency-Key": "bad"}).status_code == 400
        key = str(uuid4())
        assert client.post("/staff", headers=csrf | {"Idempotency-Key": key}).json() == key


def test_version_preference_and_unknown_protocol() -> None:
    assert select_protocol(("1.0", "1.1"), ("1.1", "1.0")) == "1.1"
    assert select_protocol(("1.0",), ("1.1", "1.0")) == "1.0"
    assert select_protocol(("1.2",), ("1.1", "1.0")) is None
    registration = Registration(
        schema_version="1.0",
        token="mock",
        runner_version="2.0.0",
        supported_schemas=("1.0",),
        supported_protocols=("1.0", "2.0"),
    )
    assert negotiate(registration) == "1.0"
    for field in ("supported_protocols", "supported_schemas"):
        with pytest.raises(ApiProblem) as exc:
            negotiate(registration.model_copy(update={field: ("2.0",)}))
        assert exc.value.status_code == 409 and exc.value.code == "incompatible_version"


def test_cursor_scopes_and_end_of_list() -> None:
    principal = Principal("staff", uuid4())
    pages = Pagination(b"key", principal, "versions", {"lab": "a"})
    points = [Position(created_at=datetime.now(UTC), id=uuid4()) for _ in range(3)]
    points.sort(key=lambda item: (item.created_at, item.id), reverse=True)
    query = PageQuery(limit=2)
    assert pages.after(query) is None
    page = pages.page(query, points, lambda p: p)
    assert page.items == tuple(points[:2]) and page.next_cursor
    following = PageQuery(limit=2, cursor=page.next_cursor)
    assert pages.after(following) == points[1]
    assert pages.page(following, points[2:], lambda p: p).next_cursor is None
    for invalid in (
        Pagination(b"key", Principal("staff", uuid4()), "versions", {"lab": "a"}),
        Pagination(b"key", principal, "versions", {"lab": "b"}),
        Pagination(b"key", principal, "attempts", {"lab": "a"}),
        Pagination(b"other", principal, "versions", {"lab": "a"}),
    ):
        with pytest.raises(ApiProblem, match="400"):
            invalid.after(following)
    with pytest.raises(ApiProblem):
        pages.after(PageQuery(cursor=page.next_cursor + "a"))
    for value in (0, 101):
        with pytest.raises(ValidationError):
            PageQuery(limit=value)
