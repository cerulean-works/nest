#!/bin/sh
# Prints the commit a Controller image is built from, or nothing when unknown.
#
# Usage: build-revision.sh [REVISION] [CONTEXT]
#
# REVISION (the NEST_BUILD_REVISION build argument) wins when given. Otherwise the
# build context's Git checkout is read without running git: `.git/HEAD`, either a
# detached commit or a branch resolved through `.git/refs/` or `.git/packed-refs`
# (the Dockerfile lets only these into the build context). Only a full 40-character
# lowercase commit is printed; anything else (no checkout, a worktree whose `.git`
# is a file, a malformed value) prints nothing, so the Console falls back to `@main`
# and says so. See docs/source/deploy.md.
set -eu

revision="${1:-}"
context="${2:-.}"
git="$context/.git"

if [ -z "$revision" ] && [ -f "$git/HEAD" ]; then
    head=$(head -n 1 "$git/HEAD")
    case "$head" in
    "ref: "*)
        ref="${head#ref: }"
        if [ -f "$git/$ref" ]; then
            revision=$(head -n 1 "$git/$ref")
        elif [ -f "$git/packed-refs" ]; then
            revision=$(awk -v ref="$ref" '$2 == ref { print $1; exit }' "$git/packed-refs")
        fi
        ;;
    *) revision="$head" ;;
    esac
fi

case "$revision" in
*[!0-9a-f]*) exit 0 ;;
esac
if [ "${#revision}" -eq 40 ]; then
    printf '%s\n' "$revision"
fi
