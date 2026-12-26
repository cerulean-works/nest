#!/usr/bin/env bash
# A redeploy that re-clones the checkout leaves the gRPC services intact (#246).
#
# Dokploy deletes and re-clones the deployment's checkout on every deploy. Before
# #246 the gateway, the certificate publisher and the ACME client bind-mounted
# deploy/public-grpc from it, so any of them the deploy did not recreate kept a bind
# of the deleted directory and saw an empty /opt/nest-grpc. This test runs those
# three services of compose.dokploy.yaml from a disposable copy of the checkout,
# replaces that copy the way a re-clone does, and checks the running containers:
#
#   1. not recreated at all: each still has every script, byte for byte the
#      reviewed one, and no bind mount; `publish-certificate.sh --status` works in
#      the publisher, and the ACME client's renew-certificate.sh runs (and fails
#      closed without accepted terms of service);
#   2. a redeploy (`up -d --build`) of the unchanged revision from the new checkout:
#      the containers it leaves, recreated or not, pass the same checks. Compose
#      recreates services with `pull_policy: build` on such an `up` even when the
#      build is a cache hit with the same image ID (seen in CI), so this does not
#      require the same containers; it logs whether they were recreated.
#
# The gateway and the ACME client idle here instead of running Envoy and lego (no
# Controller, certificate or ACME CA); tests/smoke_public_grpc_networks.sh runs the
# real gateway and its health check. Needs Docker. Contacts no real host or CA.
set -euo pipefail

cd "$(dirname "$0")/.."
source_dir=$PWD
work=$(mktemp -d)
checkout=$work/checkout
# Unique per run, so concurrent local runs never share a project or network. The
# fixed subnets below make an overlapping run fail at network creation instead.
run_id=$(basename "$work" | tr -cd 'a-z0-9' | tail -c 8)$$
project=nest-reclone-smoke-$run_id
edge_network=nest-reclone-smoke-edge-$run_id
services=(grpc-gateway grpc-certificate-publisher grpc-certificates)

dc() {
    docker compose -p "$project" --project-directory "$checkout" \
        -f "$checkout/compose.dokploy.yaml" -f "$checkout/compose.build.yaml" -f "$work/idle.yaml" \
        --env-file "$work/.env" --profile public-grpc --profile public-grpc-acme "$@"
}

cleanup() {
    status=$?
    if [ "$status" -ne 0 ] && [ -d "$checkout" ]; then
        dc ps --all || true
        dc logs --no-color --tail 40 "${services[@]}" || true
    fi
    if [ -d "$checkout" ]; then
        dc down --timeout 5 --volumes --remove-orphans >/dev/null 2>&1 || true
    fi
    docker network rm "$edge_network" >/dev/null 2>&1 || true
    rm -rf -- "${work:?}"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# What a clone contains: the committed files the Compose file and its builds use.
clone() {
    mkdir "$checkout"
    git -C "$source_dir" ls-files -z compose.dokploy.yaml compose.build.yaml deploy docker \
        | tar -C "$source_dir" --null -T - -cf - | tar -C "$checkout" -xf -
}

# Outside the checkout, as Dokploy's Environment panel is to the clone.
cat > "$work/.env" <<EOF
NEST_TAILSCALE_AUTHKEY=''
NEST_GRPC_CLOUDFLARE_DNS_API_TOKEN='smoke-not-a-token'
NEST_GRPC_EDGE_NETWORK='$edge_network'
NEST_GRPC_ORIGIN_SUBNET='10.253.249.0/28'
NEST_GRPC_ORIGIN_IP_RANGE='10.253.249.8/29'
NEST_GRPC_GATEWAY_ADDRESS='10.253.249.2'
NEST_GRPC_EDGE_PROXY='10.231.9.7/32'
EOF
cat > "$work/idle.yaml" <<'EOF'
services:
  grpc-gateway:
    entrypoint: ["/bin/sh", "-c", "exec sleep 86400"]
    healthcheck:
      disable: true
  grpc-certificates:
    entrypoint: ["/bin/sh", "-c", "exec sleep 86400"]
EOF

if docker compose -p "$project" ps --all --quiet 2>/dev/null | grep -q .; then
    fail "Compose project $project already exists"
fi
docker network create --subnet 10.231.9.0/24 "$edge_network" >/dev/null
clone
dc up -d --build --quiet-pull --no-deps "${services[@]}"

ids() {
    local service container
    for service in "${services[@]}"; do
        container=$(dc ps --all --quiet "$service")
        printf '%s %s image=%s config-hash=%s\n' "$service" "${container:0:12}" \
            "$(docker inspect --format '{{.Image}}' "$container" | cut -c8-19)" \
            "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$container" | cut -c1-12)"
    done
}
before=$(ids)

check() { # label
    local service container binds expected actual
    for service in "${services[@]}"; do
        container=$(dc ps --quiet "$service")
        [ -n "$container" ] || fail "$1: $service is not running"
        binds=$(docker inspect --format '{{range .Mounts}}{{if eq .Type "bind"}}{{.Source}} {{end}}{{end}}' "$container")
        [ -z "$binds" ] || fail "$1: $service bind-mounts $binds"
        expected=$(cd "$checkout/deploy/public-grpc" \
            && sha256sum envoy.yaml.template gateway-entrypoint.sh publish-certificate.sh renew-certificate.sh)
        actual=$(docker exec -w /opt/nest-grpc "$container" sh -c \
            'ls -A | tr "\n" " "; echo; sha256sum envoy.yaml.template gateway-entrypoint.sh publish-certificate.sh renew-certificate.sh')
        [ "$(head -n 1 <<<"$actual")" = "envoy.yaml.template gateway-entrypoint.sh publish-certificate.sh renew-certificate.sh " ] \
            || fail "$1: $service has /opt/nest-grpc: $(head -n 1 <<<"$actual")"
        [ "$(tail -n +2 <<<"$actual")" = "$expected" ] || fail "$1: $service runs scripts other than the checkout's"
        docker exec "$container" sh -n /opt/nest-grpc/gateway-entrypoint.sh \
            || fail "$1: $service cannot parse gateway-entrypoint.sh"
    done
    dc exec -T grpc-certificate-publisher /bin/sh /opt/nest-grpc/publish-certificate.sh --status \
        > "$work/status.txt" || { cat "$work/status.txt"; fail "$1: publish-certificate.sh --status failed"; }
    grep -q '^active generation: ' "$work/status.txt" || fail "$1: --status printed no generation"
    set +e
    dc exec -T grpc-certificates /bin/sh /opt/nest-grpc/renew-certificate.sh > "$work/renew.txt" 2>&1
    local renew=$?
    set -e
    [ "$renew" -eq 2 ] && grep -q "terms of service" "$work/renew.txt" \
        || { cat "$work/renew.txt"; fail "$1: renew-certificate.sh did not run from the image (exit $renew)"; }
}
check "before the re-clone"

# The re-clone: the old checkout directory is deleted and a new one takes its path.
mv "$checkout" "$work/old-checkout"
clone
rm -rf -- "${work:?}/old-checkout"

check "after the re-clone, not recreated"
echo "PASS: after a re-clone, the running gRPC services keep their scripts; --status works"

dc up -d --build --quiet-pull --no-deps "${services[@]}"
after=$(ids)
printf 'before the redeploy:\n%s\nafter it:\n%s\n' "$before" "$after"
check "after a redeploy of the same revision"
echo "PASS: after a redeploy of the same revision the gRPC services still pass"
