#!/usr/bin/env bash
# Runs one deployment smoke test by its group name, beside the others on one Docker
# daemon (.github/workflows/deployment-smokes.yml). Needs the image in
# NEST_CONTROLLER_IMAGE; the group is added to NEST_SMOKE_ID, so no two share a name.
set -euo pipefail

cd "$(dirname "$0")/.."
group=${1:?group}
case $group in
postgres) script=smoke_compose_postgres.sh ;;               # Compose's default and local-db PostgreSQL, persistence, backups
env-only) script=smoke_compose_env.sh ;;                    # the environment-only deployment, no mounted credentials
postgres-upgrade) script=smoke_compose_postgres_upgrade.sh ;; # the documented PostgreSQL 17 to 18 upgrade and rollback
postgres-tls) script=smoke_compose_postgres_tls.sh ;;       # an operator's certificate for local-db (#127, #432)
postgres-internal-ca) script=smoke_compose_postgres_internal_ca.sh ;; # the internal CA and its rotation (#432)
tailnet-ssh) script=smoke_tailnet_ssh.sh ;;                 # Controller to Login Node SSH through the Tailnet proxy
public-grpc-networks) script=smoke_public_grpc_networks.sh ;; # the public gRPC gateway on a multi-network host (#109)
two-environments) script=smoke_two_environments.sh ;;       # Main and Release behind one real Traefik (#118)
redeploy-reclone) script=smoke_redeploy_reclone.sh ;;       # a re-cloned checkout leaves the gRPC services intact (#246)
*) echo "unknown smoke group $group" >&2; exit 2 ;;
esac
export NEST_SMOKE_ID=${NEST_SMOKE_ID:+$NEST_SMOKE_ID-}$group
exec bash "tests/$script"
