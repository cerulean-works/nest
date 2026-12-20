#!/bin/sh
# Prints the release tag a Controller image is built from, or nothing.
#
# Usage: build-tag.sh REVISION [TAG] [CONTEXT]
#
# REVISION is the commit docker/build-revision.sh recorded. TAG (the NEST_BUILD_TAG
# build argument) wins when given. Otherwise the build context's `.git/refs/tags/`
# and `.git/packed-refs` are searched, without running git, for a `v*` tag that
# names exactly REVISION (a lightweight tag, or a packed one, annotated tags through
# their peeled `^` line; loose annotated tags are not read). Only `vX.Y.Z[aN|bN|rcN]` is printed; an untagged build, no revision or
# a malformed value prints nothing, so the Console keeps `main`.
set -eu

revision="${1:-}"
tag="${2:-}"
context="${3:-.}"
git="$context/.git"
pattern='^v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}((a|b|rc)[0-9]{1,4})?$'

if [ -z "$tag" ] && [ "${#revision}" -eq 40 ]; then
    if [ -d "$git/refs/tags" ]; then
        for file in "$git"/refs/tags/v*; do
            [ -f "$file" ] || continue
            if [ "$(head -n 1 "$file")" = "$revision" ]; then
                tag="${file##*/}"
                break
            fi
        done
    fi
    if [ -z "$tag" ] && [ -f "$git/packed-refs" ]; then
        tag=$(awk -v rev="$revision" '
            /^\^/ { if (substr($1, 2) == rev && name != "") { print name; exit } next }
            { name = ""; if ($2 ~ /^refs\/tags\/v/) { name = substr($2, 11); if ($1 == rev) { print name; exit } } }
        ' "$git/packed-refs")
    fi
fi

case "$tag" in
*[!A-Za-z0-9.]*) tag="" ;;
esac
if printf '%s\n' "$tag" | grep -Eq "$pattern"; then
    printf '%s\n' "$tag"
fi
