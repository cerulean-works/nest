#!/bin/sh
# The local-db PostgreSQL's internal CA and server certificate (#432,
# docs/source/database-tls.md). Run by the postgres-tls service of compose.dokploy.yaml
# on the PostgreSQL image (for openssl and the postgres user), without a network.
#
#   nest-postgres-tls watch       keep the certificate current (the service's command)
#   nest-postgres-tls ensure      one pass of watch
#   nest-postgres-tls check       exit 0 when a usable certificate is in place (healthcheck)
#   nest-postgres-tls status      non-secret facts, one key=value per line (deploy doctor)
#   nest-postgres-tls rotate-ca   a new CA signs from now on; the old one stays trusted
#   nest-postgres-tls retire-ca   stop trusting the previous CA
#
# On first start it creates this deployment's CA (EC P-256, 10 years) and a server
# certificate for `postgres` and NEST_POSTGRES_TLS_HOSTNAME (EC P-256,
# NEST_POSTGRES_TLS_LEAF_LIFETIME, default 90d), and reissues the certificate once
# two thirds of its lifetime have passed. Each certificate is a new generation
# directory; one `current` symlink switches to it atomically, and the postgres
# container reloads the server (SIGHUP) when it sees the switch.
#
# Volumes: the CA directory (CA keys) is mounted only here. The TLS directory is read
# by the server: key 0600 owned by postgres. The trust directory holds only the CA
# certificates the Controller and migrate verify the server with.
# No private key is ever printed.
set -eu
umask 077

ca_dir=${NEST_POSTGRES_TLS_CA_DIR:-/var/lib/nest-postgres-tls-ca}
tls_dir=${NEST_POSTGRES_TLS_DIR:-/var/lib/nest-postgres-tls}
trust_dir=${NEST_POSTGRES_TLS_TRUST_DIR:-/var/lib/nest-database-ca}
owner=${NEST_POSTGRES_TLS_OWNER:-postgres}
ca_days=3650

log() { echo "nest-postgres-tls: $*" >&2; }
die() {
    log "$*"
    exit 64
}

# 90d, 12h, 30m, 600s or 600 -> seconds
seconds() {
    case $1 in
    *[0-9]d) n=${1%d} unit=86400 ;;
    *[0-9]h) n=${1%h} unit=3600 ;;
    *[0-9]m) n=${1%m} unit=60 ;;
    *[0-9]s) n=${1%s} unit=1 ;;
    *) n=$1 unit=1 ;;
    esac
    case $n in '' | *[!0-9]*) return 1 ;; esac
    echo $((n * unit))
}

lifetime=$(seconds "${NEST_POSTGRES_TLS_LEAF_LIFETIME:-90d}") ||
    die "NEST_POSTGRES_TLS_LEAF_LIFETIME must be a duration such as 90d, 12h or 600s"
if [ "$lifetime" -lt 60 ] || [ "$lifetime" -gt $((397 * 86400)) ]; then
    die "NEST_POSTGRES_TLS_LEAF_LIFETIME must be between 60s and 397d"
fi
# Reissue once two thirds of the lifetime have passed; look at least hourly.
renew_before=$((lifetime / 3))
interval=$((lifetime / 12))
[ "$interval" -le 3600 ] || interval=3600

names=postgres
hostname=${NEST_POSTGRES_TLS_HOSTNAME:-}
if [ -n "$hostname" ] && [ "$hostname" != postgres ]; then
    case $hostname in
    *[!a-z0-9-]* | -* | *-) die "NEST_POSTGRES_TLS_HOSTNAME must be one lowercase DNS label" ;;
    esac
    names="postgres $hostname"
fi
override=false
[ "${NEST_POSTGRES_TLS_OVERRIDE:-}" = "" ] || override=true

active=$ca_dir/active
previous=$ca_dir/previous
next=$ca_dir/next

quiet() { # run openssl, showing its error output only on failure
    err=$(mktemp)
    if ! "$@" 2>"$err"; then
        cat "$err" >&2
        rm -f "$err"
        return 1
    fi
    rm -f "$err"
}

# Each CA is a directory ca-<time>-<id> that is complete before it gets its name and is
# never rewritten (rotation only deletes its key). The symlinks active, previous and
# next name them, and each changes with one atomic rename, so an interrupted command
# never leaves the deployment without its CA.
new_ca() { # sets made=ca-...
    tmp=$(mktemp -d "$ca_dir/.new-ca.XXXXXX")
    quiet openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$tmp/ca.key"
    quiet openssl req -x509 -new -key "$tmp/ca.key" -days "$ca_days" -sha256 \
        -subj "/CN=Nest database CA ${hostname:-postgres} $(date -u +%Y%m%dT%H%M%SZ)" \
        -addext basicConstraints=critical,CA:TRUE,pathlen:0 \
        -addext keyUsage=critical,keyCertSign,cRLSign \
        -out "$tmp/ca.crt"
    chmod 0600 "$tmp/ca.key"
    chmod 0644 "$tmp/ca.crt"
    chmod 0700 "$tmp"
    made=ca-$(date -u +%Y%m%dT%H%M%SZ)-${tmp##*.}
    mv "$tmp" "$ca_dir/$made"
}

link() { # name target: point the symlink name at target atomically
    ln -s "$2" "$ca_dir/.link.$$"
    mv -T "$ca_dir/.link.$$" "$ca_dir/$1"
}

target() { readlink "$ca_dir/$1" 2>/dev/null || true; }

utc() { date -u -d "@$1" +%y%m%d%H%M%SZ; }

issue_leaf() {
    work=$(mktemp -d)
    new=$(mktemp -d "$tls_dir/.gen-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
    chmod 0750 "$new"
    gen=${new##*/.}
    set -- $names
    san=$(printf 'DNS:%s,' "$@")
    printf '%s\n' "basicConstraints=critical,CA:FALSE" "keyUsage=critical,digitalSignature" \
        "extendedKeyUsage=serverAuth" "subjectAltName=${san%,}" \
        "subjectKeyIdentifier=hash" "authorityKeyIdentifier=keyid" >"$work/ext"
    : >"$work/index.txt"
    printf '%s\n' "[ca]" "default_ca = issuer" "[issuer]" "database = $work/index.txt" \
        "new_certs_dir = $work" "certificate = $active/ca.crt" "private_key = $active/ca.key" \
        "default_md = sha256" "policy = names" "rand_serial = yes" "unique_subject = no" \
        "copy_extensions = none" "[names]" "commonName = supplied" >"$work/ca.cnf"
    quiet openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$new/server.key"
    quiet openssl req -new -key "$new/server.key" -subj "/CN=$1" -out "$work/server.csr"
    now=$(date -u +%s)
    end=$((now + lifetime))
    # Never past the CA's own expiry (the doctor warns well before it; rotate-ca).
    ca_end=$(date -u -d "$(openssl x509 -noout -enddate -in "$active/ca.crt" | cut -d= -f2)" +%s)
    if [ "$end" -gt "$ca_end" ]; then
        end=$ca_end
        log "warning: the CA expires before a full certificate lifetime; run rotate-ca"
    fi
    # Five minutes of clock skew allowance before; the lifetime (or the CA's end) after.
    quiet openssl ca -batch -notext -config "$work/ca.cnf" -extfile "$work/ext" \
        -startdate "$(utc $((now - 300)))" -enddate "$(utc "$end")" \
        -in "$work/server.csr" -out "$new/server.crt"
    rm -rf "$work"
    printf '%s\n' "$names" >"$new/names"
    chmod 0644 "$new/server.crt" "$new/names"
    chmod 0600 "$new/server.key"
    chown "$owner:$owner" "$new/server.key"
    chgrp "$owner" "$new"
    mv "$new" "$tls_dir/$gen"
    old=$(readlink "$tls_dir/current" 2>/dev/null || true)
    ln -s "$gen" "$tls_dir/.current.$$"
    mv -T "$tls_dir/.current.$$" "$tls_dir/current"
    # Keep the generation just replaced for a server that has not reloaded yet.
    for dir in "$tls_dir"/gen-* "$tls_dir"/.gen-*; do
        [ -e "$dir" ] || continue
        case ${dir##*/} in "$gen" | "$old") ;; *) rm -rf "$dir" ;; esac
    done
    log "issued server certificate $gen for $(echo "$names" | tr ' ' ,), valid ${lifetime}s"
}

leaf_problem() { # why the current certificate must be reissued, or nothing
    cur=$tls_dir/current
    [ -s "$cur/server.crt" ] && [ -e "$cur/server.key" ] || {
        echo "no certificate"
        return
    }
    [ "$(cat "$cur/names" 2>/dev/null)" = "$names" ] || {
        echo "server names changed"
        return
    }
    openssl verify -CAfile "$active/ca.crt" "$cur/server.crt" >/dev/null 2>&1 || {
        echo "not signed by the active CA"
        return
    }
    [ "$(stat -c %a:%U "$cur/server.key")" = "600:$owner" ] || {
        echo "key mode or owner changed"
        return
    }
    openssl x509 -noout -checkend "$renew_before" -in "$cur/server.crt" >/dev/null || {
        echo "two thirds of its lifetime passed"
        return
    }
}

write_trust() {
    if [ "$override" = true ]; then
        # NEST_POSTGRES_TLS_CERT/_KEY are set: the server presents the operator's
        # certificate, so the clients must not be pointed at this CA.
        rm -f "$trust_dir/ca.crt"
        return
    fi
    tmp="$trust_dir/.ca.crt.$$"
    cat "$active/ca.crt" >"$tmp"
    [ ! -f "$previous/ca.crt" ] || [ "$(target previous)" = "$(target active)" ] ||
        cat "$previous/ca.crt" >>"$tmp"
    # A CA staged by rotate-ca is trusted before it can sign anything.
    [ ! -f "$next/ca.crt" ] || [ "$(target next)" = "$(target active)" ] || cat "$next/ca.crt" >>"$tmp"
    chmod 0644 "$tmp"
    if cmp -s "$tmp" "$trust_dir/ca.crt"; then
        rm -f "$tmp"
    else
        mv "$tmp" "$trust_dir/ca.crt"
    fi
}

prepare() {
    exec 9>"$ca_dir/.lock"
    flock 9
    # Everything below runs under the lock, so it cannot touch another command's
    # work in progress: only what an interrupted command left behind is removed.
    chmod 0700 "$ca_dir"
    chown "root:$owner" "$tls_dir"
    chmod 0750 "$tls_dir"
    chmod 0755 "$trust_dir"
    rm -rf "$ca_dir"/.new-ca.* "$ca_dir"/.link.* "$tls_dir"/.current.* "$trust_dir"/.ca.crt.*
    # A CA directory no symlink names was never trusted (an interrupted rotate-ca
    # before it staged it); a retired one is no longer trusted.
    for dir in "$ca_dir"/ca-*; do
        [ -d "$dir" ] || continue
        case ${dir##*/} in "$(target active)" | "$(target previous)" | "$(target next)") ;; *) rm -rf "$dir" ;; esac
    done
}

ensure() {
    if [ ! -f "$active/ca.crt" ]; then
        if [ -e "$active" ] || [ -L "$active" ] || [ -e "$previous" ] || [ -e "$next" ]; then
            die "the CA volume has no usable active CA; see Rotate the CA in database-tls.md"
        fi
        new_ca
        link active "$made"
        log "created this deployment's database CA"
    fi
    [ ! -e "$next" ] || [ "$(target next)" = "$(target active)" ] ||
        log "warning: an interrupted rotate-ca; run rotate-ca again to finish it"
    # The clients trust the active CA before the server can present a leaf from it
    # (after rotate-ca, the reload could otherwise come first).
    write_trust
    problem=$(leaf_problem)
    if [ -n "$problem" ]; then
        log "reissuing the server certificate: $problem"
        issue_leaf
    fi
}

# rotate-ca, resumable: rerun after an interruption, it finishes with the staged CA.
rotate_ca() {
    [ -f "$active/ca.crt" ] || die "no CA yet; start the postgres-tls service first"
    if [ -e "$next" ]; then
        [ -f "$next/ca.crt" ] || die "the staged CA is incomplete; see Rotate the CA in database-tls.md"
        log "finishing an interrupted rotate-ca"
    else
        [ ! -f "$previous/ca.crt" ] ||
            die "a previous CA is still trusted; run retire-ca first, once the last rotation is verified"
        new_ca
        link next "$made"
    fi
    write_trust # the staged CA is trusted from here on
    if [ "$(target active)" != "$(target next)" ]; then
        [ -e "$previous" ] || link previous "$(target active)"
        link active "$(target next)"
    fi
    rm -f "$previous/ca.key"
    rm -f "$next"
    log "the new CA signs from now on; the previous CA stays trusted until retire-ca"
    ensure
}

field() { openssl x509 -noout "$@" 2>/dev/null; }

status() {
    cur=$tls_dir/current
    echo "mode=$([ "$override" = true ] && echo override || echo internal)"
    echo "tls_dir=$(stat -c %a:%U:%G "$tls_dir")"
    echo "ca_dir=$(stat -c %a:%U "$ca_dir")"
    [ ! -f "$active/ca.key" ] || echo "ca_key=$(stat -c %a:%U "$active/ca.key")"
    [ ! -f "$trust_dir/ca.crt" ] || echo "trust=$(stat -c %a:%U "$trust_dir/ca.crt")"
    [ ! -f "$trust_dir/ca.crt" ] || echo "trust_cas=$(grep -c 'BEGIN CERTIFICATE' "$trust_dir/ca.crt")"
    if [ -f "$active/ca.crt" ]; then
        ca_end=$(date -u -d "$(field -enddate -in "$active/ca.crt" | cut -d= -f2)" +%s)
        echo "ca_not_after=$ca_end"
        echo "ca_seconds_left=$((ca_end - $(date -u +%s)))"
        echo "ca_fingerprint=$(field -fingerprint -sha256 -in "$active/ca.crt" | cut -d= -f2)"
    fi
    echo "previous_ca=$([ -f "$previous/ca.crt" ] && echo yes || echo no)"
    [ ! -e "$next" ] || [ "$(target next)" = "$(target active)" ] || echo "rotation=interrupted"
    [ -s "$cur/server.crt" ] || return 0
    end=$(date -u -d "$(field -enddate -in "$cur/server.crt" | cut -d= -f2)" +%s)
    echo "generation=$(readlink "$cur")"
    echo "names=$(echo "$names" | tr ' ' ,)"
    echo "leaf_san=$(field -ext subjectAltName -in "$cur/server.crt" | sed -n 's/^ *//; s/DNS://g; s/, /,/g; 2p')"
    echo "leaf_not_after=$end"
    echo "leaf_seconds_left=$((end - $(date -u +%s)))"
    echo "leaf_lifetime=$lifetime"
    echo "leaf_fingerprint=$(field -fingerprint -sha256 -in "$cur/server.crt" | cut -d= -f2)"
    echo "leaf_key=$(stat -c %a:%U "$cur/server.key")"
    echo "leaf_verifies=$(openssl verify -CAfile "$active/ca.crt" "$cur/server.crt" >/dev/null 2>&1 && echo yes || echo no)"
}

command=${1:-watch}
case $command in
watch)
    trap 'exit 0' TERM INT
    prepare
    ensure
    flock -u 9
    while :; do
        sleep "$interval" &
        wait $! || true
        flock 9
        ensure
        flock -u 9
    done
    ;;
ensure)
    prepare
    ensure
    ;;
check)
    cur=$tls_dir/current
    [ -f "$active/ca.crt" ] && [ -s "$cur/server.crt" ]
    [ "$(stat -c %a:%U "$cur/server.key")" = "600:$owner" ]
    openssl verify -CAfile "$active/ca.crt" "$cur/server.crt" >/dev/null 2>&1
    openssl x509 -noout -checkend 0 -in "$cur/server.crt" >/dev/null
    [ "$override" = true ] || [ -s "$trust_dir/ca.crt" ]
    ;;
status)
    status
    ;;
rotate-ca)
    prepare
    rotate_ca
    ;;
retire-ca)
    prepare
    [ ! -e "$next" ] || die "an interrupted rotate-ca; run rotate-ca again to finish it"
    [ -f "$previous/ca.crt" ] || die "no previous CA to retire"
    openssl verify -CAfile "$active/ca.crt" "$tls_dir/current/server.crt" >/dev/null 2>&1 ||
        die "the current server certificate is not from the active CA; run ensure first"
    old=$(target previous)
    rm -f "$previous"
    write_trust
    case $old in ca-*) rm -rf "${ca_dir:?}/$old" ;; esac
    log "the previous CA is no longer trusted"
    ;;
*)
    die "unknown command $command (watch, ensure, check, status, rotate-ca, retire-ca)"
    ;;
esac
