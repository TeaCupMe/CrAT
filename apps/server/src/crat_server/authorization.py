"""The credential store and object-level decisions are supplied by S1/S2/S3."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import compare_digest
from uuid import UUID

from fastapi import Request

from crat_contracts.rest import CSRF_HEADER, SESSION_COOKIE, Audience

from .rest import ApiProblem


@dataclass(frozen=True)
class Principal:
    audience: Audience
    id: UUID
    csrf_token: str | None = field(default=None, repr=False)


type Verifier = Callable[[Audience, str], Principal | None]


def authorize(request: Request, audience: Audience, verify: Verifier) -> Principal:
    """Authenticate against one namespace only. Call before evaluating any object permissions."""
    if audience == "staff":
        credential = request.cookies.get(SESSION_COOKIE)
    else:
        values = request.headers.getlist("authorization")
        match = (
            re.fullmatch(r"(?i:Bearer) +([A-Za-z0-9._~+/-]+=*)", values[0])
            if len(values) == 1
            else None
        )
        credential = match[1] if match else None
    principal = verify(audience, credential) if credential else None
    if principal is None or principal.audience != audience:
        scheme = "Session" if audience == "staff" else "Bearer"
        raise ApiProblem(
            401, "unauthenticated", headers={"WWW-Authenticate": f'{scheme} realm="{audience}"'}
        )
    if audience == "staff" and request.method not in ("GET", "HEAD", "OPTIONS"):
        tokens = request.headers.getlist(CSRF_HEADER)
        if (
            not principal.csrf_token
            or len(tokens) != 1
            or not compare_digest(tokens[0].encode(), principal.csrf_token.encode())
        ):
            raise ApiProblem(403, "csrf_failed")
    return principal
