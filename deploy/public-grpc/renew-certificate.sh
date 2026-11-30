#!/bin/sh
# Obtains and renews the public gRPC gateway's certificate with lego (DNS-01 through
# Cloudflare), and hands each newly issued pair to the publisher (H08, #126).
#
# Runs in the goacme/lego image (compose.dokploy.yaml, profile public-grpc). It
# needs, from the operator:
#   NEST_GRPC_PUBLIC_HOST         the name, such as grpc.nest.cerulean.works
#   NEST_GRPC_ACME_EMAIL          the ACME account contact
#   NEST_GRPC_ACME_ACCEPT_TOS     true, after reading the CA's terms of service
#   NEST_GRPC_ACME_SERVER         ACME directory; Let's Encrypt *staging* unless set
#   /run/secrets/cloudflare_dns_api_token
#                                 a Cloudflare API token limited to Zone:DNS:Edit on
#                                 the one zone (lego only adds and removes the
#                                 _acme-challenge TXT record; no other record changes)
#
# Issuance and publication are separate. This script never writes the live pair:
# it copies a pair lego newly issued into $NEST_GRPC_CERT_DIR/inbox/<id>/ (root only,
# one directory rename, never read by Envoy), and only when its bytes differ from the
# last pair it handed off, so an unchanged certificate is never republished.
# publish-certificate.sh (the grpc-certificate-publisher service) validates the
# candidate and makes it live atomically, or refuses it and keeps the active pair.
# lego's own state (the ACME account and issued certificates) stays in
# $NEST_GRPC_ACME_STATE, which only this service mounts. It checks twice a day and
# renews 30 days before expiry.
#
#   renew-certificate.sh          the loop above
#   renew-certificate.sh --once   one issuance or renewal attempt and hand-off
set -eu
export LC_ALL=C

fail() {
    echo "nest-grpc-certificate: $*" >&2
    exit 2
}

host=${NEST_GRPC_PUBLIC_HOST:-grpc.nest.cerulean.works}
email=${NEST_GRPC_ACME_EMAIL:-}
server=${NEST_GRPC_ACME_SERVER:-https://acme-staging-v02.api.letsencrypt.org/directory}
certs=${NEST_GRPC_CERT_DIR:-/certs}
state=${NEST_GRPC_ACME_STATE:-/var/lib/lego}
gid=${NEST_GRPC_GATEWAY_GID:-101}
interval=${NEST_GRPC_RENEW_INTERVAL:-43200}
token_file=${NEST_GRPC_CLOUDFLARE_TOKEN_FILE:-/run/secrets/cloudflare_dns_api_token}
lego=${NEST_LEGO_BINARY:-/lego}

[ "${NEST_GRPC_ACME_ACCEPT_TOS:-}" = "true" ] \
    || fail "set NEST_GRPC_ACME_ACCEPT_TOS=true after reading the ACME CA's terms of service"
[ -n "$email" ] || fail "set NEST_GRPC_ACME_EMAIL"
[ -s "$token_file" ] || fail "the Cloudflare DNS API token secret is empty"
echo "$host" | grep -Eqx '[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+' \
    || fail "NEST_GRPC_PUBLIC_HOST must be a DNS name"
case "$server" in
    https://*) ;;
    *) fail "NEST_GRPC_ACME_SERVER must be an https:// ACME directory" ;;
esac
export CLOUDFLARE_DNS_API_TOKEN_FILE="$token_file"

# Hands the pair lego holds for $host to the publisher, unless it is the pair handed
# off last time. The candidate directory appears in the inbox by one rename.
hand_off() {
    issued="$state/certificates/$host"
    if [ ! -s "$issued.crt" ] || [ ! -s "$issued.key" ]; then
        fail "lego left no certificate for $host"
    fi
    sum=$(cat "$issued.crt" "$issued.key" | sha256sum | cut -d' ' -f1)
    marker="$state/.nest-handed-off.sha256"
    if [ -f "$marker" ] && [ "$(cat "$marker")" = "$sum" ]; then
        echo "nest-grpc-certificate: the certificate for $host is unchanged; nothing to hand off" >&2
        return 0
    fi
    # Runs where `set -e` does not apply (after &&), so each step is checked: the
    # marker is written only once the candidate is in the inbox.
    umask 077
    mkdir -p "$certs/inbox" && chmod 0700 "$certs/inbox" || return 1
    rm -rf "$certs"/inbox/.tmp.*
    tmp=$(mktemp -d "$certs/inbox/.tmp.XXXXXX") || return 1
    cp "$issued.crt" "$tmp/fullchain.pem" && cp "$issued.key" "$tmp/privkey.pem" && sync || return 1
    id="$(date -u +%Y%m%dT%H%M%SZ)-$(echo "$sum" | cut -c1-12)"
    if [ -e "$certs/inbox/$id" ]; then
        rm -rf "$tmp"
    else
        mv "$tmp" "$certs/inbox/$id" || return 1
    fi
    echo "$sum" > "$marker.tmp" && mv "$marker.tmp" "$marker" || return 1
    echo "nest-grpc-certificate: handed the certificate for $host to the publisher as $id" >&2
}

attempt() {
    set -- --accept-tos --email "$email" --server "$server" --path "$state" \
        --dns cloudflare --domains "$host"
    if [ -s "$state/certificates/$host.crt" ]; then
        "$lego" "$@" renew --days 30 && hand_off \
            || { echo "nest-grpc-certificate: renewal failed; the active pair keeps serving" >&2; return 1; }
    else
        "$lego" "$@" run && hand_off \
            || { echo "nest-grpc-certificate: issuance failed; the active pair keeps serving" >&2; return 1; }
    fi
}

if [ "${1:-}" = --once ]; then
    attempt
    exit
fi
while :; do
    attempt || echo "nest-grpc-certificate: retrying in $interval s" >&2
    sleep "$interval"
done
