"""K2 work polling. Only the runner controller owns this journal and the API token."""

import sqlite3
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPResponse, HTTPSConnection
from time import monotonic_ns
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import ValidationError

from crat_contracts import api
from crat_contracts.rest import API_PREFIX, REQUEST_ID, SUPPORTED, ErrorResponse

type Send = Callable[[api.RunnerCredentials, api.Claim], api.Assignment | None]


class ClaimError(Exception):
    """No assignment granted. Never log an untrusted response, lease or credential."""


class Rejected(ClaimError):
    def __init__(self, status: int, code: str, retry_after: int | None = None):
        self.status = status
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"Claim rejected (HTTP {status})")


class Expired(ClaimError):
    pass


@dataclass(frozen=True)
class Reservation:
    assignment: api.Assignment = field(repr=False)
    deadline_ns: int

    def require_active(self, now_ns: int) -> None:
        if now_ns >= self.deadline_ns:
            raise Expired("Lease expired")


class HTTPSClaims:
    """Direct, verified TLS only. No redirects or implicit POST retries."""

    def __init__(self, origin: str, *, ca_file: str | None = None, timeout: float = 10):
        target = urlsplit(origin)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username is not None
            or target.path not in ("", "/")
            or target.query
            or target.fragment
        ):
            raise ValueError("Expected an HTTPS origin")
        self.host = target.hostname
        self.port = target.port
        self.tls = ssl.create_default_context(cafile=ca_file)
        self.timeout = timeout

    def __call__(
        self, credentials: api.RunnerCredentials, claim: api.Claim
    ) -> api.Assignment | None:
        body = self._request(credentials, "/claims", claim.model_dump_json().encode())
        if body is None:
            return None
        try:
            job = api.Assignment.model_validate_json(body, strict=True)
        except ValidationError:
            raise ClaimError("Invalid assignment") from None
        _verify_assignment(credentials, claim, job)
        return job

    def heartbeat(
        self, credentials: api.RunnerCredentials, health: api.Heartbeat
    ) -> api.HeartbeatAck:
        body = self._request(credentials, "/heartbeats", health.model_dump_json().encode())
        if body is None:
            raise ClaimError("Missing heartbeat acknowledgement")
        try:
            ack = api.HeartbeatAck.model_validate_json(body, strict=True)
        except ValidationError:
            raise ClaimError("Invalid heartbeat acknowledgement") from None
        if ack.protocol_version != credentials.protocol_version:
            raise ClaimError("Unexpected protocol version")
        return ack

    def renew(
        self, credentials: api.RunnerCredentials, run_id: UUID, request: api.Renewal
    ) -> api.Lease:
        body = self._request(
            credentials, f"/runs/{run_id}/renewals", request.model_dump_json().encode()
        )
        if body is None:
            raise ClaimError("Missing renewal acknowledgement")
        try:
            lease = api.Lease.model_validate_json(body, strict=True)
        except ValidationError:
            raise ClaimError("Invalid renewal acknowledgement") from None
        if lease.run_id != run_id or lease.lease_id != request.lease_id:
            raise ClaimError("Unexpected renewal")
        return lease

    def snapshot(self, credentials: api.RunnerCredentials, run_id: UUID) -> api.RunSnapshot:
        body = self._request(credentials, f"/runs/{run_id}")
        if body is None:
            raise ClaimError("Missing run snapshot")
        try:
            snapshot = api.RunSnapshot.model_validate_json(body, strict=True)
        except ValidationError:
            raise ClaimError("Invalid run snapshot") from None
        if snapshot.run.id != run_id or snapshot.run.bench_id != credentials.bench_id:
            raise ClaimError("Unexpected run snapshot")
        return snapshot

    def _request(
        self, credentials: api.RunnerCredentials, path: str, payload: bytes | None = None
    ) -> bytes | None:
        conn = HTTPSConnection(self.host, self.port, context=self.tls, timeout=self.timeout)
        try:
            headers = {
                "Accept": "application/json",
                api.PROTOCOL_HEADER: credentials.protocol_version,
                "Authorization": "Bearer " + credentials.token,
            }
            if payload is not None:
                headers["Content-Type"] = "application/json"
            conn.request(
                "GET" if payload is None else "POST",
                API_PREFIX + "/runner" + path,
                payload,
                headers,
            )
            response = conn.getresponse()
            request_id = UUID(response.getheader(REQUEST_ID) or "")
            cache = (response.getheader("Cache-Control") or "").lower()
            if "no-store" not in (item.strip() for item in cache.split(",")):
                raise ClaimError("Missing no-store directive")
            if response.status == 204 and payload is not None:
                if (
                    response.getheader("Content-Length") not in (None, "0")
                    or response.getheader("Transfer-Encoding") is not None
                ):
                    raise ClaimError("Unexpected content on empty claim")
                return None
            if response.status != 200 and not 400 <= response.status < 600:
                raise ClaimError("Unexpected HTTP status")
            body = _read_json(response)
            if response.status == 200:
                return body
            error = ErrorResponse.model_validate_json(body, strict=True)
            retryable = response.status in (429, 503)
            if error.request_id != request_id or error.retryable != retryable:
                raise ClaimError("Inconsistent error response")
            delay = response.getheader("Retry-After") if retryable else None
            if delay is not None and not (
                delay.isascii() and delay.isdecimal() and len(delay) <= 9
            ):
                raise ClaimError("Invalid retry delay")
            raise Rejected(response.status, error.code, int(delay) if delay else None)
        except (OSError, HTTPException, ValueError):
            raise ClaimError("Runner response unavailable or invalid") from None
        finally:
            conn.close()


def _read_json(response: HTTPResponse) -> bytes:
    maximum = 64 * 1024
    media = (response.getheader("Content-Type") or "").partition(";")[0].strip().lower()
    if media != "application/json" or response.getheader("Content-Encoding") is not None:
        raise ClaimError("Unexpected response type")
    length = response.getheader("Content-Length")
    transfer = response.getheader("Transfer-Encoding")
    if transfer is not None:
        if length is not None or not response.chunked:
            raise ClaimError("Invalid transfer encoding")
    elif length is None or not length.isascii() or not length.isdecimal() or int(length) > maximum:
        raise ClaimError("Invalid response length")
    # read(n) can silently return a shorter, still parseable JSON object on EOF.
    body = response.read(maximum + 1)
    if len(body) > maximum or (length is not None and len(body) != int(length)):
        raise ClaimError("Incomplete or oversized response")
    return body


def _verify_assignment(auth: api.RunnerCredentials, claim: api.Claim, job: api.Assignment) -> None:
    if (
        job.request_id != claim.request_id
        or job.run.bench_id != auth.bench_id
        or job.profile != auth.profile
    ):
        raise ClaimError("Unexpected assignment")


class ClaimClient:
    """One outstanding poll per registered runner. The caller schedules retries."""

    def __init__(
        self,
        db: sqlite3.Connection,
        credentials: api.RunnerCredentials,
        send: Send,
        *,
        clock: Callable[[], int] = monotonic_ns,
    ):
        self.db = db
        self.credentials = credentials
        self.send = send
        self.clock = clock
        self.runner = str(credentials.runner_id)
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS runner_claims(
                runner TEXT PRIMARY KEY, request TEXT NOT NULL, run TEXT
            )""")

            db.execute("""CREATE TABLE IF NOT EXISTS runner_renewals(
                runner TEXT PRIMARY KEY, run TEXT NOT NULL, request_id TEXT NOT NULL
            )""")

    def poll(self, health: api.Heartbeat, ack: api.HeartbeatAck) -> Reservation | None:
        auth = self.credentials
        if (
            health.state != "READY"
            or ack.action != "CONTINUE"
            or health.profile != auth.profile
            or ack.profile != auth.profile
            or ack.protocol_version != auth.protocol_version
            or ack.protocol_version not in SUPPORTED.runner_protocols
            or ack.protocol_version not in health.supported_protocols
            or SUPPORTED.schema_version not in health.supported_schemas
        ):
            raise ClaimError("Bench is not ready")
        available = tuple(i.instrument for i in health.instruments if i.status == "AVAILABLE")
        proposed = api.Claim(
            schema_version="1.0", request_id=uuid4(), available_instruments=available
        )
        # The exact original request must survive a process exit before any network I/O.
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO runner_claims(runner,request) VALUES (?,?)",
                (self.runner, proposed.model_dump_json()),
            )
            body, active = self.db.execute(
                "SELECT request,run FROM runner_claims WHERE runner=?", (self.runner,)
            ).fetchone()
        if active:
            raise ClaimError("Resolve the existing run before polling")
        claim = api.Claim.model_validate_json(body)
        # Replay the original request even when an optional instrument disappeared.
        # Reconcile the outcome before deciding whether the job may be handed off.
        missing = not set(claim.available_instruments).issubset(available)

        sent = self.clock()
        try:
            job = self.send(auth, claim)
        except Rejected as exc:
            if exc.status == 409 and exc.code == "lease_expired":
                self._finish_poll(body, None)
                raise Expired("Server lease expired") from None
            if missing and exc.status == 409 and exc.code == "bench_not_ready":
                # A first request rejected by the server has no reservation.
                self._finish_poll(body, None)
            raise
        if job is None:
            self._finish_poll(body, None)
            return None
        _verify_assignment(auth, claim, job)
        reservation = Reservation(job, job.lease.local_deadline_ns(sent))
        reservation.require_active(self.clock())
        if missing:
            # Do not start or forget a live reservation. Retry its exact request
            # until expiry or a fresh diagnosis restores all instruments.
            raise ClaimError("Pending claim requires unavailable instruments")
        self._finish_poll(body, job.run.id)
        reservation.require_active(self.clock())
        return reservation

    def _finish_poll(self, body: str, run: UUID | None) -> None:
        with self.db:
            if run is None:
                result = self.db.execute(
                    """DELETE FROM runner_claims
                    WHERE runner=? AND request=? AND run IS NULL""",
                    (self.runner, body),
                )
            else:
                result = self.db.execute(
                    """UPDATE runner_claims SET run=?
                    WHERE runner=? AND request=? AND run IS NULL""",
                    (str(run), self.runner, body),
                )
            if result.rowcount != 1:
                raise ClaimError("Claim already handled")

    def renew(
        self,
        reservation: Reservation,
        send: Callable[[api.RunnerCredentials, UUID, api.Renewal], api.Lease],
    ) -> Reservation:
        """Retry one pending renewal until acknowledged, never across a local expiry."""
        job = reservation.assignment
        run_id = job.run.id
        if job.run.bench_id != self.credentials.bench_id:
            raise ClaimError("Unexpected bench")
        key = (self.runner, str(run_id))
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO runner_renewals(runner,run,request_id)
                SELECT runner,run,? FROM runner_claims WHERE runner=? AND run=?""",
                (str(uuid4()), *key),
            )
            row = self.db.execute(
                "SELECT request_id FROM runner_renewals WHERE runner=? AND run=?", key
            ).fetchone()
            if not row:
                raise ClaimError("Unknown run")
        request = api.Renewal(
            schema_version="1.0", lease_id=job.lease.lease_id, request_id=UUID(row[0])
        )
        sent = self.clock()
        reservation.require_active(sent)
        try:
            lease = send(self.credentials, run_id, request)
        except Rejected as exc:
            if exc.status == 409 and exc.code in ("lease_expired", "lease_mismatch"):
                raise Expired("Server refused the lease") from None
            raise
        if (
            lease.run_id != run_id
            or lease.lease_id != request.lease_id
            or lease.server_time < job.lease.server_time
            or lease.expires_at < job.lease.expires_at
        ):
            raise ClaimError("Unexpected renewal")
        updated = Reservation(
            job.model_copy(update={"lease": lease}), lease.local_deadline_ns(sent)
        )
        with self.db:
            result = self.db.execute(
                "DELETE FROM runner_renewals WHERE runner=? AND run=? AND request_id=?",
                (*key, row[0]),
            )
            if result.rowcount != 1:
                raise ClaimError("Renewal already handled")
        now = self.clock()
        reservation.require_active(now)
        updated.require_active(now)
        return updated

    def active_run(self) -> UUID | None:
        row = self.db.execute(
            "SELECT run FROM runner_claims WHERE runner=?", (self.runner,)
        ).fetchone()
        return UUID(row[0]) if row and row[0] else None

    def reconcile(
        self, fetch: Callable[[api.RunnerCredentials, UUID], api.RunSnapshot]
    ) -> api.RunSnapshot | None:
        """Inspect a recorded run after restart. Never replay physical work here."""
        run_id = self.active_run()
        if run_id is None:
            return None
        snapshot = fetch(self.credentials, run_id)
        if snapshot.run.id != run_id or snapshot.run.bench_id != self.credentials.bench_id:
            raise ClaimError("Unexpected run snapshot")
        if snapshot.lease is None:
            self.confirm_terminal(snapshot)
        return snapshot

    def confirm_terminal(self, snapshot: api.RunSnapshot) -> None:
        if snapshot.run.bench_id != self.credentials.bench_id or snapshot.lease is not None:
            raise ClaimError("Expected a terminal snapshot for this bench")
        with self.db:
            if (
                self.db.execute(
                    "DELETE FROM runner_claims WHERE runner=? AND run=?",
                    (self.runner, str(snapshot.run.id)),
                ).rowcount
                != 1
            ):
                raise ClaimError("Unknown run")
            self.db.execute(
                "DELETE FROM runner_renewals WHERE runner=? AND run=?",
                (self.runner, str(snapshot.run.id)),
            )
