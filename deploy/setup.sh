#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
command -v openssl >/dev/null
if [ -e .env ]; then
    echo 'Existing .env retained.'
    exit 0
fi
set -C
{
    printf 'HOME_VPN_IP=%s\n' "${HOME_VPN_IP:-10.8.0.12}"
    for key in CRAT_PASSWORD MOODLE_PASSWORD CRAT_PG_ROOT MOODLE_PG_ROOT CRAT_CURSOR_KEY; do
        printf '%s=%s\n' "$key" "$(openssl rand -hex 32)"
    done
    printf 'MOODLE_ADMIN_PASSWORD=Aa2!%s\n' "$(openssl rand -hex 18)"
    printf 'MOODLE_ADMIN_EMAIL=%s\n' "${MOODLE_ADMIN_EMAIL:-admin@example.invalid}"
} >.env
echo 'Generated deploy/.env. Keep it private and back it up.'
