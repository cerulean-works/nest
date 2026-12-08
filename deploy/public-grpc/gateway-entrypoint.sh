#!/bin/sh
# Renders the Nest public gRPC gateway's Envoy configuration and runs Envoy (H08).
#
#   gateway-entrypoint.sh              render into $NEST_GRPC_RUN_DIR, then exec envoy
#   gateway-entrypoint.sh --render DIR render into DIR only (tests, `envoy --mode validate`)
#   gateway-entrypoint.sh --health     exit 0 when the edge proxy peer Envoy enforces is
#                                      current (the container's health check)
#
# Every value is validated before it is substituted, and the script fails closed: an
# edge proxy that cannot be determined, a malformed name or address, or a missing
# template stops it.
#
#   NEST_GRPC_PUBLIC_HOST  SNI name served (default grpc.nest.cerulean.works)
#   NEST_GRPC_EDGE_PROXY   the edge proxy's address as a CIDR, such as 10.0.1.7/32,
#                          pinned. Only connections from it are accepted, and only it
#                          may send the PROXY protocol header that names the client.
#                          When unset, the gateway follows NEST_GRPC_EDGE_PROXY_NAME.
#   NEST_GRPC_EDGE_PROXY_NAME
#                          the edge proxy's DNS name on the edge network, used only
#                          when NEST_GRPC_EDGE_PROXY is unset (default dokploy-traefik,
#                          Dokploy's Traefik container). It must resolve (Docker DNS,
#                          through getent) to exactly one address, which becomes the
#                          only peer: a /32, or a /128 for IPv6, never a wider prefix.
#                          Zero addresses or more than one stop the gateway at start.
#   NEST_GRPC_EDGE_PROXY_REFRESH
#                          seconds between re-resolutions of that name while Envoy
#                          runs (default 10, 1 to 300). When the one address changes,
#                          the RBAC peer is rewritten and Envoy reloads it for new
#                          connections, keeping the listener and open connections.
#                          When the name stops resolving to exactly one address, the
#                          last good peer stays, the change is logged, and the health
#                          check fails until it resolves again. Never falls back open.
#   NEST_GRPC_EDGE_ALIAS   this gateway's DNS alias on the edge network, which the
#                          Traefik route dials (default nest-grpc-gateway). Only
#                          validated here: a lower-case DNS label and never a Compose
#                          service name, which every deployment on a shared edge
#                          network has (#118). Uniqueness is checked by
#                          `nest-deploy-doctor.py preflight` and `gateway-runtime`.
#   NEST_GRPC_UPSTREAM     Controller host:port on the private network
#                          (controller-grpc-origin:50051, a name that exists only on
#                          grpc-origin; the generic `controller` name also resolves on
#                          the edge network Dokploy attaches, #109)
#   NEST_GRPC_ORIGIN_SUBNET the private network's IPv4 CIDR. When set, Envoy is not
#                          started unless every address the upstream name resolves to
#                          lies inside it (checked with getent; not with --render)
#   NEST_GRPC_LISTEN_PORT  TLS listener port (8443); never published on the host
#   NEST_GRPC_ADMIN_PORT   admin port on 127.0.0.1 only (9901)
#   NEST_GRPC_CERT_DIR     directory holding fullchain.pem and privkey.pem (/certs),
#                          published by publish-certificate.sh
#   NEST_GRPC_TEMPLATE     template path (envoy.yaml.template next to this script)
#   NEST_GRPC_RUN_DIR      where the rendered files go (/tmp/nest-grpc)
#   NEST_ENVOY_BINARY      envoy executable (envoy)
#
# Files in the run directory besides envoy.yaml and certificate-sds.yaml:
#   edge-rbac.yaml         the RBAC filter Envoy loads (and reloads) for the edge peer
#   edge-proxy.state       status=pinned|starting|ok|stale, peer=, checked=, reason=:
#                          what --health and `nest-deploy-doctor.py gateway-runtime` read
set -eu
export LC_ALL=C

fail() {
    echo "nest-grpc-gateway: $*" >&2
    exit 2
}

log() {
    echo "nest-grpc-gateway: $*" >&2
}

here=$(cd "$(dirname "$0")" && pwd)
render_only=
out=${NEST_GRPC_RUN_DIR:-/tmp/nest-grpc}
refresh=${NEST_GRPC_EDGE_PROXY_REFRESH:-10}
echo "$refresh" | grep -Eqx '[0-9]{1,3}' && [ "$refresh" -ge 1 ] && [ "$refresh" -le 300 ] \
    || fail "NEST_GRPC_EDGE_PROXY_REFRESH must be 1 to 300 seconds, got '$refresh'"

# The health check: the peer Envoy enforces is pinned, or was confirmed current by the
# watcher within the last three refresh intervals (at least 30 s).
if [ "${1:-}" = "--health" ]; then
    state="$out/edge-proxy.state"
    [ -r "$state" ] || { echo "no $state yet"; exit 1; }
    status=$(sed -n 's/^status=//p' "$state")
    peer=$(sed -n 's/^peer=//p' "$state")
    checked=$(sed -n 's/^checked=//p' "$state")
    reason=$(sed -n 's/^reason=//p' "$state")
    case $status in
        pinned) echo "edge proxy pinned to $peer"; exit 0 ;;
        ok) ;;
        *) echo "edge proxy $status: ${reason:-not confirmed}; Envoy keeps $peer"; exit 1 ;;
    esac
    window=$((refresh * 3))
    [ "$window" -ge 30 ] || window=30
    now=$(date +%s)
    echo "$checked" | grep -Eqx '[0-9]+' && [ $((now - checked)) -le "$window" ] \
        || { echo "edge proxy last confirmed at ${checked:-never}; the watcher has stopped"; exit 1; }
    echo "edge proxy $peer confirmed $((now - checked)) s ago"
    exit 0
fi

if [ "${1:-}" = "--render" ]; then
    [ -n "${2:-}" ] || fail "--render needs a directory"
    render_only=1
    out=$2
fi

host=${NEST_GRPC_PUBLIC_HOST:-grpc.nest.cerulean.works}
edge=${NEST_GRPC_EDGE_PROXY:-}
edge_name=${NEST_GRPC_EDGE_PROXY_NAME:-dokploy-traefik}
upstream=${NEST_GRPC_UPSTREAM:-controller-grpc-origin:50051}
origin_subnet=${NEST_GRPC_ORIGIN_SUBNET:-}
listen=${NEST_GRPC_LISTEN_PORT:-8443}
admin=${NEST_GRPC_ADMIN_PORT:-9901}
certs=${NEST_GRPC_CERT_DIR:-/certs}
template=${NEST_GRPC_TEMPLATE:-$here/envoy.yaml.template}

# A dotted DNS name, or the reserved name localhost (RFC 6761) for local tests:
# it can never get a public certificate. Other single-label names are refused.
[ "$host" = localhost ] \
    || echo "$host" | grep -Eqx '[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+' \
    || fail "NEST_GRPC_PUBLIC_HOST must be a DNS name, got '$host'"

# IPv4 dotted quad to an integer, or fail.
ipv4_int() {
    echo "$1" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' || return 1
    old_ifs=$IFS
    IFS=.
    # shellcheck disable=SC2086
    set -- $1
    IFS=$old_ifs
    for octet in "$@"; do
        [ "$octet" -le 255 ] || return 1
    done
    echo $(( ($1 << 24) + ($2 << 16) + ($3 << 8) + $4 ))
}

# Sets edge_address and edge_prefix to the one address NEST_GRPC_EDGE_PROXY_NAME
# resolves to, as a host prefix (/32 or /128), or edge_problem and returns 1. Zero
# addresses, several, or anything but one IPv4 or IPv6 host address is a problem.
resolve_edge() {
    edge_problem=
    if ! command -v getent >/dev/null 2>&1; then
        edge_problem="getent is missing, so $edge_name cannot be resolved"
        return 1
    fi
    found=$(getent ahosts "$edge_name" 2>/dev/null | awk '{print $1}' | sort -u) || found=
    count=$(echo "$found" | grep -c . || true)
    if [ "$count" -eq 0 ]; then
        edge_problem="$edge_name does not resolve"
        return 1
    fi
    if [ "$count" -ne 1 ]; then
        edge_problem="$edge_name resolves to $count addresses ($(echo $found)), so the edge proxy is ambiguous"
        return 1
    fi
    if ipv4_int "$found" >/dev/null && [ "$found" != 0.0.0.0 ]; then
        edge_address=$found
        edge_prefix=32
    elif echo "$found" | grep -Eqx '[0-9A-Fa-f:]{2,39}' && echo "$found" | grep -q ':' \
        && ! echo "$found" | grep -Eqx ':+'; then
        edge_address=$found
        edge_prefix=128
    else
        edge_problem="$edge_name resolves to '$found', which is not one host address"
        return 1
    fi
}

if [ -n "$edge" ]; then
    # Pinned: exactly the checks this setting always had.
    edge_mode=pinned
    edge_address=${edge%/*}
    edge_prefix=${edge##*/}
    [ "$edge_address" != "$edge" ] || fail "NEST_GRPC_EDGE_PROXY must be a CIDR such as 10.0.1.7/32"
    if echo "$edge_address" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}'; then
        max_prefix=32
        min_prefix=8
    elif echo "$edge_address" | grep -Eqx '[0-9A-Fa-f:]+' && echo "$edge_address" | grep -q ':'; then
        max_prefix=128
        min_prefix=32
    else
        fail "NEST_GRPC_EDGE_PROXY must be an IPv4 or IPv6 CIDR, got '$edge'"
    fi
    echo "$edge_prefix" | grep -Eqx '[0-9]{1,3}' || fail "NEST_GRPC_EDGE_PROXY prefix must be a number"
    if [ "$edge_prefix" -lt "$min_prefix" ] || [ "$edge_prefix" -gt "$max_prefix" ]; then
        fail "NEST_GRPC_EDGE_PROXY prefix must be /$min_prefix to /$max_prefix (no wide or default route), got /$edge_prefix"
    fi
else
    edge_mode=follow
    echo "$edge_name" | grep -Eqx '[A-Za-z0-9]([A-Za-z0-9_-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9_-]{0,61}[A-Za-z0-9])?)*' \
        && [ "${#edge_name}" -le 253 ] \
        || fail "NEST_GRPC_EDGE_PROXY_NAME must be a DNS name, got '$edge_name'"
    resolve_edge || fail "cannot determine the edge proxy: $edge_problem. Set NEST_GRPC_EDGE_PROXY to its address as a /32 to pin it instead"
fi

edge_alias=${NEST_GRPC_EDGE_ALIAS:-nest-grpc-gateway}
echo "$edge_alias" | grep -Eqx '[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?' \
    || fail "NEST_GRPC_EDGE_ALIAS must be a lower-case DNS label, got '$edge_alias'"
case $edge_alias in
    grpc-gateway | controller | controller-grpc-origin | tailscale | postgres | migrate | grpc-certificates | grpc-certificate-publisher)
        fail "NEST_GRPC_EDGE_ALIAS $edge_alias is a Compose service name, which resolves to every deployment on the edge network; choose a unique alias such as nest-grpc-gateway-release"
        ;;
esac

upstream_host=${upstream%:*}
upstream_port=${upstream##*:}
echo "$upstream_host" | grep -Eqx '[A-Za-z0-9]([A-Za-z0-9._-]{0,251}[A-Za-z0-9])?' \
    || fail "NEST_GRPC_UPSTREAM must be host:port, got '$upstream'"
for port in "$upstream_port" "$listen" "$admin"; do
    if ! echo "$port" | grep -Eqx '[0-9]{1,5}' || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
        fail "ports must be 1 to 65535, got '$port'"
    fi
done
case "$certs" in
    /*) ;;
    *) fail "NEST_GRPC_CERT_DIR must be an absolute path" ;;
esac
echo "$certs" | grep -Eqx '[A-Za-z0-9/._-]+' || fail "NEST_GRPC_CERT_DIR has unsupported characters"
case "$out" in
    /*) ;;
    *) out=$(pwd)/$out ;;
esac
echo "$out" | grep -Eqx '[A-Za-z0-9/._ -]+' || fail "the run directory $out has unsupported characters"
[ -r "$template" ] || fail "cannot read the template $template"

if [ -n "$origin_subnet" ]; then
    origin_address=${origin_subnet%/*}
    origin_prefix=${origin_subnet##*/}
    [ "$origin_address" != "$origin_subnet" ] \
        && echo "$origin_prefix" | grep -Eqx '[0-9]{1,2}' \
        && [ "$origin_prefix" -ge 8 ] && [ "$origin_prefix" -le 30 ] \
        && origin_base=$(ipv4_int "$origin_address") \
        || fail "NEST_GRPC_ORIGIN_SUBNET must be an IPv4 CIDR /8 to /30, got '$origin_subnet'"
    origin_mask=$(( (0xFFFFFFFF << (32 - origin_prefix)) & 0xFFFFFFFF ))
    origin_base=$(( origin_base & origin_mask ))
fi

# Fails unless the upstream name resolves, and only to grpc-origin addresses: a
# name that also resolves on another network (the edge network Dokploy attaches)
# would let Envoy reach the Controller from outside its allowlist (#109).
check_upstream_resolution() {
    command -v getent >/dev/null 2>&1 || fail "cannot check NEST_GRPC_UPSTREAM: getent is missing"
    resolved=$(getent ahosts "$upstream_host" | awk '{print $1}' | sort -u) || resolved=
    [ -n "$resolved" ] || fail "NEST_GRPC_UPSTREAM host '$upstream_host' does not resolve; is the Controller on grpc-origin with that alias?"
    for address in $resolved; do
        value=$(ipv4_int "$address") \
            || fail "NEST_GRPC_UPSTREAM host '$upstream_host' resolves to $address, which is not IPv4 on grpc-origin ($origin_subnet)"
        [ $(( value & origin_mask )) -eq "$origin_base" ] \
            || fail "NEST_GRPC_UPSTREAM host '$upstream_host' resolves to $address, outside grpc-origin ($origin_subnet); point it at the grpc-origin-only alias (docs/source/public-grpc-gateway.md)"
    done
    echo "nest-grpc-gateway: upstream $upstream_host resolves only inside $origin_subnet:" $resolved >&2
}

rbac="$out/edge-rbac.yaml"
state_file="$out/edge-proxy.state"

# Writes the RBAC filter for one peer and moves it into place in one rename, the
# event Envoy's file watch reloads on. version_info names the peer, so Envoy's
# `version_text` statistic says which one it accepted last.
write_rbac() {
    cat > "$rbac.tmp" <<EOF || return 1
version_info: "$1/$2"
resources:
  - "@type": type.googleapis.com/envoy.config.core.v3.TypedExtensionConfig
    name: edge_rbac
    typed_config:
      "@type": type.googleapis.com/envoy.extensions.filters.network.rbac.v3.RBAC
      stat_prefix: edge_only
      rules:
        action: ALLOW
        policies:
          edge_proxy:
            permissions: [{ any: true }]
            principals:
              - direct_remote_ip: { address_prefix: "$1", prefix_len: $2 }
EOF
    mv "$rbac.tmp" "$rbac"
}

# status, peer, reason: one rename, so a reader never sees half a file.
write_state() {
    {
        echo "status=$1"
        echo "peer=$2"
        echo "checked=$(date +%s)"
        echo "reason=$3"
        echo "name=$edge_name"
    } > "$state_file.tmp" && mv "$state_file.tmp" "$state_file"
}

# An admin GET on loopback, with bash's /dev/tcp (the Envoy image has no curl). The
# admin server refuses HTTP/1.0, so HTTP/1.1; the body may be chunked.
admin_get() {
    command -v bash >/dev/null 2>&1 || return 1
    bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1" || exit 1
printf "GET %s HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n" "$2" >&3
cat <&3' admin "$admin" "$1" 2>/dev/null | tr -d '\r'
}

# Waits up to 15 s for Envoy to report that it accepted the RBAC filter for $1.
wait_applied() {
    tries=0
    while [ "$tries" -lt 30 ] && kill -0 "$parent" 2>/dev/null; do
        if admin_get '/stats?filter=network_filter.edge_rbac.version_text' \
            | grep -qxF "extension_config_discovery.network_filter.edge_rbac.version_text: \"$1\""; then
            return 0
        fi
        tries=$((tries + 1))
        sleep 0.5
    done
    return 1
}

# Records a problem as the stale state and logs it once, not on every pass.
report() {
    if [ "$reported" != "$1" ]; then
        log "$1; Envoy keeps $current"
        reported=$1
    fi
    write_state stale "$current" "$1"
}

# Runs beside Envoy (whose PID is $parent once this script execs it) until Envoy
# exits. Re-resolves the edge name every $refresh seconds; when the one address
# changes it rewrites the RBAC filter, and the state says ok only once Envoy reports
# that it accepted the peer resolved last. Any problem keeps the last peer Envoy
# accepted ($current), which it goes on enforcing, and marks the state stale.
watch_edge() {
    set +e
    written="$edge_address/$edge_prefix"
    current=$written
    reported=
    if wait_applied "$written"; then
        log "edge proxy $edge_name is $written; Envoy enforces it"
        write_state ok "$current" ""
    else
        report "Envoy has not confirmed the RBAC peer $written"
    fi
    while kill -0 "$parent" 2>/dev/null; do
        sleep "$refresh"
        kill -0 "$parent" 2>/dev/null || break
        if ! resolve_edge; then
            report "cannot re-resolve the edge proxy: $edge_problem"
            continue
        fi
        peer="$edge_address/$edge_prefix"
        if [ "$peer" != "$written" ]; then
            log "edge proxy $edge_name moved from $written to $peer; reloading the RBAC peer"
            if ! write_rbac "$edge_address" "$edge_prefix"; then
                report "could not write $rbac for $peer"
                continue
            fi
            written=$peer
        fi
        if [ "$peer" != "$current" ] || [ -n "$reported" ]; then
            if ! wait_applied "$peer"; then
                report "Envoy has not confirmed the RBAC peer $peer"
                continue
            fi
            if [ "$peer" != "$current" ]; then
                log "Envoy enforces the new RBAC peer $peer; $current is refused for new connections"
            else
                log "edge proxy $edge_name resolves to $current again; Envoy enforces it"
            fi
            current=$peer
            reported=
        fi
        write_state ok "$current" ""
    done
}

umask 077
mkdir -p "$out"
sds="$out/certificate-sds.yaml"
cat > "$sds.tmp" <<EOF
resources:
  - "@type": type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.Secret
    name: nest_grpc_certificate
    tls_certificate:
      certificate_chain: { filename: $certs/fullchain.pem }
      private_key: { filename: $certs/privkey.pem }
      # Both names are symlinks through \`current\`, which publish-certificate.sh
      # switches with one rename into this directory: Envoy reloads the pair on
      # that move and reads both files from the same generation (#126).
      watched_directory: { path: $certs }
EOF
mv "$sds.tmp" "$sds"
write_rbac "$edge_address" "$edge_prefix" || fail "cannot write $rbac"
if [ "$edge_mode" = pinned ]; then
    write_state pinned "$edge_address/$edge_prefix" ""
else
    write_state starting "$edge_address/$edge_prefix" ""
fi
sed -e "s|@PUBLIC_HOST@|$host|g" \
    -e "s|@RBAC_PATH@|$rbac|g" \
    -e "s|@RUN_DIR@|$out|g" \
    -e "s|@UPSTREAM_HOST@|$upstream_host|g" \
    -e "s|@UPSTREAM_PORT@|$upstream_port|g" \
    -e "s|@LISTEN_PORT@|$listen|g" \
    -e "s|@ADMIN_PORT@|$admin|g" \
    -e "s|@SDS_PATH@|$sds|g" \
    "$template" > "$out/envoy.yaml.tmp"
if grep -q '@[A-Z][A-Z_]*@' "$out/envoy.yaml.tmp"; then
    fail "the template has a value this script does not set"
fi
mv "$out/envoy.yaml.tmp" "$out/envoy.yaml"
if [ "$edge_mode" = pinned ]; then
    edge_shown="$edge (pinned by NEST_GRPC_EDGE_PROXY)"
else
    edge_shown="$edge_address/$edge_prefix (followed: $edge_name, re-resolved every ${refresh}s)"
fi
echo "nest-grpc-gateway: rendered for $host, edge proxy $edge_shown, edge alias $edge_alias, upstream $upstream" >&2

[ -z "$render_only" ] || exit 0
[ -z "$origin_subnet" ] || check_upstream_resolution
if [ "$edge_mode" = follow ]; then
    parent=$$
    watch_edge </dev/null >/dev/null &
fi
exec "${NEST_ENVOY_BINARY:-envoy}" -c "$out/envoy.yaml" --log-level "${NEST_ENVOY_LOG_LEVEL:-info}"
