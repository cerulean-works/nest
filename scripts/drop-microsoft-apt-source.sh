#!/usr/bin/env bash
# Remove the packages.microsoft.com apt source that hosted CI runners come with.
#
# Nothing the Tests or Console jobs install comes from it, and runners hosted outside
# Azure sometimes get 403 ("no longer signed") from it, which fails every later
# apt-get update. A file is removed only if it has an active Microsoft entry and every
# active entry in it is Microsoft's; a file that also has any other source, whatever
# its URI scheme, is left in place with a warning, so no other source is lost.
#
# Usage: drop-microsoft-apt-source.sh [sources-dir]   (default /etc/apt/sources.list.d)
set -euo pipefail

dir=${1:-/etc/apt/sources.list.d}

for f in "$dir"/*; do
  [ -f "$f" ] || continue
  # One awk pass over the whole file reads its active entries: the URI of each
  # one-line `deb`/`deb-src` entry (after any [options]) and every URI of a deb822
  # `URIs:` field, continuation lines included. Comments are skipped. It exits
  #   0  remove: at least one Microsoft entry and no other entry
  #   3  keep:   a Microsoft entry and another entry
  #   4  skip:   no active Microsoft entry
  # and anything else (an awk error included) keeps the file.
  status=0
  awk '
    function classify(uri) {
      if (uri ~ /^https?:\/\/packages\.microsoft\.com(\/|$)/) microsoft = 1
      else other = 1
    }
    /^[[:space:]]*(#|$)/ { next }
    {
      if ($0 ~ /^[[:space:]]/) {
        if (in_uris) for (i = 1; i <= NF; i++) classify($i)
        next
      }
      in_uris = 0
    }
    $1 == "deb" || $1 == "deb-src" {
      i = 2
      if ($i ~ /^\[/) { while (i <= NF && $i !~ /\]$/) i++; i++ }
      if (i <= NF) classify($i); else other = 1
      next
    }
    tolower($0) ~ /^uris:/ {
      in_uris = 1
      n = split(substr($0, 6), uris)
      for (i = 1; i <= n; i++) classify(uris[i])
      next
    }
    END { exit microsoft ? (other ? 3 : 0) : 4 }' "$f" || status=$?
  case $status in
    0) echo "Removing $f"; rm -f -- "$f" ;;
    4) ;;
    3) echo "::warning::$f also lists another apt source; leaving it in place" ;;
    *) echo "::warning::could not read the apt sources in $f; leaving it in place" ;;
  esac
done
