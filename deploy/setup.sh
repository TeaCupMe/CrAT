#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
ip=$(sh ./vpn-ip.sh)
command -v openssl >/dev/null
mkdir -p .exchange
if [ ! -f .exchange/instance.env ]; then
    # Public identifier, generated once. Never generate a replacement for a lost credential.
    uuid=$(openssl rand -hex 16 | sed -E 's/^(.{8})(.{4}).(.{3}).(.{3})(.{12})$/\1-\2-4\3-8\4-\5/')
    test "${#uuid}" = 36
    printf 'CRAT_MOODLE_INSTANCE=%s\n' "$uuid" >.exchange/instance.env
fi
if [ ! -e .exchange/exchange.key ] && [ ! -e .exchange/exchange.pem ]; then
    MSYS2_ARG_CONV_EXCL='*' openssl req -x509 -newkey rsa:3072 -noenc -days 365 \
        -keyout .exchange/exchange.key -out .exchange/exchange.pem \
        -subj '/CN=crat-exchange' -addext 'subjectAltName=DNS:crat-exchange' \
        -addext 'basicConstraints=critical,CA:FALSE' -addext 'extendedKeyUsage=serverAuth'
    chmod 644 .exchange/exchange.pem
fi
test -s .exchange/exchange.key
openssl x509 -in .exchange/exchange.pem -noout -checkend 0 >/dev/null || {
    echo 'Restore or renew the internal exchange certificate.' >&2
    exit 1
}
if [ -e .env ]; then
    echo 'Existing .env retained.'
    exit 0
fi
set -C
{
    printf 'HOME_VPN_IP=%s\n' "$ip"
    for key in CRAT_PASSWORD MOODLE_PASSWORD CRAT_PG_ROOT MOODLE_PG_ROOT CRAT_CURSOR_KEY; do
        printf '%s=%s\n' "$key" "$(openssl rand -hex 32)"
    done
    printf 'MOODLE_ADMIN_PASSWORD=Aa2!%s\n' "$(openssl rand -hex 18)"
    printf 'MOODLE_ADMIN_EMAIL=%s\n' "${MOODLE_ADMIN_EMAIL:-admin@example.invalid}"
} >.env
echo 'Generated deploy/.env. Keep it private and back it up.'
