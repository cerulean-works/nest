#!/usr/bin/env bash
# Installs the one shellcheck version CI uses into the directory given, checked
# against its SHA-256. The runner image (Dockerfile) and the GitHub-hosted test jobs
# (.github/workflows/tests.yml) both run it, so test_shellcheck reports the same
# findings wherever it runs.
set -euo pipefail

version=0.11.0
sha256=8c3be12b05d5c177a04c29e3c78ce89ac86f1595681cab149b65b97c4e227198

[ "$#" = 1 ] || { echo "usage: $0 DIRECTORY" >&2; exit 2; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -fsSL --retry 3 -o "$work/shellcheck.tar.xz" \
    "https://github.com/koalaman/shellcheck/releases/download/v$version/shellcheck-v$version.linux.x86_64.tar.xz"
echo "$sha256  $work/shellcheck.tar.xz" | sha256sum --check --quiet
tar -xJf "$work/shellcheck.tar.xz" -C "$work" --no-same-owner
install -m 0755 "$work/shellcheck-v$version/shellcheck" "$1/shellcheck"
