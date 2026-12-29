#!/usr/bin/env bash
# Runs `COMMAND NAME` once per NAME, side by side in one CI job.
#
#   scripts/run-parallel.sh [--jobs N] [--timeout SECONDS] COMMAND NAME...
#
# Each run's output is printed whole, in a log group of its own, when it ends. Every
# run finishes even when another fails; the exit status is 1 if any of them failed.
# --jobs caps how many run at once (default: all). A run over --timeout (default 900)
# is stopped, so one that hangs fails with its output instead of taking the job's.
set -euo pipefail

jobs=0
limit=900
while [[ ${1:-} == --* ]]; do
    case $1 in
    --jobs) jobs=${2:?} ;;
    --timeout) limit=${2:?} ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
    esac
    shift 2
done
[ $# -ge 2 ] || { echo "usage: $0 [--jobs N] [--timeout SECONDS] COMMAND NAME..." >&2; exit 2; }
command=$1
shift
[ "$jobs" -gt 0 ] || jobs=$#

logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
declare -A name_of=() started=()
failed=()
summary=()

finish() { # waits for one run and reports it
    local pid status=0 name seconds
    wait -n -p pid "${!name_of[@]}" || status=$?
    name=${name_of[$pid]}
    seconds=$((SECONDS - started[$pid]))
    unset "name_of[$pid]"
    echo "::group::$name (exit $status, $seconds s)"
    # A run's output can't open or close this job's groups.
    sed -E 's/^::(end)?group::/  &/' "$logs/$name"
    echo "::endgroup::"
    summary+=("$(printf '%-24s exit %-3s %5s s' "$name" "$status" "$seconds")")
    if [ "$status" -ne 0 ]; then
        failed+=("$name")
        [ "$status" -ne 124 ] || echo "$name was stopped after $limit s"
        echo "::error::$name failed (exit $status)"
    fi
}

for name; do
    while [ "${#name_of[@]}" -ge "$jobs" ]; do finish; done
    timeout --kill-after=60 "$limit" "$command" "$name" >"$logs/$name" 2>&1 </dev/null &
    name_of[$!]=$name
    started[$!]=$SECONDS
done
while [ "${#name_of[@]}" -gt 0 ]; do finish; done

printf '%s\n' "${summary[@]}"
if [ "${#failed[@]}" -gt 0 ]; then
    echo "failed: ${failed[*]}" >&2
    exit 1
fi
