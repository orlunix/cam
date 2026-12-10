#!/bin/sh
# Shared Desktop/Mobile installer. Linux tools only; no remote Python/Node.
set -eu
umask 077
export LC_ALL=C
expected=$1
relative=$2
client=$3
expected_hash=$4
target=$HOME/.cam/camc
stage=$HOME/$relative
case "$relative" in .cam/camc-update-*.tmp) ;; *) exit 64 ;; esac
case "$relative" in *[!a-zA-Z0-9./_-]*|*/../*) exit 64 ;; esac
case "$client" in *[!a-zA-Z0-9._/-]*|'') exit 64 ;; esac
trap 'rm -f -- "$stage"' EXIT
trap 'exit 130' INT
trap 'exit 143' HUP TERM
fail() { printf 'camc update: %s; existing camc kept\n' "$1" >&2; exit 1; }
version() {
    output=$("$1" version) || return 1
    value=$(printf '%s\n' "$output" | sed -n 's/^camc v\{0,1\}\([0-9]\{1,9\}\.[0-9]\{1,9\}\.[0-9]\{1,9\}\)\([[:space:]].*\)\{0,1\}$/\1/p')
    case "$value" in ''|*[!0-9.]*) return 1 ;; esac
    printf '%s\n' "$value"
}
[ -f "$stage" ] && [ ! -L "$stage" ] || fail 'invalid staged file'
actual_hash=$(sha256sum "$stage") || fail 'checksum unavailable'
[ "${actual_hash%% *}" = "$expected_hash" ] || fail 'staged checksum mismatch'
chmod 700 "$stage"
actual_version=$(version "$stage") || fail 'staged version unavailable'
[ "$actual_version" = "$expected" ] || fail 'staged version mismatch'

# This is also the Python and native TUI setup lock. It is shared across
# hosts using the same Home; a disconnected process releases it in the kernel.
command -v flock >/dev/null 2>&1 || fail 'flock is required for a safe update'
mkdir -p "$HOME/.cam/server"
exec 9>>"$HOME/.cam/server/setup.lock"
flock -n 9 || fail 'another setup is in progress'
before=missing
if [ -e "$target" ] || [ -L "$target" ]; then
    before=$(version "$target") || fail 'installed version unavailable'
    left=$before
    right=$expected
    keep=1
    for component in 1 2 3; do
        a=${left%%.*}; b=${right%%.*}
        if [ "$a" -gt "$b" ]; then break; fi
        if [ "$a" -lt "$b" ]; then keep=0; break; fi
        left=${left#*.}; right=${right#*.}
    done
    if [ "$keep" -eq 1 ]; then
        printf 'CAMC_UPDATE current %s\n' "$before"
        exit 0
    fi
fi
host=$(hostname)
source=${SSH_CONNECTION:-local}
source=${source%% *}
log=$HOME/.cam/camc-updates.log
printf '%s client=%s host=%s source=%s pid=%s action=prepare before=%s after=%s sha256=%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$client" "$host" "$source" "$$" "$before" "$expected" "$expected_hash" >>"$log"
mv -f -- "$stage" "$target"
printf '%s client=%s host=%s source=%s pid=%s action=installed before=%s after=%s sha256=%s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$client" "$host" "$source" "$$" "$before" "$expected" "$expected_hash" >>"$log"
printf 'CAMC_UPDATE installed %s\n' "$expected"
