#!/usr/bin/env bash
# Builds, checks and records one deploy image: `build-deploy-image.sh KEY`, where KEY is
# an entry of DEPLOY_IMAGE_MATRIX (`scripts/deploy-images.py matrix`). Writes
# image.oci.tar and KEY.digest to $RUNNER_TEMP/images/KEY, so several can run side by
# side on one buildx builder (.github/workflows/deploy-images.yml).
set -euo pipefail

KEY=${1:?image key}
entry=$(jq -ce --arg key "$KEY" '.include[] | select(.key == $key)' <<<"$DEPLOY_IMAGE_MATRIX")
field() { jq -r --arg name "$1" '.[$name] // ""' <<<"$entry"; }
IMAGE=$(field image)
CONTEXT=$(field context)
BASE=$(field base)
BUILD_ARGS=$(field build_args)
CHANNELS=$(field channels)
out=$RUNNER_TEMP/images/$KEY
mkdir -p "$out"

echo "== Pin base images to their current digests"
# Every external image the build names is resolved once and passed by digest, so the
# provenance records exactly what was built on. A Dockerfile reference that already has
# a digest is used as it is.
args=()
if [ -n "$BASE" ]; then
    digest=$(docker buildx imagetools inspect "$BASE" --format '{{.Manifest.Digest}}')
    echo "$BASE -> $digest"
    args+=("--build-arg=BASE_IMAGE=$BASE@$digest")
else
    refs=$(grep -oE '^FROM [^ ]+|--from=[^ ]+' "$CONTEXT/Dockerfile" |
        sed -E 's/^FROM //; s/^--from=//' | grep -E '[:/]' | grep -v '@sha256:' | sort -u)
    for ref in $refs; do
        digest=$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')
        echo "$ref -> $digest"
        args+=("--build-context=$ref=docker-image://$ref@$digest")
    done
fi
for arg in $BUILD_ARGS; do args+=("--build-arg=$arg"); done

echo "== Build the image as an OCI archive with SBOM and provenance"
docker buildx build \
    --platform "$PLATFORM" \
    "${args[@]}" \
    --build-arg "NEST_BUILD_REVISION=$GITHUB_SHA" \
    --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
    --label "org.opencontainers.image.revision=$GITHUB_SHA" \
    --label "works.cerulean.nest.channel=$CHANNELS" \
    --provenance mode=max \
    --sbom true \
    --metadata-file "$out/build-metadata.json" \
    --output "type=oci,dest=$out/image.oci.tar" \
    "$CONTEXT"

echo "== Require the provenance to name every digest the Dockerfile pins"
python3 - "$out/image.oci.tar" "$CONTEXT/Dockerfile" <<'PY'
import json, re, sys
sys.path.insert(0, "scripts")
from pathlib import Path
from runtime_image_manifest import OciArchive

archive = OciArchive(Path(sys.argv[1]))
pinned = set(re.findall(r"^COPY --from=\S+@sha256:([0-9a-f]{64})", Path(sys.argv[2]).read_text(), re.M))
root = archive.blob(json.loads(archive.read("index.json"))["manifests"][0]["digest"])
named = set()
for entry in root["manifests"]:
    for layer in archive.blob(entry["digest"])["layers"]:
        kind = (layer.get("annotations") or {}).get("in-toto.io/predicate-type", "")
        if "slsa.dev/provenance" not in kind:
            continue
        predicate = archive.blob(layer["digest"])["predicate"]
        definition = predicate.get("buildDefinition", {})
        used = predicate.get("materials") or definition.get("resolvedDependencies") or []
        for material in used:
            print("provenance:", material["uri"], material["digest"])
            named.add(material["digest"].get("sha256"))
if missing := pinned - named:
    sys.exit(f"::error::The provenance does not name {sorted(missing)}")
print(f"{len(pinned)} pinned digests are in the provenance")
PY

echo "== Smoke-test the exact archive"
# Tagged by key: the two Controller channels are the same image name.
tag=$KEY:ci
skopeo copy --override-os linux --override-arch amd64 \
    "oci-archive:$out/image.oci.tar" "docker-daemon:$tag"
case "$IMAGE" in
nest-controller)
    test "$(docker run --rm "$tag" cat /opt/nest/REVISION)" = "$GITHUB_SHA"
    test "$(docker run --rm "$tag" cat /opt/nest/CHANNEL)" = "$CHANNELS"
    docker run --rm "$tag" python -c "import nest.controller" ;;
nest-postgres-tls)
    docker run --rm --entrypoint sh "$tag" -c 'test -x /usr/local/bin/nest-postgres-tls' ;;
nest-grpc-gateway | nest-grpc-certificates)
    docker run --rm --entrypoint sh "$tag" -c \
        'for f in gateway-entrypoint.sh publish-certificate.sh renew-certificate.sh envoy.yaml.template; do test -s /opt/nest-grpc/$f; done' ;;
esac
# The labels `scripts/deploy-images.py resolve` binds a digest to.
test "$(docker image inspect "$tag" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = "$GITHUB_SHA"
test "$(docker image inspect "$tag" --format '{{index .Config.Labels "works.cerulean.nest.channel"}}')" = "$CHANNELS"
# Nothing secret is baked in: the configuration carries no credential-like variable
# (the images hold only this public repository's files).
if docker image inspect "$tag" --format '{{range .Config.Env}}{{println .}}{{end}}' |
    grep -iE '^[^=]*(PASSWORD|SECRET|TOKEN|AUTHKEY|PRIVATE_KEY)[^=]*='; then
    echo "::error::$KEY has a credential-like variable in its configuration"
    exit 1
fi

echo "== Record the digest"
digest=$(tar -xOf "$out/image.oci.tar" index.json | python3 -c \
    'import json, sys; print(json.load(sys.stdin)["manifests"][0]["digest"])')
built=$(jq -r '."containerimage.digest"' "$out/build-metadata.json")
if [[ "$digest" != "$built" ]]; then
    echo "::error::Archive digest $digest differs from the build's $built"
    exit 1
fi
echo "$digest" >"$out/$KEY.digest"
