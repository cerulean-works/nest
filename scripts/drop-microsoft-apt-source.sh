#!/usr/bin/env bash
# Remove the packages.microsoft.com apt source that hosted CI runners come with.
#
# Nothing the Tests or Console jobs install comes from it, and runners hosted outside
# Azure sometimes get 403 ("no longer signed") from it, which fails every later
# apt-get update. Only a file whose every source is Microsoft's is removed; a file that
# also lists another source is left in place with a warning, so no other source is lost.
#
# Usage: drop-microsoft-apt-source.sh [sources-dir]   (default /etc/apt/sources.list.d)
set -euo pipefail

dir=${1:-/etc/apt/sources.list.d}

for f in "$dir"/*; do
  [ -f "$f" ] || continue
  grep -q 'packages\.microsoft\.com' "$f" || continue
  # One awk pass over the whole file decides; no pipe that could close early and
  # fail under pipefail. It exits 0 only if every non-comment http(s) host in the
  # file is packages.microsoft.com, and anything else (including an awk error)
  # keeps the file.
  if awk '
      /^[[:space:]]*#/ { next }
      {
        line = $0
        while (match(line, /https?:\/\/[^\/[:space:]]+/)) {
          host = substr(line, RSTART, RLENGTH)
          line = substr(line, RSTART + RLENGTH)
          if (host !~ /^https?:\/\/packages\.microsoft\.com$/) other = 1
        }
      }
      END { exit other ? 1 : 0 }' "$f"; then
    echo "Removing $f"
    rm -f -- "$f"
  else
    echo "::warning::$f also lists another apt source; leaving it in place"
  fi
done
