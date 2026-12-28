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
        too_young) exit 21 ;;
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
# would not be that of the claim. `sweep` removes it.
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
# The rest, which is `builds` above all, is slow to walk, so it is walked once. Only the
# cleanup renames there. A build's directory that it sets aside during the walk can be
# missed: it is deleted right after, or goes back and counts from the next measurement on.
# Half of the step's time is for all of this (WAIT_SECONDS).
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
    local before=0 after=0 there=0 answer code=000 received=0 status=0 limit=$MAX_BYTES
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
    answer=$(
        ulimit -f $(( (limit + 1023) / 1024 )) || exit 126
        exec curl -q --silent --fail --globoff --proto =https --tlsv1.2 --max-redirs 0 \
            --connect-timeout 10 --max-time "$SECONDS_LIMIT" --max-filesize "$limit" \
            --continue-at - --output "$part" --write-out '%{http_code} %{size_download}' "$URL"
    ) || status=$?
    if [[ "$answer" =~ ^([0-9]{3})(\ ([0-9]+))? ]]; then
        code=${BASH_REMATCH[1]} received=${BASH_REMATCH[3]:-0}
    fi
    if describe "$part"; then
        require_file partial
        there=1 after=$SIZE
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
            # There were bytes, and the file is gone: the cleanup, maybe on another login
            # node, set it aside meanwhile. That says nothing about its size. Start again.
            if (( ! there && before + received > 0 )); then
                result ok state=partial size=0 gained=0 "curl=$status"
            fi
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
    [[ "$OP" != list ]] || return 0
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

# The cleanup's steps. The Controller decides what is unused, because only its database
# knows: it asks for the files (`survey`), sets some aside (`take`), asks its database
# again, and deletes them or puts them back (`settle`). `builds` has a directory for each
# job, and Slurm says whether that has ended. "File" means such a directory too.
#
# A file that is set aside is called `.gc.<token>.<name>`, in the same directory. No other
# step uses that name. `check_final` calls its own files `.aside.*`: those had a wrong
# hash, and never come back.
#
# Each of them checks the store's marker again right before it renames or deletes a file.
# Another deployment that started at the same time can have added its name meanwhile, and
# then nobody knows whose files these are.
#
# A network filesystem can go on showing a node an old listing without that name. So
# nothing is set aside or deleted before this Platform's own name is MARKER_AGE old: no
# such cache lives that long.

# Sets ENTRIES to the regular expression for the paths, below the store, of what the
# cleanup handles in $WHAT. `aside` stands for everything `take` has set aside. PRIVATE is
# the one for what `sweep` deletes by age. The two have no path in common.
name_entries() {
    local hash='[0-9a-f]{64}' partial='[0-9a-f]{64}\.[0-9a-f]{32}\.[A-Za-z0-9_-]{1,64}'
    local job='[1-9][0-9]{0,17}' gc='\.gc\.[0-9a-f]{32}' id='[A-Za-z0-9_-]{1,64}\.[0-9]+'
    PRIVATE="(wheels|lists)/\\.aside\\.$hash\\.$id\\.[0-9]+|lists/\\.$hash\\.$id"
    PRIVATE+="|partial/\\.checked\\.$hash\\.[0-9a-f]{32}"
    ASIDE="(wheels|lists)/$gc\\.$hash|partial/$gc\\.$partial|builds/$gc\\.(m\\.)?$job"
    case "$WHAT" in
        wheels | lists) ENTRIES="$WHAT/$hash" ;;
        partial) ENTRIES="partial/$partial" ;;
        builds) ENTRIES="builds/$job" ;;
        aside) ENTRIES=$ASIDE ;;
        *) result tool_failed tool=bash ;;
    esac
}

# Sets NOW to the time of the server that keeps the store. Only that clock is compared
# with a file's times.
read_clock() {
    touch -- "$STORE/lock" || result tool_failed tool=touch
    NOW=$(find "$STORE/lock" -maxdepth 0 -printf '%T@') || result tool_failed tool=find
    NOW=${NOW%%.*}
    [[ "$NOW" =~ ^[0-9]+$ ]] || result tool_failed tool=find
}

# Whether this Platform's name is in the marker for long enough. Needs NOW.
marker_is_old() {
    local times
    times=$(find "$STORE/.nest-store/$PLATFORM" -maxdepth 0 -printf '%T@ %C@') ||
        result tool_failed tool=find
    set_changed "$times"
    (( NOW - CHANGED >= MARKER_AGE ))
}

# Sets CHANGED to the later one of "<modification time> <change time>". A rename or a
# restored copy doesn't show in the first.
set_changed() {
    local time='([0-9]+)(\.[0-9]*)?'
    [[ "$1" =~ ^$time\ $time$ ]] || result tool_failed tool=find
    CHANGED=$(( BASH_REMATCH[1] > BASH_REMATCH[3] ? BASH_REMATCH[1] : BASH_REMATCH[3] ))
}

# Sets TYPE to what an entry in the directory $1 of the store must be: `d` or `f`.
name_type() {
    TYPE=f
    [[ "$1" != builds ]] || TYPE=d
}

# The blocks that deleting a build's directory frees. A wheel with another link stays, or
# is counted when the store's own copy goes.
build_blocks() {
    local size sum=0
    while read -r size; do
        [[ ! "$size" =~ ^[0-9]+$ ]] || sum=$(( sum + size ))
    done < <(find "$1" -ignore_readdir_race \( -type d -o -links 1 \) -printf '%b\n')
    printf '%s' "$sum"
}

# Which files of one kind are there: at most LIMIT, by name, after the one called AFTER.
# A name that a look misses because it is just being changed is found by the next pass.
survey() {
    local dir found path inode time size blocks links entries="" count=0 more=0 other
    local -a dirs=() typed=()
    name_entries
    check_store
    take_lock
    read_clock
    # Every other name in the store's path is a plain one, so no pattern.
    typed=(\( -type f ! -path "$STORE/builds/*" -o -type d -path "$STORE/builds/*" \))
    for dir in wheels partial lists builds; do
        [[ "$WHAT" != "$dir" && "$WHAT" != aside ]] || dirs+=("$STORE/$dir")
    done
    found=$(find "${dirs[@]}" -ignore_readdir_race -mindepth 1 -maxdepth 1 \
        "${typed[@]}" -user "$EUID" -regextype posix-extended -regex ".*/($ENTRIES)" \
        -printf '%p %i %T@ %s %b %n\n') || result tool_failed tool=find
    # What has no name that a step gives.
    other=$(find "${dirs[@]}" -ignore_readdir_race -mindepth 1 -maxdepth 1 \
        -regextype posix-extended ! \( "${typed[@]}" -user "$EUID" \
        -regex ".*/($ENTRIES|$ASIDE|$PRIVATE)" \) -printf x) || result tool_failed tool=find
    found=$(printf '%s\n' "$found" | sort) || result tool_failed tool=sort
    while read -r path inode time size blocks links; do
        path=${path#"$STORE/"}
        [[ -n "$path" && "$path" > "$AFTER" ]] || continue
        if (( count == LIMIT )); then
            more=1
            break
        fi
        # A directory's links are its subdirectories.
        if [[ "$path" == builds/* ]]; then
            blocks=$(build_blocks "$STORE/$path") links=1
        fi
        entries+="${entries:+,}$path:$inode:$time:$size:$(( blocks * 512 )):$links:"
        entries+=$(( NOW > ${time%%.*} ? NOW - ${time%%.*} : 0 ))
        count=$(( count + 1 ))
    done < <(printf '%s\n' "$found")
    [[ -n "$entries" ]] || entries=-
    result ok "files=$entries" "more=$more" "other=${#other}"
}

# Splits the path of a file to clean up, which must be one of $WHAT.
split_path() {
    [[ "$1" =~ ^($ENTRIES)$ ]] || result tool_failed tool=bash
    NAME=${1##*/}
    DIR=$STORE/${1%%/*}
    name_type "${1%%/*}"
}

# Deletes a build's directory that was set aside. Fails when something of it is still there,
# for example because a process that outlived its job writes to it.
remove_build() {
    rm -rf --one-file-system -- "$1"
    [[ ! -e "$1" && ! -L "$1" ]]
}

# Gives a file that was set aside its name back. Never replaces one that has it now: then
# only that one stays. Fails when the private name is still there: with 2 for a directory
# whose name is taken, which isn't deleted here, because that has to be reported.
put_back() {
    if [[ "$TYPE" == d ]]; then
        [[ -e "$2" || -L "$2" ]] || mv -nT -- "$1" "$2"
        [[ -e "$1" || -L "$1" ]] || return 0
        [[ -e "$2" || -L "$2" ]] || return 1
        return 2
    fi
    if ! ln -T -- "$1" "$2" && [[ ! -e "$2" && ! -L "$2" ]]; then
        mv -nT -- "$1" "$2"
        [[ -e "$1" || -L "$1" ]] || return 0
        [[ -e "$2" || -L "$2" ]] || return 1
    fi
    rm -f -- "$1"
}

# Sets files aside, each only if it is still the one that `survey` saw. TAKE has a line
# for each: path, inode, modification time and size.
#
# A directory is called `.gc.<token>.m.<name>` until it is clear that it is the one that was
# seen. If it isn't, a job may have made it since, so `settle` treats that name differently.
take() {
    local path inode time size file private first taken=""
    name_entries
    [[ "$WHAT" != aside && "$TOKEN" =~ ^[0-9a-f]{32}$ ]] || result tool_failed tool=bash
    check_store
    take_lock
    read_clock
    marker_is_old || result too_young
    while read -r path inode time size; do
        [[ -n "$path" ]] || continue
        split_path "$path"
        file="$TYPE $inode $size $time" private="$DIR/.gc.$TOKEN.$NAME"
        first=$private
        [[ "$TYPE" == f ]] || first="$DIR/.gc.$TOKEN.m.$NAME"
        # Nobody waits for this step any more when its time is over.
        if (( SECONDS >= WAIT_SECONDS )) || [[ "$(identity "$DIR/$NAME")" != "$file" ]] ||
            [[ -e "$private" || -L "$private" ]]; then
            taken+=0
            continue
        fi
        if [[ "$WHAT" == wheels ]]; then
            SHA=$NAME
            check_marker
            remove_receipts
        fi
        check_marker
        mv -nT -- "$DIR/$NAME" "$first"
        if [[ "$(identity "$first")" == "$file" ]]; then
            [[ "$first" == "$private" ]] || mv -nT -- "$first" "$private"
            if [[ "$first" == "$private" || ! -e "$first" && ! -L "$first" ]]; then
                taken+=1
                continue
            fi
        fi
        # Another file came in between, or another node was faster.
        taken+=0
        if [[ -e "$first" || -L "$first" ]]; then
            check_marker
            # A directory whose name is taken stays aside.
            put_back "$first" "$DIR/$NAME" || (( $? == 2 )) || result tool_failed tool=mv
        fi
    done < <(printf '%s\n' "$TAKE")
    result ok "taken=${taken:--}"
}

# Ends what `take` began. SETTLE has a line for each file: `delete` or `back`, and the
# path of the private file. The answer has a letter for each: d(eleted), b(ack), r(eplaced),
# m(oved by mistake), g(one), when another Controller has settled it or it was never set
# aside, or s(till there), when that failed. One such file must not keep the others from
# being settled.
#
# m: `take` moved a build's directory that wasn't the one it had seen. It should go back, but
# its name is taken. Nothing shows that its job has ended, so it stays until `delete` says so.
#
# r: a build's directory should go back, but there is a new one, so the old one was deleted.
# No job can need it: a build only makes the name anew after the last start is over, and it
# deletes what it finds there first.
settle() {
    local what path name status moved old=0 ended=""
    WHAT=aside
    name_entries
    check_store
    take_lock
    # Only a deletion needs the time.
    if [[ "$SETTLE" == *"delete "* ]]; then
        read_clock
        if marker_is_old; then old=1; fi
    fi
    while read -r what path; do
        [[ -n "$what" ]] || continue
        split_path "$path"
        name=${NAME#.gc.}
        name=${name#*.} moved=0
        [[ "$TYPE $name" != "d m."* ]] || name=${name#m.} moved=1
        if ! describe "$DIR/$NAME"; then
            ended+=g
            continue
        fi
        # Another link means that a build may use it.
        [[ "$TYPE" == f ]] || LINKS=1
        [[ "$KIND $OWNER $LINKS" == "$TYPE $EUID 1" ]] && (( old )) || what=back
        check_marker
        if [[ "$what $TYPE" == "delete d" ]]; then
            if remove_build "$DIR/$NAME"; then ended+=d; else ended+=s; fi
        elif [[ "$what" == delete ]]; then
            if rm -f -- "$DIR/$NAME"; then ended+=d; else ended+=s; fi
        elif put_back "$DIR/$NAME" "$DIR/$name"; then
            ended+=b
        else
            status=$?
            if (( status == 2 && moved )); then
                ended+=m
            elif (( status == 2 )) && remove_build "$DIR/$NAME"; then
                ended+=r
            else
                ended+=s
            fi
        fi
    done < <(printf '%s\n' "$SETTLE")
    result ok "ended=${ended:--}"
}

# Deletes what steps that were killed have left, and needs no database for: files that
# `check_final` found damaged, empty receipts, lists never finished, and the directories
# of claims.
#
# Their age is that of the last change of any kind: a rename doesn't change the
# modification time, and a wheel that was just set aside may still be a good one.
sweep() {
    local path size blocks changed status count=0 bytes=0 kept=0 found
    WHAT=aside
    name_entries
    check_store
    take_lock
    read_clock
    marker_is_old || result too_young
    found=$(find "$STORE/wheels" "$STORE/partial" "$STORE/lists" \
        -ignore_readdir_race -mindepth 1 -maxdepth 1 -type f -user "$EUID" \
        -regextype posix-extended -regex ".*/($PRIVATE)" \
        -printf '%p %s %b %T@ %C@\n') || result tool_failed tool=find
    while read -r path size blocks changed status; do
        [[ -n "$path" ]] || continue
        # A receipt is empty.
        [[ "$path" != */.checked.* || "$size" == 0 ]] || continue
        set_changed "$changed $status"
        (( NOW - CHANGED >= AGE )) || continue
        check_marker
        remove "$path"
        count=$(( count + 1 )) bytes=$(( bytes + blocks * 512 ))
    done < <(printf '%s\n' "$found")
    sweep_claims
    result ok "removed=$count" "bytes=$bytes" "kept=$kept"
}

# Removes what `claim_store` left, and adds to `count` and `kept`. The store has its name by now, so
# no claim that is still going on can win. Only `rmdir` is used: a directory that anything
# else is in stays, and doesn't keep the rest from being cleaned. `kept` counts those.
sweep_claims() {
    local name changed status id ids found
    found=$(find "$STORE" -ignore_readdir_race -mindepth 1 -maxdepth 1 -type d \
        -user "$EUID" -regextype posix-extended \
        -regex '.*/\.nest-store\.[A-Za-z0-9_-]{1,64}\.[0-9]+\.[0-9]+' \
        -printf '%f %T@ %C@\n') || result tool_failed tool=find
    while read -r name changed status; do
        [[ -n "$name" ]] || continue
        set_changed "$changed $status"
        (( NOW - CHANGED >= AGE )) || continue
        ids=$(find "$STORE/$name" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended \
            -regex '.*/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}' -printf '%f\n') || ids=""
        for id in $ids; do
            check_marker
            rmdir -- "$STORE/$name/$id"
        done
        check_marker
        if rmdir -- "$STORE/$name"; then
            count=$(( count + 1 ))
        elif [[ -d "$STORE/$name" ]]; then
            kept=$(( kept + 1 ))
        fi
    done < <(printf '%s\n' "$found")
}

MACHINE_ID=/etc/machine-id

# Sets NODE, the part of this node's own file names that tells it from other nodes. Two
# login nodes can have the same name, so a short hash of the machine's ID follows. The ID
# is not to be shown, so it never appears itself. A machine without a usable ID has only
# its name.
name_node() {
    local id="" hash
    NODE=$(uname -n) || result tool_failed tool=uname
    NODE=${NODE//[^A-Za-z0-9-]/_}
    # A FIFO or a device could block. More than the ID is never read.
    if [[ -f "$MACHINE_ID" ]]; then
        { IFS= read -r -n 33 id < "$MACHINE_ID"; } || :
    fi
    if [[ "$id" =~ ^[0-9a-fA-F]{32}$ ]]; then
        hash=$(printf '%s' "$id" | sha256sum) || result tool_failed tool=sha256sum
        [[ "$hash" =~ ^[0-9a-f]{64}\  ]] || result tool_failed tool=sha256sum
        NODE=${NODE:0:55}-${hash:0:8}
    fi
    NODE=${NODE:0:64}
}

main() {
    set -uf
    umask 077
    # The whole script has been read. From here on nothing may read or write what SSH
    # connects, but `result`.
    exec 3>&1 > /dev/null 2>&1 < /dev/null
    # Before the lock and the partial files of this node are named.
    name_node
    case "$OP" in
        prepare) prepare ;;
        fetch) fetch ;;
        verify) verify ;;
        list) write_list ;;
        survey) survey ;;
        take) take ;;
        settle) settle ;;
        sweep) sweep ;;
    esac
    result tool_failed tool=bash
}
