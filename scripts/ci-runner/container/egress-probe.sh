#!/usr/bin/env bash
# setup-runners.sh's egress preflight, inside a probe container on a runner's network
# as the unprivileged `runner` user. Reads "CATEGORY HOST PORT" lines on stdin and
# prints "CATEGORY open" or "CATEGORY closed" for each, never the host or port.
set -uo pipefail
while read -r category host port; do
    [[ $category =~ ^[a-z]+$ && $port =~ ^[0-9]+$ ]] || continue
    # shellcheck disable=SC2016 # expanded by the inner shell
    if timeout 3 bash -c 'exec 3<> "/dev/tcp/$1/$2"' sh "$host" "$port" 2>/dev/null; then
        echo "$category open"
    else
        echo "$category closed"
    fi
done
