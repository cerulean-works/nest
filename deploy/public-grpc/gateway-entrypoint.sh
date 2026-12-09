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
#                          through getent) to exactly one address on a subnet one of
#                          this container's interfaces is attached to, which becomes
#                          the only peer: a /32, or a /128 for IPv6, never a wider
#                          prefix. Anything else stops the gateway at start.
#   NEST_GRPC_EDGE_PROXY_REFRESH
#                          seconds between re-resolutions of that name while Envoy
#                          runs (default 10, 1 to 300). When the one address changes,
#                          the RBAC peer is rewritten and Envoy reloads it for new
#                          connections, keeping the listener and open connections.
#                          When the name stops resolving, or resolves off-link, the
#                          last good peer stays and the health check fails until it
#                          resolves again. When it resolves to more than one address,
#                          some other container claims the name: Envoy is switched to
#                          admit no edge proxy at all and the gateway stops following
#                          the name until it is recreated, so a claimant that held the
#                          name while Traefik was away is never kept. Never open.
#   NEST_GRPC_PROC_NET     where the routing tables for the on-link check are read
#                          (/proc/net; tests only)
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
#                          Port 0 in either picks a free port, for tests only: Envoy
#                          binds it itself, so no other process can take it first.
#                          admin.address reports the admin port bound, and the admin
#                          /listeners output the listener's. Deployments need fixed
#                          ports: Traefik dials the listener and
#                          `nest-deploy-doctor.py` the admin port.
#   NEST_GRPC_CERT_DIR     directory holding fullchain.pem and privkey.pem (/certs),
#                          published by publish-certificate.sh
#   NEST_GRPC_TEMPLATE     template path (envoy.yaml.template next to this script)
#   NEST_GRPC_RUN_DIR      where the rendered files go (/tmp/nest-grpc)
#   NEST_ENVOY_BINARY      envoy executable (envoy)
#
# Files in the run directory besides envoy.yaml and certificate-sds.yaml:
#   edge/edge-rbac.yaml    the RBAC filter Envoy loads (and reloads) for the edge peer,
#                          alone in the directory Envoy watches
#   gate/edge-gate.yaml    the per-request edge gate: pass, or refused once the edge
#                          name was ambiguous (also for connections already open)
#   admin.address          127.0.0.1:<port> the admin server bound (Envoy's
#                          --admin-address-path), written once it listens
#   edge-proxy.state       status=pinned|starting|ok|stale|refused, peer= (none when
#                          Envoy admits no edge proxy), checked=, reason=: what
#                          --health and `nest-deploy-doctor.py gateway-runtime` read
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
        refused)
            [ "$peer" = none ] && admits="no edge proxy" || admits="$peer until it confirms admitting none"
            echo "edge proxy refused: $reason; Envoy admits $admits"
            exit 1
            ;;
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

# Whether the address $1 lies in a subnet one of this container's interfaces is
# attached to (a route with no gateway): an address on one of the gateway's own
# networks, never one Docker's DNS forwarded from the host's upstream resolvers.
on_link() {
    proc=${NEST_GRPC_PROC_NET:-/proc/net}
    if value=$(ipv4_int "$1"); then
        [ -r "$proc/route" ] || return 1
        # Destination, Gateway and Mask are hex, in the kernel's (little-endian) order.
        le=$(( ((value & 255) << 24) | (((value >> 8) & 255) << 16) | (((value >> 16) & 255) << 8) | ((value >> 24) & 255) ))
        while read -r _iface dest gateway _flags _refs _use _metric mask _rest; do
            [ "$gateway" = 00000000 ] && [ "$dest" != 00000000 ] || continue
            echo "$dest$mask" | grep -Eqx '[0-9A-Fa-f]{16}' || continue
            [ $(( le & 0x$mask )) -eq $(( 0x$dest )) ] && return 0
        done < "$proc/route"
        return 1
    fi
    [ -r "$proc/ipv6_route" ] || return 1
    # Columns: destination (32 hex digits), prefix length (hex), source, source length,
    # next hop. Link-local and multicast routes do not count.
    awk -v address="$1" '
        function pad(group) {
            if (group !~ /^[0-9a-f][0-9a-f]?[0-9a-f]?[0-9a-f]?$/) bad = 1
            return substr("0000" group, length(group) + 1)
        }
        function expand(a,    at, head, tail, h, t, i, hp, tp, missing, out) {
            a = tolower(a)
            at = index(a, "::")
            if (at) { head = substr(a, 1, at - 1); tail = substr(a, at + 2) } else { head = a; tail = "" }
            h = head == "" ? 0 : split(head, hp, ":")
            t = tail == "" ? 0 : split(tail, tp, ":")
            missing = 8 - h - t
            if ((!at && missing != 0) || (at && missing < 1)) return ""
            out = ""
            for (i = 1; i <= h; i++) out = out pad(hp[i])
            for (i = 1; i <= missing; i++) out = out "0000"
            for (i = 1; i <= t; i++) out = out pad(tp[i])
            return bad ? "" : out
        }
        function nibble(c) { return index("0123456789abcdef", tolower(c)) - 1 }
        BEGIN { x = expand(address); if (x == "") exit }
        {
            length_bits = nibble(substr($2, 1, 1)) * 16 + nibble(substr($2, 2, 1))
            if ($5 != "00000000000000000000000000000000" || length_bits < 1 || length_bits > 127) next
            if (substr($1, 1, 4) == "fe80" || substr($1, 1, 2) == "ff") next
            whole = int(length_bits / 4)
            if (substr(x, 1, whole) != substr($1, 1, whole)) next
            rest = length_bits % 4
            if (rest == 0) { found = 1; exit }
            step = 2 ^ (4 - rest)
            if (int(nibble(substr(x, whole + 1, 1)) / step) == int(nibble(substr($1, whole + 1, 1)) / step)) { found = 1; exit }
        }
        END { exit found ? 0 : 1 }
    ' "$proc/ipv6_route"
}

# The host prefix length of the address $1 (32, or 128 for IPv6), or fails for
# anything that is not one IPv4 or IPv6 host address.
host_prefix() {
    if ipv4_int "$1" >/dev/null && [ "$1" != 0.0.0.0 ]; then
        echo 32
    elif echo "$1" | grep -Eqx '[0-9A-Fa-f:]{2,39}' && echo "$1" | grep -q ':' \
        && ! echo "$1" | grep -Eqx ':+'; then
        echo 128
    else
        return 1
    fi
}

# Sets edge_address and edge_prefix to the one address NEST_GRPC_EDGE_PROXY_NAME
# resolves to, as a host prefix (/32 or /128), or edge_problem and returns 1. An
# answer that is not a host address is a problem; answers off this container's
# networks are dropped before counting (only containers on them can hold the name,
# so they never make it ambiguous). Then zero addresses, or several (edge_ambiguous
# is then set), is a problem.
resolve_edge() {
    edge_problem=
    edge_ambiguous=
    if ! command -v getent >/dev/null 2>&1; then
        edge_problem="getent is missing, so $edge_name cannot be resolved"
        return 1
    fi
    found=$(getent ahosts "$edge_name" 2>/dev/null | awk '{print $1}' | sort -u) || found=
    if [ -z "$found" ]; then
        edge_problem="$edge_name does not resolve"
        return 1
    fi
    linked=
    off_link=
    for address in $found; do
        if ! host_prefix "$address" >/dev/null; then
            edge_problem="$edge_name resolves to '$address', which is not one host address"
            return 1
        fi
        if on_link "$address"; then
            linked="$linked $address"
        else
            off_link="$off_link $address"
        fi
    done
    set -- $linked
    if [ "$#" -eq 0 ]; then
        edge_problem="$edge_name resolves to$off_link, which is not on any network this gateway joins"
        return 1
    fi
    if [ "$#" -ne 1 ]; then
        edge_problem="$edge_name resolves to $# addresses ($*), so the edge proxy is ambiguous"
        edge_ambiguous=1
        return 1
    fi
    edge_address=$1
    edge_prefix=$(host_prefix "$1")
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
if ! echo "$upstream_port" | grep -Eqx '[0-9]{1,5}' || [ "$upstream_port" -lt 1 ] \
    || [ "$upstream_port" -gt 65535 ]; then
    fail "ports must be 1 to 65535, got '$upstream_port'"
fi
for port in "$listen" "$admin"; do
    if ! echo "$port" | grep -Eqx '[0-9]{1,5}' || [ "$port" -gt 65535 ]; then
        fail "listener and admin ports must be 0 (tests only) to 65535, got '$port'"
    fi
done
# Canonical decimal, so 00 is 0 wherever the script compares it (admin_get) and 09901
# stays 9901 (not octal, as $((...)) would read it).
listen=$(echo "$listen" | sed 's/^0*\([0-9]\)/\1/')
admin=$(echo "$admin" | sed 's/^0*\([0-9]\)/\1/')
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

# edge-rbac.yaml sits alone in the directory Envoy watches, so only its own rename
# makes Envoy reload it (the state file is rewritten every pass, outside).
rbac_dir="$out/edge"
rbac="$rbac_dir/edge-rbac.yaml"
state_file="$out/edge-proxy.state"

# Writes the RBAC filter for one peer ($1 address, $2 prefix), or for no peer at all
# ($1 none: an ALLOW rule with no policy admits nobody), and moves it into place in
# one rename, the event Envoy's file watch reloads on. version_info names the peer,
# so Envoy's `version_text` statistic says which one it accepted last.
write_rbac() {
    if [ "$1" = none ]; then
        version=none
        policies="{}"
    else
        version="$1/$2"
        policies="
          edge_proxy:
            permissions: [{ any: true }]
            principals:
              - direct_remote_ip: { address_prefix: \"$1\", prefix_len: $2 }"
    fi
    cat > "$out/edge-rbac.yaml.tmp" <<EOF || return 1
version_info: "$version"
resources:
  - "@type": type.googleapis.com/envoy.config.core.v3.TypedExtensionConfig
    name: edge_rbac
    typed_config:
      "@type": type.googleapis.com/envoy.extensions.filters.network.rbac.v3.RBAC
      stat_prefix: edge_only
      rules:
        action: ALLOW
        policies: $policies
EOF
    mv "$out/edge-rbac.yaml.tmp" "$rbac"
}

# The edge gate, an HTTP RBAC filter Envoy evaluates on every request, also on
# connections opened before: "pass" (a DENY rule with no policy denies nothing) or
# "refused" (an ALLOW rule with no policy admits nothing). Alone in its own watched
# directory, written once at start and once more if the edge name becomes ambiguous.
gate_dir="$out/gate"
gate="$gate_dir/edge-gate.yaml"
write_gate() {
    if [ "$1" = refused ]; then action=ALLOW; else action=DENY; fi
    cat > "$out/edge-gate.yaml.tmp" <<EOF || return 1
version_info: "$1"
resources:
  - "@type": type.googleapis.com/envoy.config.core.v3.TypedExtensionConfig
    name: edge_gate
    typed_config:
      "@type": type.googleapis.com/envoy.extensions.filters.http.rbac.v3.RBAC
      rules: { action: $action, policies: {} }
EOF
    mv "$out/edge-gate.yaml.tmp" "$gate"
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
# Each request is bounded (2 s, then killed), connect and read alike, so an admin
# port that accepts and then stalls never holds up the watcher; `cat` replaces bash,
# so nothing outlives the kill and keeps the pipe open.
# With NEST_GRPC_ADMIN_PORT=0 the port is the one Envoy reports in admin.address.
admin_get() {
    command -v bash >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1 || return 1
    bound=$admin
    if [ "$bound" = 0 ]; then
        bound=$(sed -n 's/^127\.0\.0\.1:\([0-9]\{1,5\}\)$/\1/p' "$admin_address" 2>/dev/null)
        [ -n "$bound" ] || return 1
    fi
    timeout -k 1 2 bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1" || exit 1
printf "GET %s HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n" "$2" >&3
exec cat <&3' admin "$bound" "$1" 2>/dev/null | tr -d '\r'
}

# Waits for Envoy to report that it accepted the RBAC filter for $1 (the network
# filter, edge_rbac, by default; $2 names another, such as http_filter.edge_gate).
# A hard deadline by the clock: no attempt starts after 15 s, and each is bounded
# by admin_get's own 2 s, so it returns within about 18 s whatever the admin port does.
wait_applied() {
    filter=${2:-network_filter.edge_rbac}
    deadline=$(( $(date +%s) + 15 ))
    while [ "$(date +%s)" -lt "$deadline" ] && kill -0 "$parent" 2>/dev/null; do
        if admin_get "/stats?filter=$filter.version_text" \
            | grep -qxF "extension_config_discovery.$filter.version_text: \"$1\""; then
            return 0
        fi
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

# Another container claims the edge name. Nobody can tell which holder is Traefik,
# and the peer Envoy enforces may itself be a claimant that held the name alone
# while Traefik was being recreated, so no holder is trusted: Envoy is switched to
# admit no edge proxy, and the watcher stops following the name for good (until
# the gateway is recreated, once an operator has removed the other claimant).
# The network RBAC refuses new connections; the edge gate refuses every further
# request on the connections already open. Both files are written and Envoy must
# confirm both within wait_applied's bound (about 18 s each, so the whole refusal
# is decided within about 36 s of the ambiguity being seen). If either write fails or
# Envoy does not confirm, the refusal cannot be verified, so Envoy is stopped: its
# connections close and nothing it admitted is served any longer (the container
# then restarts, and refuses to start while the name is still ambiguous). The state
# says Envoy admits no edge proxy only once it confirmed that.
refuse() {
    if [ -z "$refused" ]; then
        refused="$1; the gateway no longer follows $edge_name: remove the other holder of the name, then recreate the gateway"
        log "$1: switching Envoy from $current to admit no edge proxy, and no longer following $edge_name until the gateway is recreated"
    fi
    if [ "$current" != none ]; then
        write_state refused "$current" "$refused"
        if write_gate refused && write_rbac none \
            && wait_applied refused http_filter.edge_gate && wait_applied none; then
            log "Envoy admits no edge proxy: new connections from $current are refused, and connections already open carry no new request"
            current=none
        else
            log "could not confirm that Envoy refuses $current (writing $gate and $rbac, or Envoy's acknowledgement, failed): stopping Envoy so nothing it admitted is served"
            write_state refused "$current" "$refused; Envoy did not confirm the refusal and was stopped"
            kill -TERM "$parent" 2>/dev/null
            exit 1
        fi
    fi
    write_state refused "$current" "$refused"
}

# Runs beside Envoy (whose PID is $parent once this script execs it) until Envoy
# exits. Re-resolves the edge name every $refresh seconds; when the one address
# changes it rewrites the RBAC filter, and the state says ok only once Envoy reports
# that it accepted the peer resolved last. A name that stops resolving keeps the
# last peer Envoy accepted ($current), which it goes on enforcing, and marks the
# state stale; a name that resolves to several addresses is refused (above).
watch_edge() {
    set +e
    written="$edge_address/$edge_prefix"
    current=$written
    reported=
    refused=
    if wait_applied "$written"; then
        log "edge proxy $edge_name is $written; Envoy enforces it"
        write_state ok "$current" ""
    else
        report "Envoy has not confirmed the RBAC peer $written"
    fi
    while kill -0 "$parent" 2>/dev/null; do
        sleep "$refresh"
        kill -0 "$parent" 2>/dev/null || break
        if [ -n "$refused" ]; then
            refuse "$refused"
            continue
        fi
        if ! resolve_edge; then
            if [ -n "$edge_ambiguous" ]; then
                refuse "$edge_problem"
            else
                report "cannot re-resolve the edge proxy: $edge_problem"
            fi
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
mkdir -p "$out" "$rbac_dir" "$gate_dir"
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
write_gate pass || fail "cannot write $gate"
if [ "$edge_mode" = pinned ]; then
    write_state pinned "$edge_address/$edge_prefix" ""
else
    write_state starting "$edge_address/$edge_prefix" ""
fi
sed -e "s|@PUBLIC_HOST@|$host|g" \
    -e "s|@RBAC_PATH@|$rbac|g" \
    -e "s|@RBAC_DIR@|$rbac_dir|g" \
    -e "s|@GATE_PATH@|$gate|g" \
    -e "s|@GATE_DIR@|$gate_dir|g" \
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
# An earlier run's address must never stand in for this Envoy's.
admin_address="$out/admin.address"
rm -f "$admin_address"
if [ "$edge_mode" = follow ]; then
    parent=$$
    watch_edge </dev/null >/dev/null &
fi
exec "${NEST_ENVOY_BINARY:-envoy}" -c "$out/envoy.yaml" --log-level "${NEST_ENVOY_LOG_LEVEL:-info}" \
    --admin-address-path "$admin_address"
