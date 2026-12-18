#!/bin/sh
# Exercise the VPN-facing upstreams directly without following redirects to public hosts.
set -eu
cd "$(dirname "$0")"
ip=${HOME_VPN_IP:-$(sed -n 's/^HOME_VPN_IP=//p' .env)}
case "$ip" in
    ""|*[!0-9.]*) echo "Expected IPv4 in HOME_VPN_IP" >&2; exit 1 ;;
esac
get() {
    curl -fsS --retry 5 --retry-connrefused --retry-delay 2 --noproxy '*' --connect-timeout 5 --max-time 45 \
        -H "Host: $1" -H 'X-Forwarded-Proto: https' "http://$ip:$2"
}
get crat.crtech.space 9898/ | grep -q '<div id="root">'
echo 'OK CrAT Web'
get crat.crtech.space 9898/api/v1/system/health | grep -q '"status":"ok"'
get crat.crtech.space 9898/api/v1/staff/session | grep -q '"csrf_token"'
echo 'OK CrAT API + database'
html=$(get moodle.crtech.space 9899/login/index.php)
printf '%s\n' "$html" | grep -q 'name="logintoken"'
printf '%s\n' "$html" | grep -q 'https://moodle.crtech.space/login/index.php'
echo 'OK Moodle login form (external HTTPS URL)'
