# One step of a Platform's wheel store on its login node (#435). `wheel_store.py` sends
# this file over standard input, followed by the step's values as assignments and, on
# the last line, `main`. So a script cut off on the way runs nothing: every line before
# the last only defines something.
#
# A step prints one line, `nest-wheel-store <nonce> <reason> [key=value ...]`, and exits
# with that reason's status. Nothing a tool prints is passed on.
#
# Needs bash 4.2, curl, util-linux flock, and GNU coreutils and findutils.

result() {
    printf '\nnest-wheel-store %s %s\n' "$NONCE" "$*" >&3
    case "$1" in
        ok) exit 0 ;;
        busy) exit 10 ;;
        unsafe) exit 11 ;;
        tool_failed) exit 12 ;;
        missing) exit 13 ;;
        damaged) exit 14 ;;
        too_large) exit 15 ;;
        http_status) exit 16 ;;
        tls) exit 17 ;;
        store_full) exit 18 ;;
        changed) exit 19 ;;
        wrong_size) exit 20 ;;
    esac
    exit 1
}

# Sets KIND, OWNER, MODE, LINKS and SIZE of a path, never following a symlink.
# Fails when there is nothing.
describe() {
    local found
    [[ -e "$1" || -L "$1" ]] || return 1
    if ! found=$(find "$1" -maxdepth 0 -printf '%y %U %m %n %s\n'); then
        [[ -e "$1" || -L "$1" ]] || return 1
        result tool_failed tool=find
    fi
    set -- $found
    (( $# == 5 )) || result tool_failed tool=find
    KIND=$1 OWNER=$2 MODE=$3 LINKS=$4 SIZE=$5
}

# These two check what `describe` found.
require_directory() {
    [[ "$KIND" != l ]] || result unsafe rule=symlink "what=$1"
    [[ "$KIND" == d ]] || result unsafe rule=type "what=$1"
    [[ "$OWNER" == "$EUID" ]] || result unsafe rule=owner "what=$1"
    # A parent's set-group-ID bit is inherited and harmless.
    [[ "$MODE" == 700 || "$MODE" == 2700 ]] || result unsafe rule=mode "what=$1"
}

require_file() {
    [[ "$KIND" != l ]] || result unsafe rule=symlink "what=$1"
    [[ "$KIND" == f ]] || result unsafe rule=type "what=$1"
    [[ "$OWNER" == "$EUID" ]] || result unsafe rule=owner "what=$1"
}

check_directory() {
    if ! describe "$2"; then
        [[ "$OP" == prepare ]] || result missing "what=$1"
        # Another login node may create it at the same time.
        mkdir -m 700 -- "$2"
        describe "$2" || result tool_failed tool=mkdir
    fi
    require_directory "$1"
}

check_store() {
    local real work name
    [[ -d "${STORE%/*}/" ]] || result missing what=parent
    # Every function's container mounts the work directory. Checked before anything is
    # created; either may not exist yet.
    real=$(realpath -m -- "$STORE") || result tool_failed tool=realpath
    work=$(realpath -m -- "$WORK_DIR") || result tool_failed tool=realpath
    [[ "$real" == /* && "$work" == /* ]] || result tool_failed tool=realpath
    if [[ "${real%/}/" == "${work%/}/"* || "${work%/}/" == "${real%/}/"* ]]; then
        result unsafe rule=workdir what=store
    fi
    check_directory store "$STORE"
    real=$(realpath -e -- "$STORE") || result tool_failed tool=realpath
    [[ "$real" == "$STORE" ]] || result unsafe rule=realpath what=store
    for name in wheels partial lists builds; do
        check_directory "$name" "$STORE/$name"
    done
}

# One step at a time. Held until this shell and everything it started have ended, so an
# orphaned curl keeps it too.
take_lock() {
    local lock="$STORE/lock" status=0
    if ! describe "$lock"; then
        : >> "$lock" || result store_full
        describe "$lock" || result tool_failed tool=lock
    fi
    require_file lock
    { exec 9>> "$lock"; } || result tool_failed tool=lock
    flock -n -E 75 9 || status=$?
    (( status != 75 )) || result busy
    (( status == 0 )) || result tool_failed tool=flock
}

remove() {
    rm -f -- "$1" || result tool_failed tool=rm
}

# Sets HASH to a file's SHA-256. Fails when the file is gone.
hash_file() {
    if ! HASH=$(sha256sum < "$1"); then
        [[ -e "$1" ]] || return 1
        result tool_failed tool=sha256sum
    fi
    HASH=${HASH%% *}
    [[ "$HASH" =~ ^[0-9a-f]{64}$ ]] || result tool_failed tool=sha256sum
}

# Gives a checked file its final name, and never replaces a file that has it already:
# then it fails, and the caller checks that file.
place() {
    if ln -T -- "$1" "$2"; then
        remove "$1"
        return 0
    fi
    [[ ! -e "$2" && ! -L "$2" ]] || return 1
    # The filesystem may have no hard links. When a file with that name appeared since,
    # some versions of mv succeed without moving anything and others fail.
    if mv -nT -- "$1" "$2" && [[ ! -e "$1" && -e "$2" ]]; then return 0; fi
    [[ -e "$2" || -L "$2" ]] || result tool_failed tool=mv
    return 1
}

# Which of the run's wheels are there, and the store's size.
prepare() {
    local entries kind owner size name have="" used free wanted
    local -A there=()
    check_store
    entries=$(find "$STORE/wheels" -mindepth 1 -maxdepth 1 -regextype posix-extended \
        -regex '.*/[0-9a-f]{64}' -printf '%y %U %s %f\n') || result tool_failed tool=find
    while read -r kind owner size name; do
        [[ -z "$name" ]] || there[$name]="$kind $owner $size"
    done < <(printf '%s\n' "$entries")
    while read -r name wanted; do
        [[ -n "$name" ]] || continue
        if [[ -z "${there[$name]:-}" ]]; then
            have+=0
            continue
        fi
        read -r KIND OWNER SIZE < <(printf '%s\n' "${there[$name]}")
        require_file wheel
        if [[ "$wanted" == - || "$wanted" == "$SIZE" ]]; then have+=1; else have+=0; fi
    done < <(printf '%s\n' "$WANTED")
    # Counts a file with several links once.
    used=$(du -s -B1 -- "$STORE") || result tool_failed tool=du
    used=${used%%[[:space:]]*}
    free=$(df -B1 --output=avail -- "$STORE") || result tool_failed tool=df
    free=${free##*[[:space:]]}
    [[ "$used" =~ ^[0-9]+$ ]] || result tool_failed tool=du
    [[ "$free" =~ ^[0-9]+$ ]] || result tool_failed tool=df
    result ok "used=$used" "free=$free" "have=${have:--}"
}

# Sets PART to the run's partial file. Its name has TAG, made of the size and URL in the
# run's lock: a run with another size or URL has its own file, and can neither remove
# nor spoil this one.
name_partial() {
    [[ "$SHA" =~ ^[0-9a-f]{64}$ && "$TAG" =~ ^[0-9a-f]{32}$ ]] || result tool_failed tool=bash
    PART="$STORE/partial/$SHA.$TAG.$NODE"
}

# Continues one wheel's partial file for at most SECONDS_LIMIT seconds.
fetch() {
    local final="$STORE/wheels/$SHA" part
    local before=0 after=0 code status=0 limit=$MAX_BYTES
    name_partial
    part=$PART
    [[ "$WANTED_SIZE" == - ]] || limit=$WANTED_SIZE
    check_store
    take_lock
    if describe "$final"; then
        require_file wheel
        if [[ "$WANTED_SIZE" == - || "$SIZE" == "$WANTED_SIZE" ]]; then
            result ok state=present "size=$SIZE" gained=0
        fi
        # The lock's size is wrong, or the file is damaged: `verify` finds out which.
        result ok state=complete "size=$SIZE" gained=0
    fi
    if describe "$part"; then
        require_file partial
        if (( LINKS != 1 || SIZE > limit )); then
            remove "$part"
        elif [[ "$SIZE" == "$WANTED_SIZE" ]]; then
            result ok state=complete "size=$SIZE" gained=0
        else
            before=$SIZE
        fi
    fi

    # The limit on the file's size also ends a transfer whose server announces no size.
    # A redirect is not followed, and --fail doesn't count it as a failure.
    code=$(
        ulimit -f $(( (limit + 1023) / 1024 )) || exit 126
        exec curl -q --silent --fail --globoff --proto =https --tlsv1.2 --max-redirs 0 \
            --connect-timeout 10 --max-time "$SECONDS_LIMIT" --max-filesize "$limit" \
            --continue-at - --output "$part" --write-out '%{http_code}' "$URL"
    ) || status=$?
    [[ "$code" =~ ^[0-9]{3}$ ]] || code=000
    if describe "$part"; then
        require_file partial
        after=$SIZE
    fi
    if [[ "$code" == 416 ]] && (( before > 0 )); then
        # Nothing follows what is there. Without a known size the file was complete, and
        # the slice before this one was cut off; otherwise the server has a shorter one.
        if [[ "$WANTED_SIZE" == - ]] && (( after == before )); then
            result ok state=complete "size=$before" gained=0
        fi
        remove "$part"
        result damaged rule=size
    fi
    # Also when curl was cut off or says that the answer can't continue the file.
    if [[ "$code" != 000 && "$code" != 200 && "$code" != 206 ]]; then
        # Anything written is an error page or a redirect's body.
        (( after == before )) || remove "$part"
        result http_status "code=$code"
    fi
    case "$status" in
        0)
            [[ "$code" != 000 ]] || result tool_failed tool=curl
            if (( after > limit )); then
                remove "$part"
                result too_large
            fi
            if [[ "$WANTED_SIZE" != - ]] && (( after != WANTED_SIZE )); then
                remove "$part"
                result damaged rule=size
            fi
            result ok state=complete "size=$after" gained=$(( after - before ))
            ;;
        23)
            remove "$part"
            result store_full
            ;;
        63 | 153)
            remove "$part"
            result too_large
            ;;
        33 | 36)
            # The server can't continue a file: start again.
            remove "$part"
            result ok state=partial size=0 gained=0 "curl=$status"
            ;;
        35 | 51 | 58 | 59 | 60 | 77 | 83 | 90 | 91) result tls "curl=$status" ;;
        1 | 2 | 3 | 4 | 126 | 127) result tool_failed tool=curl ;;
    esac
    result ok state=partial "size=$after" gained=$(( after > before ? after - before : 0 )) \
        "curl=$status"
}

# Checks a file with a wheel's final name. One with a wrong hash is removed. The size in
# the run's lock never decides that: other runs use the same file. Sets REMOVED to 1 when
# it removed the file.
verify_final() {
    REMOVED=0
    describe "$1" || return 1
    require_file wheel
    hash_file "$1" || return 1
    if [[ "$HASH" != "$SHA" ]]; then
        remove "$1"
        REMOVED=1
        return 1
    fi
    [[ "$WANTED_SIZE" == - || "$SIZE" == "$WANTED_SIZE" ]] || result wrong_size
}

# Checks a complete partial file and gives it its final name. Without a partial file it
# checks the final one, which is how a damaged wheel is found and removed.
verify() {
    local final="$STORE/wheels/$SHA" part size before after
    name_partial
    part=$PART
    check_store
    take_lock
    if verify_final "$final"; then
        size=$SIZE
        remove "$part"
        result ok state=stored "size=$size"
    fi
    if ! describe "$part"; then
        (( ! REMOVED )) || result damaged rule=hash
        result missing what=partial
    fi
    require_file partial
    size=$SIZE
    if (( size > MAX_BYTES )); then
        remove "$part"
        result too_large
    fi
    if [[ "$WANTED_SIZE" != - && "$size" != "$WANTED_SIZE" ]]; then
        remove "$part"
        result damaged rule=size
    fi
    chmod 400 -- "$part" || result tool_failed tool=chmod
    before=$(find "$part" -maxdepth 0 -printf '%i %s %T@ %C@') || result changed
    hash_file "$part" || result changed
    if [[ "$HASH" != "$SHA" ]]; then
        remove "$part"
        result damaged rule=hash
    fi
    after=$(find "$part" -maxdepth 0 -printf '%i %s %T@ %C@') || result changed
    if [[ "$before" != "$after" ]]; then
        remove "$part"
        result changed
    fi
    if ! place "$part" "$final"; then
        # Another login node was first.
        verify_final "$final" || result changed
        remove "$part"
    fi
    result ok state=stored "size=$size"
}

# Writes a run's list of wheels under the list's own hash.
write_list() {
    local final="$STORE/lists/$SHA" new="$STORE/lists/.$SHA.$NODE.$$"
    check_store
    take_lock
    if describe "$final"; then
        require_file list
        if hash_file "$final" && [[ "$HASH" == "$SHA" ]]; then result ok; fi
        remove "$final"
    fi
    if ! printf '%s' "$LIST" > "$new"; then
        remove "$new"
        result store_full
    fi
    hash_file "$new" || result changed
    if [[ "$HASH" != "$SHA" ]]; then
        remove "$new"
        result tool_failed tool=printf
    fi
    if ! place "$new" "$final"; then
        remove "$new"
        hash_file "$final" && [[ "$HASH" == "$SHA" ]] || result changed
    fi
    result ok
}

main() {
    set -uf
    umask 077
    # The whole script has been read. From here on nothing may read or write what SSH
    # connects, but `result`.
    exec 3>&1 > /dev/null 2>&1 < /dev/null
    # Before the lock and the partial files of this node are named.
    NODE=$(uname -n) || result tool_failed tool=uname
    NODE=${NODE//[^A-Za-z0-9-]/_}
    NODE=${NODE:0:64}
    case "$OP" in
        prepare) prepare ;;
        fetch) fetch ;;
        verify) verify ;;
        list) write_list ;;
    esac
    result tool_failed tool=bash
}
