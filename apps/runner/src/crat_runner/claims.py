"""K2 work polling. Only the runner controller owns this journal and the API token."""

import sqlite3
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from time import monotonic_ns
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import ValidationError

from crat_contracts import api
from crat_contracts.rest import API_PREFIX, SUPPORTED, ErrorResponse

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
        conn = HTTPSConnection(self.host, self.port, context=self.tls, timeout=self.timeout)
        try:
            conn.request(
                "POST",
                API_PREFIX + "/runner/claims",
                claim.model_dump_json().encode(),
                {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    api.PROTOCOL_HEADER: credentials.protocol_version,
                    "Authorization": "Bearer " + credentials.token,
                },
            )
            response = conn.getresponse()
            if response.status == 204:
                return None
            maximum = 64 * 1024
            body = response.read(maximum + 1)
            if len(body) > maximum:
                raise ClaimError("Claim response too large")
            if response.status == 200:
                return api.Assignment.model_validate_json(body)
            error = ErrorResponse.model_validate_json(body)
            delay = response.getheader("Retry-After")
            raise Rejected(
                response.status,
                error.code,
                int(delay) if delay and delay.isdecimal() and len(delay) <= 9 else None,
            )
        except (OSError, HTTPException, ValueError, ValidationError):
            raise ClaimError("Claim response unavailable or invalid") from None
        finally:
            conn.close()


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
        if (
            job.request_id != claim.request_id
            or job.run.bench_id != auth.bench_id
            or job.profile != auth.profile
        ):
            raise ClaimError("Unexpected assignment")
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

    def active_run(self) -> UUID | None:
        row = self.db.execute(
            "SELECT run FROM runner_claims WHERE runner=?", (self.runner,)
        ).fetchone()
        return UUID(row[0]) if row and row[0] else None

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
