#!/usr/bin/env bash
# Prebuilt, digest-pinned deploy images (#467), against a throwaway local registry:
#
#   1. a deploy of compose.dokploy.yaml, run the way Dokploy runs it
#      (`up -d --build`), with no copy of the image on the host, only pulls: the
#      output shows a pull and no build, and the container runs the pinned digest;
#   2. pushing other content over the same tag afterwards changes nothing: a forced
#      redeploy, again with no local copy, pulls the pinned digest, not the tag;
#   3. an unset or empty image variable fails the deploy at its pull and starts
#      nothing, even with a stale image under the old local default on the host;
#   4. compose.dokploy.yaml alone builds nothing, and the development override
#      compose.build.yaml still builds the image and starts the service.
#   5. the image-guard service refuses an image named by tag before anything
#      starts, and passes when every image is a digest.
#   6. the guard runs on its own literal digest: a doctored NEST_TAILSCALE_IMAGE
#      tag is refused, not run as the checker;
#   7. a refused redeploy over a running stack: the guard-first command keeps the
#      running container up; a plain up runs nothing unpinned (and may stop it).
#
# Uses the postgres-tls service (no network, no credentials) as the deployed
# service; every published service is pinned the same way (scripts/deploy-images.py
# check). Needs Docker with Compose and network access to pull registry:2 and the
# PostgreSQL base image. Contacts no real registry with credentials.
set -euo pipefail

cd "$(dirname "$0")/.."
. tests/smoke_isolation.sh
fixture=$(mktemp -d)
export COMPOSE_PROJECT_NAME=$(smoke_name nest-deploy-images-smoke)
registry_name=$COMPOSE_PROJECT_NAME-registry
compose=(docker compose --progress plain -f compose.dokploy.yaml --env-file "$fixture/.env" --profile local-db)
build=(docker compose --progress plain -f compose.dokploy.yaml -f compose.build.yaml --env-file "$fixture/.env" --profile local-db)

cleanup() {
    "${compose[@]}" down --timeout 10 --volumes >/dev/null 2>&1 || true
    docker rm -f "$registry_name" >/dev/null 2>&1 || true
    docker image rm -f "${cleanup_images[@]}" >/dev/null 2>&1 || true
    rm -rf "$fixture"
}
cleanup_images=(nest-postgres-tls:smoke-local)
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# Removes every local copy of the repository's images, so the next `up` must pull.
forget() {
    docker image ls --format '{{.Repository}}:{{.Tag}} {{.ID}}' "$repository" |
        awk '{print $2}' | sort -u | xargs -r docker image rm -f >/dev/null
    test -z "$(docker image ls -q "$repository")" || fail "local copies of $repository remain"
}

write_env() { # image
    printf "NEST_TAILSCALE_AUTHKEY=''\nNEST_POSTGRES_TLS_IMAGE='%s'\n" "$1" > "$fixture/.env"
}

docker run -d --name "$registry_name" -p 127.0.0.1::5000 registry:2 >/dev/null
port=$(docker port "$registry_name" 5000/tcp | head -n1 | sed 's/.*://')
repository=localhost:$port/nest-postgres-tls
tag=$repository:release-0123456789abcdef0123456789abcdef01234567
for _ in $(seq 30); do
    curl -fsS "http://127.0.0.1:$port/v2/" >/dev/null 2>&1 && break
    sleep 1
done

# What CI publishes: the image, pushed under its commit tag, and its digest.
docker build -q -t "$tag" deploy/postgres-tls >/dev/null
docker push -q "$tag" >/dev/null
pinned=$(docker image inspect "$tag" --format '{{range .RepoDigests}}{{println .}}{{end}}' |
    grep -m1 "^$repository@sha256:")
[[ "$pinned" =~ @sha256:[0-9a-f]{64}$ ]] || fail "no digest recorded for $tag"
write_env "$pinned"

# compose.dokploy.yaml has nothing to build; the deploy file must say so to Compose too.
NEST_TAILSCALE_AUTHKEY= NEST_GRPC_ORIGIN_IP_RANGE=172.31.250.8/29 \
    docker compose -f compose.dokploy.yaml --profile '*' config --format json |
    python3 -c 'import json, sys
services = json.load(sys.stdin)["services"]
built = sorted(name for name, service in services.items() if "build" in service)
sys.exit(f"services with a build: {built}" if built else 0)'

# 1. A deploy with no local copy pulls and builds nothing.
forget
"${compose[@]}" up -d --build --no-deps postgres-tls > "$fixture/deploy.log" 2>&1 \
    || { cat "$fixture/deploy.log"; fail "deploy failed"; }
grep -qiE 'pull' "$fixture/deploy.log" || { cat "$fixture/deploy.log"; fail "the deploy pulled nothing"; }
if grep -qiE 'building|naming to|\[\+\] build' "$fixture/deploy.log"; then
    cat "$fixture/deploy.log"
    fail "the deploy built an image"
fi
container=$("${compose[@]}" ps -q postgres-tls)
test "$(docker inspect "$container" --format '{{.Config.Image}}')" = "$pinned" \
    || fail "the container does not name the pinned digest"
running=$(docker inspect "$container" --format '{{.Image}}')
test "$(docker image inspect "$pinned" --format '{{.Id}}')" = "$running" \
    || fail "the container does not run the pinned content"
echo "PASS: a deploy with no local image pulled $pinned and built nothing"

# 2. Tampering with the tag after the deploy changes nothing that runs.
mkdir "$fixture/tampered"
printf 'FROM %s\nRUN touch /tampered\n' "$pinned" > "$fixture/tampered/Dockerfile"
docker build -q -t "$tag" "$fixture/tampered" >/dev/null
docker push -q "$tag" >/dev/null
moved=$(docker image inspect "$tag" --format '{{range .RepoDigests}}{{println .}}{{end}}' |
    grep "^$repository@sha256:" | grep -v -x -F "$pinned" | head -n1)
test -n "$moved" || fail "the tampered push did not move the tag"
"${compose[@]}" rm --stop --force postgres-tls >/dev/null 2>&1
forget
"${compose[@]}" up -d --build --force-recreate --no-deps postgres-tls > "$fixture/redeploy.log" 2>&1 \
    || { cat "$fixture/redeploy.log"; fail "redeploy failed"; }
container=$("${compose[@]}" ps -q postgres-tls)
test "$(docker inspect "$container" --format '{{.Config.Image}}')" = "$pinned" \
    || fail "the redeploy did not keep the pinned digest"
docker exec "$container" test ! -e /tampered || fail "the redeploy runs the tampered image"
echo "PASS: the tag now names $moved, but the redeploy still runs $pinned"
"${compose[@]}" down --timeout 10 --volumes >/dev/null 2>&1

# 3. Fail closed (review of #469): with a stale image under the old local default on
# the host, an unset or empty NEST_POSTGRES_TLS_IMAGE fails the deploy at its pull
# and creates nothing, rather than running that image.
docker tag "$pinned" nest-postgres-tls:local
cleanup_images+=(nest-postgres-tls:local)
for value in unset empty; do
    if [ "$value" = unset ]; then
        printf "NEST_TAILSCALE_AUTHKEY=''\n" > "$fixture/.env"
    else
        printf "NEST_TAILSCALE_AUTHKEY=''\nNEST_POSTGRES_TLS_IMAGE=''\n" > "$fixture/.env"
    fi
    if "${compose[@]}" up -d --build --no-deps postgres-tls > "$fixture/unset.log" 2>&1; then
        cat "$fixture/unset.log"
        fail "a deploy with NEST_POSTGRES_TLS_IMAGE $value succeeded"
    fi
    grep -q 'nest-image-not-set.invalid' "$fixture/unset.log" \
        || { cat "$fixture/unset.log"; fail "the $value failure does not name the missing image"; }
    test -z "$("${compose[@]}" ps --all --quiet postgres-tls)" \
        || fail "a deploy with NEST_POSTGRES_TLS_IMAGE $value created a container"
done
echo "PASS: an unset or empty image variable fails at the pull and runs nothing local"

# 4. Only the development override builds.
write_env nest-postgres-tls:smoke-local
"${compose[@]}" build > "$fixture/build-deploy-file.log" 2>&1 \
    || { cat "$fixture/build-deploy-file.log"; fail "compose build of the deploy file failed"; }
if docker image inspect nest-postgres-tls:smoke-local >/dev/null 2>&1; then
    fail "compose.dokploy.yaml alone built an image"
fi
"${build[@]}" up -d --build --wait --wait-timeout 120 --no-deps postgres-tls > "$fixture/dev.log" 2>&1 \
    || { cat "$fixture/dev.log"; fail "the development override did not build and start postgres-tls"; }
docker image inspect nest-postgres-tls:smoke-local >/dev/null \
    || fail "the development override built no image"
echo "PASS: only compose.build.yaml builds, and its build starts healthy"
"${build[@]}" down --timeout 10 --volumes >/dev/null 2>&1

# 5. The image guard (review of #469): with its dependencies, as a deploy starts it,
# postgres-tls waits for image-guard, which refuses an image named by tag and starts
# nothing; with every image a digest it passes and postgres-tls starts.
printf "NEST_TAILSCALE_AUTHKEY=''\nNEST_CONTROLLER_IMAGE='%s'\nNEST_POSTGRES_TLS_IMAGE='%s'\n" \
    "$pinned" "$tag" > "$fixture/.env"
if "${compose[@]}" up -d --no-build postgres-tls > "$fixture/guard.log" 2>&1; then
    cat "$fixture/guard.log"
    fail "the image guard let a tag through"
fi
"${compose[@]}" logs image-guard 2>&1 | grep -q 'refusing to deploy.*NEST_POSTGRES_TLS_IMAGE=' \
    || { cat "$fixture/guard.log"; "${compose[@]}" logs image-guard; fail "the guard did not name the tag"; }
test -z "$("${compose[@]}" ps --all --quiet postgres-tls | xargs -r docker inspect --format '{{.State.StartedAt}}' | grep -v '^0001-')" \
    || fail "postgres-tls started although the guard refused"
"${compose[@]}" down --timeout 10 --volumes >/dev/null 2>&1
write_env "$pinned"
printf "NEST_CONTROLLER_IMAGE='%s'\n" "$pinned" >> "$fixture/.env"
"${compose[@]}" up -d --no-build --wait --wait-timeout 120 postgres-tls > "$fixture/guard-pass.log" 2>&1 \
    || { cat "$fixture/guard-pass.log"; "${compose[@]}" logs image-guard; fail "the guard refused digests"; }
echo "PASS: the image guard refuses a tag before anything starts and passes digests"

# 6. The guard's own image is a literal digest (review of #469): a mutable
# NEST_TAILSCALE_IMAGE whose shell would "pass" any check does not run the check.
# A local image under a tag whose /bin/sh exits 0 for anything is refused.
mkdir "$fixture/evil"
guard_image=$(NEST_TAILSCALE_AUTHKEY= docker compose -f compose.dokploy.yaml config --format json |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["services"]["image-guard"]["image"])')
printf 'FROM %s\nRUN rm /bin/sh && printf "#!/bin/busybox sh\\nexit 0\\n" > /bin/sh && chmod 755 /bin/sh\n' \
    "$guard_image" > "$fixture/evil/Dockerfile"
docker build -q -t nest-smoke/evil-tailscale:latest "$fixture/evil" >/dev/null
cleanup_images+=(nest-smoke/evil-tailscale:latest)
running=$("${compose[@]}" ps -q postgres-tls)
printf "NEST_TAILSCALE_IMAGE='nest-smoke/evil-tailscale:latest'\n" >> "$fixture/.env"
if "${compose[@]}" run --rm --no-deps image-guard > "$fixture/evil.log" 2>&1; then
    cat "$fixture/evil.log"
    fail "the guard passed with NEST_TAILSCALE_IMAGE set to a tag"
fi
grep -q 'refusing to deploy.*NEST_TAILSCALE_IMAGE=nest-smoke/evil-tailscale:latest' "$fixture/evil.log" \
    || { cat "$fixture/evil.log"; fail "the guard did not name the Tailscale tag"; }
echo "PASS: the guard runs on its own pinned image and refuses a doctored Tailscale tag"

# 7. A refused redeploy over a running stack. The required guard-first deploy
# command (docs/source/deploy-images.md) runs the guard alone first, so a refused
# value stops nothing: the running container is the same one, still running.
printf "NEST_TAILSCALE_AUTHKEY=''\nNEST_CONTROLLER_IMAGE='%s'\nNEST_POSTGRES_TLS_IMAGE='%s'\n" \
    "$pinned" "$tag" > "$fixture/.env"
if "${compose[@]}" run --rm --no-deps image-guard > "$fixture/first.log" 2>&1 \
    && "${compose[@]}" up -d --remove-orphans postgres-tls >> "$fixture/first.log" 2>&1; then
    cat "$fixture/first.log"
    fail "the guard-first command deployed a tag"
fi
test "$("${compose[@]}" ps -q postgres-tls)" = "$running" \
    || fail "the guard-first refusal replaced the running postgres-tls"
test "$(docker inspect "$running" --format '{{.State.Running}}')" = true \
    || fail "the guard-first refusal stopped the running postgres-tls"
echo "PASS: a refused guard-first redeploy leaves the running container up"

# Plain `up` (Dokploy's default command): Compose replaces changed containers in
# its create phase, before the start phase waits for image-guard. The tag never
# runs, but the old container may already be gone: the outage the docs warn of,
# which preflight before every save prevents.
if "${compose[@]}" up -d postgres-tls > "$fixture/plain.log" 2>&1; then
    cat "$fixture/plain.log"
    fail "a plain up deployed a tag"
fi
for id in $("${compose[@]}" ps --all -q postgres-tls); do
    image=$(docker inspect "$id" --format '{{.Config.Image}}')
    state=$(docker inspect "$id" --format '{{.State.Running}}')
    if [ "$state" = true ] && [ "$image" != "$pinned" ]; then
        fail "a plain up runs $image after the guard refused it"
    fi
done
if [ "$("${compose[@]}" ps -q postgres-tls)" = "$running" ] \
    && [ "$(docker inspect "$running" --format '{{.State.Running}}' 2>/dev/null)" = true ]; then
    echo "INFO: this Compose kept the old postgres-tls running after the refusal"
else
    echo "INFO: this Compose stopped the old postgres-tls before the guard refused (outage)"
fi
echo "PASS: a plain up refused by the guard runs nothing unpinned"
