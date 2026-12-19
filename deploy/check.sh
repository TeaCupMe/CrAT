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
active=$(docker compose ps --services --status running)
for service in worker scheduler cron; do
    if ! printf '%s\n' "$active" | grep -qx "$service"; then
        echo "Missing running service: $service" >&2
        exit 1
    fi
done
echo 'OK Worker + Scheduler + Moodle cron running'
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
# A random, nonexistent resource should be invisible to a valid integration.
# Invalid credentials, the wrong TLS peer or an uninstalled plugin must fail.
docker compose exec -T cron php <<'PHP'
<?php
define('CLI_SCRIPT', true);
require '/var/www/html/config.php';
$task = \core\task\manager::get_scheduled_task(\local_cratprobe\task\deliver::class);
if (!$task || $task->get_disabled() || empty($CFG->cratprobetoken) || empty($CFG->cratprobecafile)) {
    throw new RuntimeException('Check Moodle plugin, credential and scheduled task');
}
$url = $CFG->cratprobeorigin . '/api/v1/lms/attempts/' . \core\uuid::generate()
    . '?course_id=check&assignment_id=check&student_id=check';
$handle = curl_init($url);
curl_setopt_array($handle, [
    CURLOPT_CAINFO => $CFG->cratprobecafile, CURLOPT_SSL_VERIFYHOST => 2,
    CURLOPT_SSL_VERIFYPEER => true, CURLOPT_FOLLOWLOCATION => false, CURLOPT_TIMEOUT => 15,
    CURLOPT_HTTPHEADER => ['Authorization: Bearer ' . $CFG->cratprobetoken],
    CURLOPT_RETURNTRANSFER => true,
]);
$result = curl_exec($handle);
if (!$result || curl_getinfo($handle, CURLINFO_RESPONSE_CODE) !== 404 ||
        empty(json_decode($result, true)['request_id'])) {
    throw new RuntimeException('Moodle to CrAT API check failed');
}
echo "OK Moodle plugin + cron + authenticated K4 over TLS\n";
PHP
