# Sourced by the Compose smoke tests (tests/smoke_*.sh). NEST_SMOKE_ID, optional, is
# appended to their Compose project, container, network, label and image names, so
# two runs on one Docker daemon never share a name (#463); CI sets
# <run id>-<attempt>-<group>. Unset, every name is the one the scripts always used.
NEST_SMOKE_ID=${NEST_SMOKE_ID:-}
if [[ -n $NEST_SMOKE_ID && ! $NEST_SMOKE_ID =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]]; then
    echo "NEST_SMOKE_ID must be 1-41 lowercase letters, digits and hyphens, got '$NEST_SMOKE_ID'" >&2
    exit 2
fi

# smoke_name BASE: BASE, or BASE-<NEST_SMOKE_ID>.
smoke_name() {
    printf '%s%s\n' "$1" "${NEST_SMOKE_ID:+-$NEST_SMOKE_ID}"
}
