# shellcheck shell=bash
# Sourced by tests that end what is left of a session or process group they started.

# kill_marked session|group NUMBER NAME=VALUE: kills that session or group, if every live
# process in it was started with exactly NAME=VALUE in its environment: a value that only
# the caller's processes inherit, so they are known even once the leader has ended.
# Otherwise (another or an unreadable environment, a NUMBER that isn't above 1 or is this
# shell's own session or group) it signals nothing, says why and returns 1. No process
# left, or only zombies, is success.
kill_marked() {
    local select=--$1 number=$2 own listed pid status live=
    [ "$1" = session ] || select=--pgroup
    own=" $(ps -o sid=,pgid= -p $$ | tr -s ' \n' ' ') "
    status=0
    if [[ $number =~ ^[1-9][0-9]{0,9}$ && $number != 1 && $own == *[0-9]* && $own != *" $number "* ]]; then
        listed=$(command pgrep "$select" "$number") || status=$?
    else
        status=2
    fi
    if [ "$status" -gt 1 ]; then
        echo "refused to kill $1 '$number'" >&2
        return 1
    fi
    for pid in $listed; do
        status=0
        carries_mark "$pid" "$3" || status=$?
        case $status in
        0) live=yes ;;
        1)
            echo "refused to kill $1 '$number': process $pid is not this test's" >&2
            return 1
            ;;
        esac
    done
    [ -z "$live" ] || pkill -KILL "$select" "$number" || true
}

# carries_mark PID NAME=VALUE: 0 if process PID was started with that very entry, 1 if
# not or if it can't be read, 2 if it has ended (a zombie included). During an exec the
# environment reads as empty for a moment, so a miss is looked at again.
carries_mark() {
    local stat _
    for _ in {1..10}; do
        stat=$(cat "/proc/$1/stat" 2>/dev/null) || return 2
        case ${stat##*) } in Z* | X*) return 2 ;; esac
        grep -qzxF -e "$2" "/proc/$1/environ" 2>/dev/null && return 0
        sleep 0.02
    done
    return 1
}
