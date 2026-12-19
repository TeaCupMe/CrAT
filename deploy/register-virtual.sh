#!/bin/sh
# One local K2 bench per Compose project. Invite goes only to the runner's stdin.
set -eu
cd "$(dirname "$0")"
bench=75c77dfd-78d0-49e8-906e-7fc9e34f7f38
docker compose exec -T api python - "$bench" <<'PY' | \
    docker compose --profile virtual run --rm -T --no-deps virtual-runner \
        crat-runner register-virtual --state /var/lib/crat/runner \
        --origin https://crat-exchange --ca-file /etc/crat-exchange.pem
import sys
from pathlib import Path
from uuid import UUID
from sqlalchemy import text
from crat_server.database import database
from crat_server.home_exchange import NETWORK_LAB, NETWORK_TITLE, network_profile
from crat_server.runner_store import issue_invitation

if sys.stdout.isatty():
    raise SystemExit("Invitation requires a pipe to the runner")
with database().begin() as db:
    if not db.scalar(text("SELECT 1 FROM lms_checks WHERE lab_id=:lab AND name=:name"),
                     {"lab": NETWORK_LAB, "name": NETWORK_TITLE}):
        raise SystemExit("Run crat_server.home_exchange network first")
    token = issue_invitation(db, UUID(sys.argv[1]), NETWORK_LAB, network_profile(db, Path("examples")))
print(token)
PY
echo "Registered virtual bench $bench"
docker compose --profile virtual up -d --no-build --no-deps virtual-runner
