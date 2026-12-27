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

# How often a tool is tried when the file may be gone only for a moment, because another
# login node is checking it.
TRIES=5

# Sets KIND, OWNER, MODE, LINKS and SIZE of a path, never following a symlink.
# Fails when there is nothing.
describe() {
    local found try
    for (( try = 0; try < TRIES; try++ )); do
        [[ -e "$1" || -L "$1" ]] || return 1
        if found=$(find "$1" -maxdepth 0 -printf '%y %U %m %n %s\n'); then break; fi
        found=""
    done
    [[ -n "$found" || -e "$1" || -L "$1" ]] || return 1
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
    check_marker
}

# A store belongs to one Platform of one deployment: only its database knows which files
# are in use. `.nest-store` is a directory, and that Platform's ID is the name of the only
# directory in it. Every step checks that.
#
# No step removes a name: only a person knows which deployment uses the store.
check_marker() {
    local marker="$STORE/.nest-store" names=""
    if describe "$marker"; then
        require_directory marker
        names=$(marker_names) || result tool_failed tool=find
    fi
    if [[ -z "$names" ]]; then
        [[ "$OP" == prepare ]] || result missing what=marker
        claim_store
        # Whoever won it: its name decides, as in every step.
        describe "$marker" || result tool_failed tool=mv
        require_directory marker
        names=$(marker_names) || result tool_failed tool=find
        [[ -n "$names" ]] || result tool_failed tool=mv
    fi
    [[ "$names" == "$PLATFORM/" ]] || result unsafe rule=platform what=marker
    describe "$marker/$PLATFORM" || result missing what=marker
    require_directory marker
}

# Gives the store this Platform's name, unless it has one. The complete marker is made
# under a private name and then renamed. A directory can only be renamed to one that is
# empty or not there, and the filesystem's server decides that, whatever this node's cache
# shows. So of several deployments that start at once, one wins. When another login node of
# this Platform wins, that is just as good.
#
# A `prepare` that was killed leaves its private directory. It is never used again: its age
# would not be that of the claim.
claim_store() {
    local new="$STORE/.nest-store.$NODE.$$.$RANDOM$RANDOM$RANDOM" file
    mkdir -m 700 -- "$new" || result tool_failed tool=mkdir
    if ! mkdir -m 700 -- "$new/$PLATFORM"; then
        rmdir -- "$new"
        result tool_failed tool=mkdir
    fi
    file=$(inode "$new") || result tool_failed tool=find
    if mv -T -- "$new" "$STORE/.nest-store"; then
        # Where a directory can't be renamed, mv makes a new one and copies, which another
        # deployment could do at the same time.
        [[ "$(inode "$STORE/.nest-store")" == "$file" ]] || result tool_failed tool=mv
    else
        rmdir -- "$new/$PLATFORM" "$new"
    fi
}

inode() {
    find "$1" -maxdepth 0 -printf '%D:%i'
}

# Every name in the marker, each with a slash behind it, which no name can contain.
marker_names() {
    find "$STORE/.nest-store" -mindepth 1 -maxdepth 1 -printf '%f/'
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
    local try
    for (( try = 0; try < TRIES; try++ )); do
        if HASH=$(sha256sum < "$1"); then break; fi
        HASH=""
        [[ -e "$1" ]] || return 1
    done
    HASH=${HASH%% *}
    [[ "$HASH" =~ ^[0-9a-f]{64}$ ]] || result tool_failed tool=sha256sum
}

# One file, whatever its name is.
identity() {
    find "$1" -maxdepth 0 -printf '%y %i %s %T@'
}

# Gives a checked file its final name. Returns 0 when the file was seen there, and never
# replaces a file that has the name already: then it returns 1, and the caller checks
# that file.
place() {
    local try file
    file=$(identity "$1") || result tool_failed tool=find
    for (( try = 0; try < TRIES; try++ )); do
        if ln -T -- "$1" "$2"; then
            remove "$1"
            await_file "$2" "$file"
            return
        fi
        [[ ! -e "$2" && ! -L "$2" ]] || return 1
        # The filesystem may have no hard links. When a file with that name appeared since,
        # some versions of mv succeed without moving anything and others fail.
        if mv -nT -- "$1" "$2" && [[ ! -e "$1" && ! -L "$1" ]]; then
            await_file "$2" "$file"
            return
        fi
        [[ ! -e "$2" && ! -L "$2" ]] || return 1
        # Nothing was moved, and the name is free again.
    done
    result tool_failed tool=mv
}

# Returns 0 when the placed file with the identity $2 has the final name $1. Where the
# lock doesn't work across login nodes, another node that found the file before it
# damaged may have taken this one aside to check it (see `check_final`). So this waits
# until the name is back, and returns 1: what has it now must be checked.
#
# WAIT_SECONDS counts from the start of the script, so all the waits of a step share it.
# If the name stays empty, that node was killed, or needs longer for a large file.
await_file() {
    [[ "$(identity "$1")" != "$2" ]] || return 0
    until [[ -e "$1" || -L "$1" ]]; do
        (( SECONDS < WAIT_SECONDS )) || result tool_failed tool=finalname
        sleep 0.2
    done
    return 1
}

# When a name was last added to, removed from or renamed in these directories.
changed_at() {
    find "$@" -maxdepth 0 -printf '%T@ '
}

# Sets FOUND to the type, owner and size of the entries of directory $1 whose whole name
# matches $2.
#
# One look can miss a file that is only renamed meanwhile, and -ignore_readdir_race then
# hides that. So it looks again while names change, and half of the step's time isn't over.
# When they never stop, what any look found counts: a file that was deleted since can still
# be in FOUND. For a wheel that is rare, and the environment build then ends because the
# wheel is missing. The other way round, a run that has everything could be refused.
list_names() {
    local try before after entries kind owner size name
    FOUND=()
    for (( try = 0; try < TRIES; try++ )); do
        before=$(changed_at "$1") || result tool_failed tool=find
        entries=$(find "$1" -ignore_readdir_race -mindepth 1 -maxdepth 1 \
            -regextype posix-extended -regex ".*/$2" -printf '%y %U %s %f\n') ||
            result tool_failed tool=find
        after=$(changed_at "$1") || result tool_failed tool=find
        [[ "$before" != "$after" ]] || FOUND=()
        while read -r kind owner size name; do
            [[ -z "$name" ]] || FOUND[$name]="$kind $owner $size"
        done < <(printf '%s\n' "$entries")
        [[ "$before" != "$after" ]] && (( SECONDS < WAIT_SECONDS )) || return 0
    done
}

# Sets USED to the bytes the store takes on the disk, or to `-` when there was no time to
# find out. A file with several links counts once.
#
# Files come and go meanwhile: build jobs and other login nodes take no lock. A file that
# was deleted is passed over by -ignore_readdir_race; any other error still fails. But a
# look can miss a file that is only renamed, which happens in `wheels`, `partial` and
# `lists`. These are flat, so they are listed again until no name changed meanwhile.
# Everything seen counts, once: too much, never too little. If names changed during the
# only listing there was time for, the size isn't known.
#
# The rest, which is `builds` above all, is slow to walk, and nothing in it is renamed. So
# it is walked once. Half of the step's time is for all of this (WAIT_SECONDS).
measure() {
    local try before after settled=0 count=0 blocks sum=0
    local -a flat=("$STORE/wheels" "$STORE/partial" "$STORE/lists")
    local -A seen=()
    USED=-
    add_sizes "$STORE" -ignore_readdir_race \( -samefile "${flat[0]}" -o \
        -samefile "${flat[1]}" -o -samefile "${flat[2]}" \) -prune -o || return 0
    before=$(changed_at "${flat[@]}") || result tool_failed tool=find
    for (( try = 0; try < TRIES && ! settled; try++ )); do
        add_sizes "${flat[@]}" -ignore_readdir_race || break
        count=$(( count + 1 ))
        after=$(changed_at "${flat[@]}") || result tool_failed tool=find
        [[ "$before" != "$after" ]] || settled=1
        before=$after
    done
    (( settled || count > 1 )) || return 0
    for blocks in "${seen[@]}"; do sum=$(( sum + blocks )); done
    USED=$(( sum * 512 ))
}

# Adds the files that `find "$@"` finds to `seen`, which belongs to `measure`. Fails when
# the time is over first; then what was found until there doesn't count.
add_sizes() {
    local left=$(( WAIT_SECONDS - SECONDS )) lines status=0 inode blocks
    (( left > 0 )) || return 1
    lines=$(timeout -k 5 "$left" find "$@" -printf '%D:%i %b\n') || status=$?
    if (( status == 124 || status == 137 )) && (( SECONDS >= WAIT_SECONDS )); then
        return 1
    fi
    (( status == 0 )) || result tool_failed tool=find
    while read -r inode blocks; do
        [[ "$inode" =~ ^[0-9]+:[0-9]+$ && "$blocks" =~ ^[0-9]+$ ]] ||
            result tool_failed tool=find
        # A file can grow or start again meanwhile: the larger size.
        (( blocks <= ${seen[$inode]:--1} )) || seen[$inode]=$blocks
    done < <(printf '%s\n' "$lines")
}

# Which of the run's wheels are there, how much of each other one, and the store's size.
prepare() {
    local name wanted tag kind owner size have="" parts="" free index=0 count=0 missing=0
    local -A FOUND=() there=()
    check_store
    list_names "$STORE/wheels" '[0-9a-f]{64}'
    # Bash 4.2 calls an empty array unset.
    if (( ${#FOUND[@]} )); then
        for name in "${!FOUND[@]}"; do there[$name]=${FOUND[$name]}; done
    fi
    # This node's partial files. NODE has only letters, digits, - and _.
    list_names "$STORE/partial" "[0-9a-f]{64}\\.[0-9a-f]{32}\\.$NODE"
    while read -r name wanted tag; do
        [[ -n "$name" ]] || continue
        index=$(( index + 1 ))
        if [[ -n "${there[$name]:-}" ]]; then
            read -r KIND OWNER SIZE < <(printf '%s\n' "${there[$name]}")
            require_file wheel
            if [[ "$wanted" == - || "$wanted" == "$SIZE" ]]; then
                have+=1
                continue
            fi
        fi
        have+=0 missing=1
        name="$name.$tag.$NODE"
        # Left out: what `fetch` won't continue. The answer has room for the first 2,000.
        [[ -n "${FOUND[$name]:-}" ]] && (( count < 2000 )) || continue
        read -r kind owner size < <(printf '%s\n' "${FOUND[$name]}")
        [[ "$kind $owner" == "f $EUID" ]] && (( size > 0 )) || continue
        [[ "$wanted" == - ]] || (( size <= wanted )) || continue
        parts+="${parts:+-}$(( index - 1 ))_$size"
        count=$(( count + 1 ))
    done < <(printf '%s\n' "$WANTED")
    # Nothing is added to a store that has everything, so its size doesn't matter.
    USED=-
    (( ! missing )) || measure
    free=$(df -B1 --output=avail -- "$STORE") || result tool_failed tool=df
    free=${free##*[[:space:]]}
    [[ "$free" =~ ^[0-9]+$ ]] || result tool_failed tool=df
    # An empty request, and no partial files.
    [[ -n "$have" ]] || have=-
    [[ -n "$parts" ]] || parts=-
    result ok "used=$USED" "free=$free" "have=$have" "parts=$parts"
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
            # A `verify` that was cut off may have made it read-only.
            chmod u+w -- "$part" || result tool_failed tool=chmod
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

# A receipt says that the check with the ID $CHECK hashed the stored wheel under its final
# name and found it right. So a caller whose SSH was cut off can ask for that ID again.
# The wheel's presence would prove nothing: an older check on another login node may have
# put it there. Anything but an empty file of ours is no receipt, and the check runs.
name_receipt() {
    RECEIPT=""
    [[ "$CHECK" != - ]] || return 0
    [[ "$CHECK" =~ ^[0-9a-f]{32}$ ]] || result tool_failed tool=bash
    RECEIPT="$STORE/partial/.checked.$SHA.$CHECK"
}

has_receipt() {
    [[ -n "$RECEIPT" ]] && describe "$RECEIPT" || return 1
    [[ "$KIND" == f && "$OWNER" == "$EUID" && "$SIZE" == 0 ]]
}

# After `check_final`. A wheel that this step placed itself gets none: it was hashed under
# another name. Without a receipt, asking again only means hashing again.
write_receipt() {
    (( HASHED )) && [[ -n "$RECEIPT" && ! -e "$RECEIPT" && ! -L "$RECEIPT" ]] || return 0
    # Creates the file, and never opens one that has the name already.
    ( set -C; : > "$RECEIPT" ) || return 0
}

# Before a wrong wheel goes away, so that no receipt can speak for the next one.
remove_receipts() {
    [[ "$OP" == verify ]] || return 0
    find "$STORE/partial" -ignore_readdir_race -mindepth 1 -maxdepth 1 -type f \
        -name ".checked.$SHA.*" -exec rm -f -- {} + || result tool_failed tool=find
}

# Checks the file with the final name $1, a wheel or a list. Returns 0 when it is right,
# and 1 when there is none any more. REMOVED is 1 when a wrong file was removed, and
# HASHED when the right one was hashed under its final name.
#
# The lock may not work across login nodes, so another one can put a good file there
# between any two commands. Nothing is ever deleted by its final name: a wrong file is
# first renamed to a name only this process uses, and deleted there if it is still
# wrong. A good one gets its final name back.
check_final() {
    local good="" size seen aside stuck=0 lost=0 try
    REMOVED=0 HASHED=0
    for try in 1 2 3 4 5; do
        if ! describe "$1"; then
            # A good copy was placed, and another node has it now: not a missing file.
            (( ! lost )) || result changed
            [[ -n "$good" ]] || return 1
            if ! place "$good" "$1"; then
                # It may have been placed and then taken aside by another node.
                [[ -e "$good" ]] || good="" lost=1
                continue
            fi
            SIZE=$size
            return 0
        fi
        require_file "$2"
        hash_file "$1" || continue
        if [[ "$HASH" == "$SHA" ]]; then
            # The size must be the hashed file's: it may have replaced the one that
            # `describe` saw.
            seen=$SIZE
            describe "$1" || continue
            require_file "$2"
            [[ "$SIZE" == "$seen" ]] || continue
            [[ -z "$good" ]] || remove "$good"
            HASHED=1
            return 0
        fi
        remove_receipts
        aside="${1%/*}/.aside.$SHA.$NODE.$$.$RANDOM$RANDOM$RANDOM"
        mv -nT -- "$1" "$aside"
        if ! describe "$aside"; then
            # Another node was faster. Twice in a row, it is mv that fails.
            (( ++stuck < 2 )) || result tool_failed tool=mv
            continue
        fi
        stuck=0
        if [[ "$KIND" != f || "$OWNER" != "$EUID" ]]; then
            # Not the file that was hashed. It goes back as it is, and is refused also
            # when it can't.
            { ln -T -- "$aside" "$1" && rm -f -- "$aside"; } || mv -nT -- "$aside" "$1"
            require_file "$2"
        fi
        hash_file "$aside" || continue
        if [[ "$HASH" != "$SHA" ]]; then
            remove "$aside"
            REMOVED=1
        elif [[ -n "$good" ]]; then
            remove "$aside"
        else
            good=$aside size=$SIZE
        fi
    done
    if [[ -n "$good" ]] && place "$good" "$1"; then
        SIZE=$size
        return 0
    fi
    result changed
}

# The size in a run's lock never decides about a stored wheel: other runs use it too.
require_size() {
    [[ "$WANTED_SIZE" == - || "$SIZE" == "$WANTED_SIZE" ]] || result wrong_size
}

# Checks a complete partial file and gives it its final name. Without a partial file it
# checks the final one, which is how a damaged wheel is found and removed. With a receipt
# for CHECK it answers as that check would have, without hashing again.
verify() {
    local final="$STORE/wheels/$SHA" part size before after
    name_partial
    part=$PART
    name_receipt
    check_store
    take_lock
    if has_receipt && describe "$final"; then
        require_file wheel
        require_size
        size=$SIZE
        remove "$part"
        result ok state=stored "size=$size"
    fi
    if check_final "$final" wheel; then
        write_receipt
        require_size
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
    # The size of what was hashed.
    size=${after#* }
    size=${size%% *}
    if ! place "$part" "$final"; then
        # Another login node was first.
        check_final "$final" wheel || result changed
        write_receipt
        require_size
        remove "$part"
    fi
    result ok state=stored "size=$size"
}

# Writes a run's list of wheels under the list's own hash.
write_list() {
    local final="$STORE/lists/$SHA" new="$STORE/lists/.$SHA.$NODE.$$"
    check_store
    take_lock
    if check_final "$final" list; then result ok; fi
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
        check_final "$final" list || result changed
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
