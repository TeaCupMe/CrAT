#!/bin/sh
# Exercise the VPN-facing upstreams directly without following redirects to public hosts.
set -eu
cd "$(dirname "$0")"
ip=$(sh ./vpn-ip.sh)
web=crat.crtech.space
lms=moodle.crtech.space
webport=9898
lmsport=9899
# Fail on a mismatch even if another service answers on an expected port.
test "$(docker compose port web 80)" = "$ip:$webport"
test "$(docker compose port moodle 80)" = "$ip:$lmsport"
grep -Fq "proxy_set_header Host $web;" crat.conf
grep -Fq "ServerName $lms" moodle/apache.conf
grep -Fq "'https://$lms'" moodle/config.php
get() {
    curl -fsS --retry 5 --retry-connrefused --retry-delay 2 --noproxy '*' --connect-timeout 5 --max-time 45 \
        -H "Host: $1" -H 'X-Forwarded-Proto: https' "http://$ip:$2"
}
page=$(get "$web" "$webport"/)
printf '%s\n' "$page" | grep -q '<div id="root">'
printf '%s\n' "$page" | grep -q 'href="/favicon.svg"'
# SPA fallback also returns 200 for missing files. Check the actual exported bytes.
for asset in favicon.svg favicon.ico apple-touch-icon.png icon-192.png icon-512.png social-card.png; do
    if ! get "$web" "$webport/$asset" | cmp -s "../media/web/$asset" -; then
        echo "Missing or stale media/web/$asset in the deployed web image" >&2
        exit 1
    fi
done
echo 'OK CrAT Web + media'
get "$web" "$webport"/api/v1/system/health | grep -q '"status":"ok"'
get "$web" "$webport"/api/v1/staff/session | grep -q '"csrf_token"'
echo 'OK CrAT API + database'
# Exercise the same publish/read path as the HTTP API with an isolated test file.
api=$(docker compose ps -q api)
mount=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/crat/artifacts"}}{{.Type}} {{.RW}}{{end}}{{end}}' "$api")
if [ "$mount" != "volume true" ]; then
    echo 'Expected a writable Docker volume at /var/lib/crat/artifacts' >&2
    exit 1
fi
docker compose exec -T api python - <<'PY'
import os
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from crat_server.artifacts import LocalFiles

root = Path(os.environ["CRAT_ARTIFACT_ROOT"])
if root != Path("/var/lib/crat/artifacts") or os.geteuid() != 10001:
    raise SystemExit("Unexpected API storage path or user")
with TemporaryDirectory(prefix=".check-", dir=root) as scratch:
    store = LocalFiles(Path(scratch))
    data = os.urandom(32)
    artifact = store.put(BytesIO(data), max_bytes=len(data))
    with store.verified(artifact) as stream:
        if stream.read() != data:
            raise SystemExit("Artifact readback failed")
    store.discard(artifact.object_id)
PY
echo 'OK CrAT artifact volume'
html=$(get "$lms" "$lmsport"/login/index.php)
printf '%s\n' "$html" | grep -q 'name="logintoken"'
printf '%s\n' "$html" | grep -q "https://$lms/login/index.php"
echo 'OK Moodle login form (external HTTPS URL)'
