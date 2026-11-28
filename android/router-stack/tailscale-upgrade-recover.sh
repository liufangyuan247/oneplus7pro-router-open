#!/system/bin/sh
# Recovery must work before Termux or the management web server is available.
set -eu
PATH=/system/bin
export PATH
BASE=/data/adb/tailscale
UPDATES="$BASE/updates"
PENDING="$UPDATES/pending"
mkdir -p "$UPDATES"
chmod 700 "$UPDATES"
if [ "${1:-tick}" != owned ]; then
    exec 9>"$UPDATES/worker.lock"
    # Android mksh marks saved high descriptors close-on-exec. An explicit
    # redirection passes the descriptor to toybox; without it flock sees EBADF.
    if ! error=$(flock -n 9 9>&9 2>&1); then
        [ -z "$error" ] && exit 0 # another worker owns the transaction
        printf '%s\n' "$error" >&2
        exit 1
    fi
fi
[ -d "$PENDING" ] || exit 0
id=$(cat "$PENDING/id")
case "$id" in ''|*[!0-9a-f]*) exit 1 ;; esac
[ "${#id}" -eq 32 ] || exit 1
backup=$(cat "$PENDING/backup")
case "$backup" in "$BASE/backups/upgrade-"*) ;; *) exit 1 ;; esac
[ "$(dirname "$backup")" = "$BASE/backups" ] || exit 1
[ ! -L "$backup" ] && [ -d "$backup" ] || exit 1
phase=$(cat "$PENDING/phase")
case "$phase" in prepared|switching|committed) ;; *) exit 1 ;; esac
if [ "$phase" = committed ]; then
    target=$(cat "$PENDING/target")
    case "$target" in ''|*[!0-9.]*) exit 1 ;; esac
    printf '{"id":"%s","phase":"SUCCEEDED","running":false,"ok":true,"version":"%s","message":"已完成升级"}\n' "$id" "$target" > "$UPDATES/status.json.recover"
    mv -f "$UPDATES/status.json.recover" "$UPDATES/status.json"
    rm -f "$UPDATES/failed-version"
    mv "$PENDING" "$UPDATES/completed-$id-$(date +%s)"
    exit 0
fi
if [ "$phase" = switching ]; then
    (cd "$backup" && sha256sum -c binaries.sha256 >/dev/null)
    [ -d "$backup/state" ] && [ ! -L "$backup/state" ] || exit 1
    rm -f "$BASE/enabled"
    if [ -s "$BASE/run/tailscaled.pid" ]; then
        pid=$(cat "$BASE/run/tailscaled.pid")
        actual=$(readlink "/proc/$pid/exe" 2>/dev/null || true)
        if [ "$actual" = "$BASE/bin/tailscaled" ] || [ "$actual" = "$BASE/bin/tailscaled (deleted)" ]; then
            kill "$pid" 2>/dev/null || true
            n=0
            while kill -0 "$pid" 2>/dev/null && [ "$n" -lt 10 ]; do sleep 1; n=$((n+1)); done
            kill -9 "$pid" 2>/dev/null || true
        fi
    fi
    for binary in tailscale tailscaled; do
        cp -p "$backup/$binary" "$BASE/bin/$binary.recover-new"
        chmod 755 "$BASE/bin/$binary.recover-new"
        mv -f "$BASE/bin/$binary.recover-new" "$BASE/bin/$binary"
    done
    restore="$UPDATES/restore-$id"
    # An interrupted previous recovery may already have prepared this directory.
    if [ ! -d "$restore" ]; then
        # Publish only a complete copy, even if power fails during recovery.
        copying="$UPDATES/.restore-$id-copy"
        rm -rf "$copying"
        cp -a "$backup/state" "$copying"
        sync
        mv "$copying" "$restore"
    fi
    if [ -d "$BASE/state" ]; then
        failed="$UPDATES/failed-state-$id-$(date +%s)"
        mv "$BASE/state" "$failed"
    fi
    mv "$restore" "$BASE/state"
    chmod 700 "$BASE/state"
fi
version=$(cat "$backup/version")
case "$version" in ''|*[!0-9.]*) exit 1 ;; esac
if [ -f "$backup/was-enabled" ]; then touch "$BASE/enabled"; chmod 600 "$BASE/enabled"; fi
target=$(cat "$PENDING/target")
printf '%s\n' "$target" > "$UPDATES/failed-version"
printf '%s\n' "$backup" > "$UPDATES/recovery-backup"
printf '{"id":"%s","phase":"RECOVERED","running":false,"ok":false,"rolledBack":true,"version":"%s","message":"已恢复升级前的程序与状态，等待联网验证"}\n' "$id" "$version" > "$UPDATES/status.json.recover"
chmod 600 "$UPDATES/status.json.recover"
mv -f "$UPDATES/status.json.recover" "$UPDATES/status.json"
sync
# Rename instead of deleting evidence; the supervisor can now start the old daemon.
mv "$PENDING" "$UPDATES/recovered-$id-$(date +%s)"
