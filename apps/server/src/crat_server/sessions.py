"""S1 local staff accounts and server-managed session transitions."""

import argparse
import getpass
import hashlib
import hmac
import secrets
from datetime import UTC, datetime
from functools import cache
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from argon2.low_level import Type
from fastapi import Request, Response
from sqlalchemy import Connection, Engine, text

from crat_contracts.rest import SESSION_COOKIE, Audience
from crat_contracts.staff import Identity, Login, StaffSession

from .authorization import Principal, authorize
from .database import database
from .idempotency import command_key
from .rest import ApiProblem

DEFAULT_LAB = UUID("00000000-0000-4000-8000-000000000001")
HASHER = PasswordHasher(type=Type.ID)


@cache
def staff_engine() -> Engine:
    return database()


def create_user(db: Connection, credentials: Login, name: str, *, bootstrap: bool = False) -> UUID:
    """Provision a local account from a trusted console, without default credentials."""
    identity = Identity(id=uuid4(), name=name, can_create_laboratory=bootstrap)
    db.execute(
        text("""
        INSERT INTO staff_users(id, username, name, password_hash, can_create_laboratory)
        VALUES (:id, :username, :name, :hash, :can_create_laboratory)
    """),
        identity.model_dump()
        | {"username": credentials.username, "hash": HASHER.hash(credentials.password)},
    )
    if bootstrap:
        db.execute(
            text("""
            INSERT INTO lab_members(lab_id,staff_id,roles) VALUES(:lab,:user,ARRAY['admin'])
        """),
            {"lab": DEFAULT_LAB, "user": identity.id},
        )
    return identity.id


def revoke_sessions(db: Connection, user: UUID) -> None:
    db.execute(text("DELETE FROM staff_sessions WHERE user_id=:user"), {"user": user})


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальные учётные записи CrAT")
    commands = parser.add_subparsers(required=True, dest="command")
    create = commands.add_parser("create")
    create.add_argument("username")
    create.add_argument("name")
    create.add_argument("--bootstrap", action="store_true")
    commands.add_parser("revoke").add_argument("user", type=UUID)
    args = parser.parse_args()
    if args.command == "revoke":
        with staff_engine().begin() as db:
            revoke_sessions(db, args.user)
        return
    password = getpass.getpass("Пароль: ")
    if not password.strip() or password != getpass.getpass("Повторите пароль: "):
        parser.error("Пароль пуст или не совпадает")
    login = Login(schema_version="1.0", username=args.username, password=password)
    with staff_engine().begin() as db:
        user = create_user(db, login, args.name, bootstrap=args.bootstrap)
    print(user)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _session(token: str, identity: Identity | None, expires: datetime) -> StaffSession:
    # A database dump exposes neither the cookie nor the derived CSRF value.
    csrf = hmac.digest(token.encode(), b"crat:staff:csrf", "sha256").hex()
    return StaffSession(schema_version="1.0", user=identity, csrf_token=csrf, expires_at=expires)


def _issue(db: Connection, response: Response, user: Identity | None) -> StaffSession:
    token = secrets.token_urlsafe(32)
    db.execute(text("DELETE FROM staff_sessions WHERE expires_at <= now()"))
    expires = db.execute(
        text("""
        INSERT INTO staff_sessions(digest,user_id,expires_at)
        VALUES (:digest,:user,clock_timestamp()+:seconds * interval '1 second')
        RETURNING expires_at
    """),
        {
            "digest": _digest(token),
            "user": user.id if user else None,
            "seconds": 28800 if user else 900,
        },
    ).scalar_one()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        secure=True,
        httponly=True,
        samesite="lax",
        path="/",
        expires=expires.astimezone(UTC),
    )
    return _session(token, user, expires)


def _read(db: Connection, token: str) -> StaffSession | None:
    row = (
        db.execute(
            text("""
        SELECT s.expires_at,u.id,u.name,u.can_create_laboratory
        FROM staff_sessions s LEFT JOIN staff_users u ON u.id=s.user_id
        WHERE s.digest=:digest AND s.expires_at>clock_timestamp() FOR UPDATE OF s
    """),
            {"digest": _digest(token)},
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return None
    user = (
        Identity(id=row["id"], name=row["name"], can_create_laboratory=row["can_create_laboratory"])
        if row["id"]
        else None
    )
    return _session(token, user, row["expires_at"])


def current(db: Connection, request: Request, response: Response) -> StaffSession:
    token = request.cookies.get(SESSION_COOKIE)
    session = _read(db, token) if token else None
    return session or _issue(db, response, None)


def authenticate(db: Connection, request: Request, *, anonymous: bool = False) -> Principal:
    def verify(audience: Audience, token: str) -> Principal | None:
        session = _read(db, token)
        if not session or (session.user is None and not anonymous):
            return None
        return Principal(
            audience, session.user.id if session.user else UUID(int=0), session.csrf_token
        )

    return authorize(request, "staff", verify)


@cache
def _dummy_hash() -> str:
    return HASHER.hash(secrets.token_urlsafe(32))


def _limit(db: Connection, scope: str, maximum: int) -> bool:
    count = db.execute(
        text("""
        INSERT INTO login_limits(bucket,expires_at,attempts)
        VALUES (:bucket,clock_timestamp()+interval '1 minute',1)
        ON CONFLICT (bucket) DO UPDATE SET attempts=login_limits.attempts+1
        RETURNING attempts
    """),
        {"bucket": _digest(scope)},
    ).scalar_one()
    return count <= maximum


def transition(request: Request, response: Response, login: Login | None) -> StaffSession:
    with staff_engine().begin() as db:
        authenticate(db, request, anonymous=login is not None)
        command_key(request)
        old = _digest(request.cookies[SESSION_COOKIE])
        if login is None:
            db.execute(text("DELETE FROM staff_sessions WHERE digest=:old"), {"old": old})
            return _issue(db, response, None)

        # Commit counters even on rejection. A new anonymous cookie cannot bypass either limit.
        db.execute(text("DELETE FROM login_limits WHERE expires_at <= now()"))
        host = request.client.host if request.client else "unknown"
        if not _limit(db, "ip:" + host, 60) or not _limit(db, "login:" + login.username, 10):
            error = ApiProblem(429, "rate_limited", headers={"Retry-After": "60"})
        else:
            user = (
                db.execute(
                    text("""
                SELECT id,name,can_create_laboratory,password_hash
                FROM staff_users WHERE username=:username
            """),
                    {"username": login.username},
                )
                .mappings()
                .one_or_none()
            )
            encoded = user["password_hash"] if user else _dummy_hash()
            try:
                valid = HASHER.verify(encoded, login.password)
            except VerifyMismatchError:
                valid = False
            if user and valid:
                identity = Identity(
                    id=user["id"],
                    name=user["name"],
                    can_create_laboratory=user["can_create_laboratory"],
                )
                db.execute(text("DELETE FROM staff_sessions WHERE digest=:old"), {"old": old})
                return _issue(db, response, identity)
            error = ApiProblem(
                401, "unauthenticated", headers={"WWW-Authenticate": 'Session realm="staff"'}
            )
    raise error


if __name__ == "__main__":
    main()
