#!/bin/sh
# Both setup and verification must agree with the address that Compose reads.
set -eu
ip=${HOME_VPN_IP:-}
if [ -f .env ]; then
    stored=$(sed -n 's/^HOME_VPN_IP=//p' .env)
    if [ -z "$stored" ]; then
        echo 'HOME_VPN_IP is missing from .env' >&2
        exit 1
    fi
    ip=${ip:-$stored}
fi
ip=${ip:-10.8.0.12}
if ! printf '%s\n' "$ip" | awk -F. '
    NR != 1 || NF != 4 || $1 == 0 || $1 >= 224 { exit 1 }
    { for (i=1; i<=4; i++) if ($i !~ /^(0|[1-9][0-9]?[0-9]?)$/ || $i > 255) exit 1 }
'; then
    echo 'Expected a specific IPv4 address for HOME_VPN_IP, never a wildcard' >&2
    exit 1
fi
printf '%s\n' "$ip"
