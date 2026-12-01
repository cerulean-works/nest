#!/bin/sh
# Validates the public gRPC gateway's certificate/key pair and publishes it to Envoy
# atomically (#126, H08/R3).
#
#   publish-certificate.sh --watch          migrate the volume, then publish each
#                                           candidate the ACME client hands off, every
#                                           NEST_GRPC_PUBLISH_INTERVAL seconds
#   publish-certificate.sh --once           the same, once
#   publish-certificate.sh --publish DIR [--force]
#                                           validate and publish DIR/fullchain.pem and
#                                           DIR/privkey.pem (an operator-supplied pair);
#                                           --force accepts one expiring before the active
#   publish-certificate.sh --rollback [ID]  re-activate the previous generation (or ID)
#                                           after validating it again; the pair left
#                                           is held (see held/ below)
#   publish-certificate.sh --status         the active generation, its serial, SHA-256
#                                           fingerprint, expiry and the kept generations
#
# Runs in the grpc-certificate-publisher service (the gateway's pinned Envoy image,
# for openssl and flock), separate from the ACME client, which only issues and hands a
# candidate to $certs/inbox/. Layout of the certificate volume:
#
#   generations/<id>/fullchain.pem, privkey.pem   immutable, one per published pair;
#                                                 <id> is <sequence>-<UTC time>-<sha256>
#   current -> generations/<id>                   the one atomic switch (rename(2))
#   fullchain.pem -> current/fullchain.pem        the paths Envoy's SDS secret names;
#   privkey.pem   -> current/privkey.pem          stable symlinks, never replaced
#   inbox/<id>/                                   candidates (root only, never live)
#   held/<sha256 of chain + key>                  pairs an operator moved away from
#                                                 (--rollback, --publish): never
#                                                 handed off or published again
#                                                 automatically
#
# Envoy watches $certs (`watched_directory`) and reloads the pair on a move into it.
# The only move a publication makes there is the rename of `current`, so Envoy reads
# the certificate and the key through one generation: it can never see the key of
# one pair with the certificate of another (the KEY_VALUES_MISMATCH of R3). Nothing is
# made live before it is validated, a failure or a process killed at any step leaves
# the active pair serving, and repeated or concurrent runs are serialized by a lock
# and are no-ops for a pair that is already active.
#
#   NEST_GRPC_PUBLIC_HOST        name the certificate must be valid for
#   NEST_GRPC_CERT_DIR           the certificate volume (/certs)
#   NEST_GRPC_GATEWAY_GID        group that may read the key (101, the Envoy image)
#   NEST_GRPC_CERT_TRUST         `chain` (default): the leaf must verify against the
#                                intermediates sent with it; or a CA bundle file the
#                                chain must verify to (production: the system roots)
#   NEST_GRPC_CERT_MIN_VALIDITY  seconds the leaf must still be valid (3600)
#   NEST_GRPC_KEEP_GENERATIONS   generations kept for rollback, active included (3)
#   NEST_GRPC_PUBLISH_INTERVAL   seconds between inbox checks with --watch (60)
#
# It never prints a private key and never deletes the volume or a live generation.
set -eu
export LC_ALL=C

log() {
    echo "nest-grpc-publisher: $*" >&2
}

fail() {
    log "$*"
    exit 2
}

host=${NEST_GRPC_PUBLIC_HOST:-grpc.nest.cerulean.works}
certs=${NEST_GRPC_CERT_DIR:-/certs}
gid=${NEST_GRPC_GATEWAY_GID:-101}
trust=${NEST_GRPC_CERT_TRUST:-chain}
min_validity=${NEST_GRPC_CERT_MIN_VALIDITY:-3600}
keep=${NEST_GRPC_KEEP_GENERATIONS:-3}
interval=${NEST_GRPC_PUBLISH_INTERVAL:-60}
# Test hook only: SIGKILL the run's process group when it reaches this step, to prove
# that a publication killed there leaves a consistent active pair. Unset in Compose.
fault=${NEST_GRPC_PUBLISH_FAULT:-}

[ "$host" = localhost ] \
    || echo "$host" | grep -Eqx '[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+' \
    || fail "NEST_GRPC_PUBLIC_HOST must be a DNS name, got '$host'"
case "$certs" in
    /*) ;;
    *) fail "NEST_GRPC_CERT_DIR must be an absolute path" ;;
esac
for number in "$gid" "$min_validity" "$keep" "$interval"; do
    echo "$number" | grep -Eqx '[0-9]{1,10}' || fail "expected a number, got '$number'"
done
[ "$keep" -ge 2 ] || fail "NEST_GRPC_KEEP_GENERATIONS must keep at least 2 (active and previous)"
[ "$trust" = chain ] || [ -r "$trust" ] || fail "NEST_GRPC_CERT_TRUST must be 'chain' or a readable CA bundle"
for tool in openssl flock sha256sum date; do
    command -v "$tool" >/dev/null 2>&1 || fail "$tool is missing"
done

generations="$certs/generations"
inbox="$certs/inbox"
held="$certs/held"

checkpoint() {
    if [ -n "$fault" ] && [ "$fault" = "$1" ]; then
        log "test fault: killed at $1"
        kill -9 0
    fi
}

# The lock serializes every writer of the layout: concurrent runs, a --watch loop and
# an operator's --publish or --rollback. A run that dies releases it with its process.
lock() {
    mkdir -p "$certs"
    exec 9>>"$certs/.publish.lock"
    flock -w "${NEST_GRPC_LOCK_TIMEOUT:-300}" 9 || fail "another publication holds $certs/.publish.lock"
}

# Removes what a killed run can leave behind. None of it is ever live.
clean_partial() {
    rm -rf "$generations"/.tmp.* "$certs"/.current.new "$certs"/.fullchain.pem.new \
        "$certs"/.privkey.pem.new "$certs"/.fullchain.pem.link "$certs"/.privkey.pem.link
}

first_certificate() {
    awk '/-----BEGIN CERTIFICATE-----/ { n++ } n == 1 { print } /-----END CERTIFICATE-----/ && n == 1 { exit }' "$1"
}

other_certificates() {
    awk '/-----BEGIN CERTIFICATE-----/ { n++ } n > 1 { print }' "$1"
}

# validate DIR [pair-only] (always in a command substitution): status 0 valid, 1
# invalid, 2 could not check. Checks DIR/fullchain.pem and DIR/privkey.pem. Prints
# nothing on success; the reason on failure. `pair-only` checks just that both parse
# and belong together (for an existing live pair being adopted as it is).
validate() {
    dir=$1
    mode=${2:-full}
    chain="$dir/fullchain.pem"
    key="$dir/privkey.pem"
    [ -f "$chain" ] && [ -s "$chain" ] || { echo "no certificate chain"; return 1; }
    [ -f "$key" ] && [ -s "$key" ] || { echo "no private key"; return 1; }
    if grep -q 'PRIVATE KEY' "$chain"; then
        echo "the certificate file contains a private key"
        return 1
    fi
    [ "$(grep -c -- '-----BEGIN .*PRIVATE KEY-----' "$key" || true)" = 1 ] \
        || { echo "the key file must hold exactly one PEM private key"; return 1; }
    count=$(grep -c -- '-----BEGIN CERTIFICATE-----' "$chain" || true)
    [ "$count" -ge 1 ] || { echo "the certificate file holds no certificate"; return 1; }
    # Scratch files go to their own directory, never into a generation.
    # Status 2: the publisher could not check (not a verdict on the pair).
    scratch=$(mktemp -d "$generations/.tmp.XXXXXX") || { echo "cannot create a scratch directory"; return 2; }
    trap 'rm -rf "$scratch"' EXIT
    leaf="$scratch/leaf.pem"
    first_certificate "$chain" > "$leaf"
    openssl x509 -in "$leaf" -noout 2>/dev/null || { echo "the certificate does not parse"; return 1; }
    openssl pkey -in "$key" -passin pass: -noout 2>/dev/null \
        || { echo "the private key does not parse (or is encrypted)"; return 1; }
    cert_pub=$(openssl x509 -in "$leaf" -noout -pubkey 2>/dev/null | openssl pkey -pubin -outform DER 2>/dev/null | sha256sum | cut -d' ' -f1)
    key_pub=$(openssl pkey -in "$key" -passin pass: -pubout -outform DER 2>/dev/null | sha256sum | cut -d' ' -f1)
    empty=$(printf '' | sha256sum | cut -d' ' -f1)
    if [ "$cert_pub" = "$empty" ] || [ "$cert_pub" != "$key_pub" ]; then
        echo "the private key does not match the certificate"
        return 1
    fi
    [ "$mode" = pair-only ] && return 0
    case $(openssl x509 -in "$leaf" -noout -checkhost "$host" 2>/dev/null) in
        *"does match certificate"*) ;;
        *) echo "the certificate is not valid for $host"; return 1 ;;
    esac
    openssl x509 -in "$leaf" -noout -checkend "$min_validity" >/dev/null 2>&1 \
        || { echo "the certificate expires within $min_validity s (or has expired)"; return 1; }
    rest="$scratch/chain.pem"
    other_certificates "$chain" > "$rest"
    if [ "$trust" = chain ]; then
        # The leaf must be signed by the intermediates sent with it, for TLS servers,
        # and be within its validity period. A lone certificate must be self-issued.
        if [ -s "$rest" ]; then
            anchors=$rest
        else
            anchors=$leaf
        fi
        openssl verify -partial_chain -purpose sslserver -CAfile "$anchors" "$leaf" >/dev/null 2>&1 \
            || { echo "the certificate does not verify against the chain sent with it"; return 1; }
    else
        set -- -purpose sslserver -CAfile "$trust"
        [ -s "$rest" ] && set -- "$@" -untrusted "$rest"
        openssl verify "$@" "$leaf" >/dev/null 2>&1 \
            || { echo "the certificate does not verify to $trust"; return 1; }
    fi
    return 0
}

fingerprint() {
    first_certificate "$1/fullchain.pem" | openssl x509 -noout -fingerprint -sha256 2>/dev/null | sed 's/.*=//; s/://g'
}

serial() {
    first_certificate "$1/fullchain.pem" | openssl x509 -noout -serial 2>/dev/null | sed 's/.*=//'
}

not_after() {
    end=$(first_certificate "$1/fullchain.pem" | openssl x509 -noout -enddate 2>/dev/null | sed 's/.*=//')
    date -u -d "$end" +%s
}

describe() {
    echo "serial $(serial "$1"), sha256 $(fingerprint "$1"), expires $(first_certificate "$1/fullchain.pem" | openssl x509 -noout -enddate | sed 's/.*=//')"
}

active_id() {
    target=$(readlink "$certs/current" 2>/dev/null) || return 1
    case "$target" in
        generations/*) ;;
        *) return 1 ;;
    esac
    id=${target#generations/}
    [ -d "$generations/$id" ] || return 1
    echo "$id"
}

# The pair Envoy reads: both names are symlinks through `current`.
links_in_place() {
    [ "$(readlink "$certs/fullchain.pem" 2>/dev/null)" = current/fullchain.pem ] \
        && [ "$(readlink "$certs/privkey.pem" 2>/dev/null)" = current/privkey.pem ]
}

# The commit point: one rename of the `current` symlink.
switch_to() {
    rm -f "$certs/.current.new"
    ln -s "generations/$1" "$certs/.current.new" || fail "cannot create the new current link"
    checkpoint before-switch
    mv -T "$certs/.current.new" "$certs/current" || fail "cannot switch current to $1"
    checkpoint after-switch
}

# Points fullchain.pem and privkey.pem at current/ when they are not already. Called
# only when `current` holds the same pair those names serve now (adoption below), or
# when they serve nothing, so no mixed pair is visible between the two renames.
place_links() {
    for name in privkey.pem fullchain.pem; do
        [ "$(readlink "$certs/$name" 2>/dev/null)" = "current/$name" ] && continue
        rm -f "$certs/.$name.link"
        ln -s "current/$name" "$certs/.$name.link" || fail "cannot create the $name link"
        mv -T "$certs/.$name.link" "$certs/$name" || fail "cannot place the $name link"
        checkpoint "after-link-$name"
    done
}

# install_generation SRC: copies SRC's pair into a new immutable generation and prints
# its id. Files are written under a temporary name, synced, then renamed.
install_generation() {
    src=$1
    suffix=$2
    tmp=$(mktemp -d "$generations/.tmp.XXXXXX") || exit 1
    # The key is never readable by others, even for an instant.
    (umask 077 && cp "$src/privkey.pem" "$tmp/privkey.pem") || exit 1
    cp "$src/fullchain.pem" "$tmp/fullchain.pem" || exit 1
    chgrp "$gid" "$tmp/fullchain.pem" "$tmp/privkey.pem" "$tmp" || exit 1
    chmod 0644 "$tmp/fullchain.pem" && chmod 0640 "$tmp/privkey.pem" && chmod 0750 "$tmp" || exit 1
    checkpoint generation-written
    sync || exit 1
    # A zero-padded sequence first, so name order is publication order (rollback
    # and pruning rely on it), then the time and the certificate's fingerprint.
    # shellcheck disable=SC2012
    last=$(ls -1 "$generations" | grep -E '^[0-9]{6}-' | sort | tail -n 1 | cut -c1-6 | sed 's/^0*//')
    id="$(printf '%06d' $((${last:-0} + 1)))-$(date -u +%Y%m%dT%H%M%SZ)-$(fingerprint "$tmp" | cut -c1-12 | tr 'A-F' 'a-f')$suffix"
    [ ! -e "$generations/$id" ] || exit 1
    mv -T "$tmp" "$generations/$id" || exit 1
    checkpoint generation-installed
    echo "$id"
}

prepare_layout() {
    umask 027
    mkdir -p "$generations" "$inbox" "$held"
    chmod 0755 "$certs" "$generations"
    chmod 0700 "$inbox" "$held"
}

# Adopts a volume written by the earlier renew-certificate.sh, whose fullchain.pem and
# privkey.pem are regular files (or a volume that was rolled back to it): the live
# pair becomes a generation and the names become symlinks to the same bytes. A live
# pair that does not parse or match is left as it is until a valid pair replaces it.
adopt_legacy() {
    links_in_place && active_id >/dev/null && return 0
    if [ -f "$certs/fullchain.pem" ] && [ ! -L "$certs/fullchain.pem" ] \
        && [ -f "$certs/privkey.pem" ] && [ ! -L "$certs/privkey.pem" ]; then
        tmp=$(mktemp -d "$generations/.tmp.XXXXXX")
        cp "$certs/fullchain.pem" "$tmp/fullchain.pem"
        cp "$certs/privkey.pem" "$tmp/privkey.pem"
        if reason=$(validate "$tmp" pair-only); then
            # The copies must still be what the names serve, or a writer changed them.
            if cmp -s "$tmp/fullchain.pem" "$certs/fullchain.pem" && cmp -s "$tmp/privkey.pem" "$certs/privkey.pem"; then
                id=$(install_generation "$tmp" -adopted) || fail "cannot write the adopted generation"
                rm -rf "$tmp"
                switch_to "$id"
                place_links
                log "adopted the existing pair as generation $id ($(describe "$generations/$id"))"
                return 0
            fi
            reason="the live pair changed while it was read"
        fi
        rm -rf "$tmp"
        log "left the existing live pair as it is: $reason"
        return 0
    fi
    # A run killed between placing the two links: finish what it started. (Names that
    # are regular files but not a valid pair were handled, and kept, above.)
    if active_id >/dev/null; then
        for name in fullchain.pem privkey.pem; do
            if [ -e "$certs/$name" ] && [ ! -L "$certs/$name" ]; then
                return 0
            fi
        done
        place_links
    fi
}

# The digest that names a pair in held/: SHA-256 of the chain bytes followed by the
# key bytes, as renew-certificate.sh computes it for lego's pair.
pair_digest() {
    cat "$1/fullchain.pem" "$1/privkey.pem" | sha256sum | cut -d' ' -f1
}

# hold GENERATION REASON: an operator moved away from this pair on purpose. Until it
# is released, renew-certificate.sh does not hand it off and process_inbox drops it,
# so the next renewal check cannot undo a --rollback (lego still holds that pair).
# The record lives on the certificate volume, like everything the hand-off decides
# by; it holds no key material.
hold() {
    digest=$(pair_digest "$generations/$1")
    printf 'held %s: %s; generation %s, %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$2" "$1" \
        "$(describe "$generations/$1")" > "$held/.$digest.tmp" \
        && mv "$held/.$digest.tmp" "$held/$digest" || fail "cannot record the hold on generation $1"
    log "held generation $1: it is not published again automatically until an operator publishes it or a newly issued pair is published"
}

# release DIGEST: the pair is published deliberately, or superseded for good.
release() {
    if [ -e "$held/$1" ]; then
        rm -f "$held/$1"
        log "released the hold on $1"
    fi
}

# publish SRC [force]: the publication transaction. Returns 0 when SRC is active
# afterwards (newly or already), 1 when it was refused as invalid here (which a
# configuration fix may change), 3 when a newer certificate is already active. The
# active pair is unchanged on refusal. An error that is not a verdict on the pair (a
# full or unreadable volume) stops the run with status 2, so the candidate stays.
publish() {
    src=$1
    force=${2:-}
    published_new=
    work=$(mktemp -d "$generations/.tmp.XXXXXX") || fail "cannot create a work directory"
    # Validate a private copy, so the files checked are the files published. A
    # missing file is the candidate's fault; a failed copy of a present one is not.
    for name in fullchain.pem privkey.pem; do
        [ -f "$src/$name" ] || continue
        (umask 077 && cp "$src/$name" "$work/$name") \
            || { rm -rf "$work"; fail "cannot copy the candidate's $name; it is kept"; }
    done
    if reason=$(validate "$work"); then
        :
    else
        rc=$?
        rm -rf "$work"
        [ "$rc" -eq 1 ] || fail "cannot validate the candidate ($reason); it is kept"
        log "refused the candidate, the active pair is unchanged: $reason"
        return 1
    fi
    checkpoint validated
    if current=$(active_id) && links_in_place; then
        # Byte-identical chain and key, not just the same leaf: a corrected chain
        # for the same leaf and key (an adopted pair with an incomplete chain, say)
        # is a new publication.
        if cmp -s "$work/fullchain.pem" "$generations/$current/fullchain.pem" \
            && cmp -s "$work/privkey.pem" "$generations/$current/privkey.pem"; then
            rm -rf "$work"
            log "the candidate is already active (generation $current); nothing to do"
            return 0
        fi
        if [ -z "$force" ] && [ "$(not_after "$work")" -lt "$(not_after "$generations/$current")" ]; then
            rm -rf "$work"
            log "refused the candidate: it expires before the active certificate (generation $current); use --rollback to go back"
            return 3
        fi
    fi
    id=$(install_generation "$work" "") || fail "cannot write the new generation"
    rm -rf "$work"
    previous=$(active_id || true)
    switch_to "$id"
    links_in_place || place_links
    published_new=$id
    log "published generation $id ($(describe "$generations/$id"))${previous:+, previous $previous}"
    prune
    return 0
}

# Keeps the newest $keep generations, and never the active one.
prune() {
    active=$(active_id || true)
    # shellcheck disable=SC2012
    ls -1 "$generations" | grep -v '^\.' | sort -r | awk -v keep="$keep" 'NR > keep' | while read -r old; do
        [ "$old" = "$active" ] && continue
        rm -rf "${generations:?}/$old"
        log "removed old generation $old"
    done
}

# Candidates in hand-off order. One is removed only when it is settled: published,
# already active, or older than the active certificate (and, once one is published,
# every candidate handed off before it). A candidate refused as invalid stays and is
# retried on every pass, so a refusal caused by configuration (the trust bundle, the
# public name) or by the volume is published once that is fixed, without a new
# hand-off: the ACME client hands each pair off once. `.tmp.*` entries belong to the
# ACME client's hand-off in progress and are never touched here.
process_inbox() {
    # shellcheck disable=SC2012
    for candidate in $(ls -1 "$inbox" | grep -v '^\.' | sort); do
        [ -d "$inbox/$candidate" ] || continue
        log "checking candidate $candidate"
        if [ -f "$inbox/$candidate/fullchain.pem" ] && [ -f "$inbox/$candidate/privkey.pem" ] \
            && [ -e "$held/$(pair_digest "$inbox/$candidate")" ]; then
            log "dropped candidate $candidate: an operator moved away from this pair ($(cat "$held/$(pair_digest "$inbox/$candidate")"))"
            rm -rf "${inbox:?}/$candidate"
            continue
        fi
        if publish "$inbox/$candidate"; then
            rc=0
        else
            rc=$?
        fi
        checkpoint candidate-processed
        case $rc in
            0)
                # A newly issued pair is live: every hold names an older pair,
                # which the age check refuses from now on anyway.
                if [ -n "$published_new" ]; then
                    for record in "$held"/*; do
                        [ -f "$record" ] && release "${record##*/}"
                    done
                fi
                # shellcheck disable=SC2012
                for older in $(ls -1 "$inbox" | grep -v '^\.' | sort); do
                    [ "$older" = "$candidate" ] && break
                    rm -rf "${inbox:?}/$older"
                    log "removed candidate $older, handed off before $candidate"
                done
                rm -rf "${inbox:?}/$candidate"
                ;;
            3) rm -rf "${inbox:?}/$candidate" ;;
            *) log "kept candidate $candidate; it is retried every pass until it is published or superseded" ;;
        esac
    done
}

rollback() {
    target=${1:-}
    current=$(active_id) || fail "no active generation to roll back from"
    if [ -z "$target" ]; then
        # shellcheck disable=SC2012
        target=$(ls -1 "$generations" | grep -v '^\.' | sort -r | awk -v cur="$current" 'found { print; exit } $0 == cur { found = 1 }')
        [ -n "$target" ] || fail "no generation older than $current is kept"
    fi
    echo "$target" | grep -Eqx '[A-Za-z0-9._-]+' || fail "unknown generation '$target'"
    [ -d "$generations/$target" ] || fail "unknown generation '$target'"
    [ "$target" != "$current" ] || fail "generation $target is already active"
    # Validated again, except for the age check: going back is the point.
    reason=$(validate "$generations/$target") || fail "refused to roll back to $target: $reason"
    hold "$current" "rolled back to $target"
    release "$(pair_digest "$generations/$target")"
    switch_to "$target"
    links_in_place || place_links
    log "rolled back from generation $current to $target ($(describe "$generations/$target"))"
}

status() {
    if id=$(active_id); then
        echo "active generation: $id"
        echo "active certificate: $(describe "$generations/$id")"
    else
        echo "active generation: none"
    fi
    if links_in_place; then
        echo "live names: symlinks through current/"
    else
        echo "live names: not yet adopted (regular files or missing)"
    fi
    # shellcheck disable=SC2012
    echo "kept generations: $(ls -1 "$generations" 2>/dev/null | grep -v '^\.' | sort -r | tr '\n' ' ')"
    # shellcheck disable=SC2012
    echo "pending candidates: $(ls -1 "$inbox" 2>/dev/null | grep -v '^\.' | wc -l)"
    for record in "$held"/*; do
        [ -f "$record" ] && echo "hold ${record##*/}: $(cat "$record")"
    done
    return 0
}

command=${1:-}
case "$command" in
    --watch | --once)
        while :; do
            lock
            prepare_layout
            clean_partial
            adopt_legacy
            process_inbox
            flock -u 9
            [ "$command" = --watch ] || exit 0
            sleep "$interval"
        done
        ;;
    --publish)
        [ -n "${2:-}" ] && [ -d "$2" ] || fail "--publish needs a directory holding fullchain.pem and privkey.pem"
        lock
        prepare_layout
        clean_partial
        adopt_legacy
        case "${3:-}" in
            "" | --force) ;;
            *) fail "--publish DIR takes only --force after it" ;;
        esac
        before=$(active_id || true)
        publish "$2" "${3:-}" || exit 1  # 1 or 3: refused
        # An operator's choice: the replaced pair is held (so the next renewal check
        # cannot bring it back), and the published one is released if it was held.
        if [ -n "$published_new" ]; then
            [ -z "$before" ] || hold "$before" "replaced by an operator --publish of $published_new"
        fi
        if current=$(active_id); then
            release "$(pair_digest "$generations/$current")"
        fi
        ;;
    --rollback)
        lock
        prepare_layout
        clean_partial
        rollback "${2:-}"
        ;;
    --status)
        status
        ;;
    *)
        fail "usage: publish-certificate.sh --watch | --once | --publish DIR | --rollback [ID] | --status"
        ;;
esac
