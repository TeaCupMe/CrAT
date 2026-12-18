#!/bin/sh
# Exercise the VPN-facing upstreams directly without following redirects to public hosts.
set -eu
cd "$(dirname "$0")"
ip=${HOME_VPN_IP:-$(sed -n 's/^HOME_VPN_IP=//p' .env)}
case "$ip" in
    ""|*[!0-9.]*) echo "Expected IPv4 in HOME_VPN_IP" >&2; exit 1 ;;
esac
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
get "$web" "$webport"/ | grep -q '<div id="root">'
echo 'OK CrAT Web'
get "$web" "$webport"/api/v1/system/health | grep -q '"status":"ok"'
get "$web" "$webport"/api/v1/staff/session | grep -q '"csrf_token"'
echo 'OK CrAT API + database'
html=$(get "$lms" "$lmsport"/login/index.php)
printf '%s\n' "$html" | grep -q 'name="logintoken"'
printf '%s\n' "$html" | grep -q "https://$lms/login/index.php"
echo 'OK Moodle login form (external HTTPS URL)'
