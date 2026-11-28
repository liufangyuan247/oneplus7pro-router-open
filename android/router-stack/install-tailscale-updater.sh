#!/system/bin/sh
# Run with Root after staging the four fixed files and SHA256SUMS in Termux.
# Only the supervisor is adopted; this installer never restarts tailscaled.
set -eu
umask 077
PATH=/system/bin
export PATH
BASE=/data/adb/tailscale
PREFIX=/data/data/com.termux/files/usr
STAGE=/data/data/com.termux/files/home/.stage/tailscale-updater
SERVICE=/data/adb/service.d/25-tailscale-root.sh
STAMP=$(date '+%Y%m%d-%H%M%S')
BACKUP="$BASE/backups/updater-$STAMP"
ACTIVATED=0
DONE=0

fail() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || fail 'Root is required'
[ "$#" = 1 ] || fail 'expected SHA256SUMS digest'
[ "$(sha256sum "$STAGE/SHA256SUMS" | cut -d ' ' -f1)" = "$1" ] || fail 'manifest checksum mismatch'
(cd "$STAGE" && sha256sum -c SHA256SUMS >/dev/null)
for name in tailscale-control.sh tailscale-upgrade-recover.sh 25-tailscale-root.sh; do
    /system/bin/sh -n "$STAGE/$name"
done
"$PREFIX/bin/python" -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$STAGE/tailscale-upgrade.py"
[ -x "$BASE/bin/tailscale" ] && [ -x "$BASE/bin/tailscaled" ] || fail 'Root Tailscale runtime is missing'
mkdir -p "$BASE/updates" "$BACKUP"
chmod 700 "$BASE/updates" "$BACKUP"
exec 9>"$BASE/updates/worker.lock"
flock -n 9 9>&9 || fail 'an upgrade is running'
[ ! -d "$BASE/updates/pending" ] || fail 'recover the pending transaction first'
DAEMON_PID=$(cat "$BASE/run/tailscaled.pid")

adopt_supervisor() {
    if [ -s "$BASE/run/supervisor.pid" ]; then
        previous=$(cat "$BASE/run/supervisor.pid")
        case "$previous" in ''|*[!0-9]*) return 1 ;; esac
        if tr '\000' ' ' 2>/dev/null < "/proc/$previous/cmdline" | grep -Fq '25-tailscale-root.sh supervise'; then
            kill "$previous"
            n=0
            while tr '\000' ' ' 2>/dev/null < "/proc/$previous/cmdline" | grep -Fq '25-tailscale-root.sh supervise'; do
                n=$((n+1)); [ "$n" -lt 25 ] || return 1
                sleep 1
            done
        fi
    fi
    rm -f "$BASE/run/supervisor.pid"
    /system/bin/sh "$SERVICE" 9>&-
}

restore() {
    result=$?
    trap - EXIT INT TERM HUP
    if [ "$ACTIVATED" = 1 ] && [ "$DONE" = 0 ]; then
        for name in tailscale-control tailscale-upgrade.py tailscale-upgrade-recover; do
            if [ -f "$BACKUP/$name" ]; then
                cp -p "$BACKUP/$name" "$BASE/bin/$name.install-restore"
                mv -f "$BASE/bin/$name.install-restore" "$BASE/bin/$name"
            else
                rm -f "$BASE/bin/$name"
            fi
        done
        cp -p "$BACKUP/25-tailscale-root.sh" "$SERVICE.install-restore"
        mv -f "$SERVICE.install-restore" "$SERVICE"
        adopt_supervisor || true
        echo "Previous upgrade components restored: $BACKUP" >&2
    fi
    exit "$result"
}
trap restore EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
for name in tailscale-control tailscale-upgrade.py tailscale-upgrade-recover; do
    [ ! -f "$BASE/bin/$name" ] || cp -p "$BASE/bin/$name" "$BACKUP/$name"
done
cp -p "$SERVICE" "$BACKUP/25-tailscale-root.sh"
ACTIVATED=1
for mapping in tailscale-control.sh:tailscale-control tailscale-upgrade.py:tailscale-upgrade.py tailscale-upgrade-recover.sh:tailscale-upgrade-recover; do
    source=${mapping%:*}; destination=${mapping#*:}
    cp "$STAGE/$source" "$BASE/bin/$destination.install-new"
    chown 0:0 "$BASE/bin/$destination.install-new"
    chmod 700 "$BASE/bin/$destination.install-new"
    mv -f "$BASE/bin/$destination.install-new" "$BASE/bin/$destination"
done
cp "$STAGE/25-tailscale-root.sh" "$SERVICE.install-new"
chown 0:0 "$SERVICE.install-new"
chmod 700 "$SERVICE.install-new"
mv -f "$SERVICE.install-new" "$SERVICE"
sync
adopt_supervisor
exec 9>&-
sleep 2
[ "$(cat "$BASE/run/tailscaled.pid")" = "$DAEMON_PID" ] || fail 'unexpected daemon restart'
kill -0 "$DAEMON_PID" || fail 'existing daemon exited'
kill -0 "$(cat "$BASE/run/supervisor.pid")" || fail 'supervisor is not running'
"$PREFIX/bin/python" "$BASE/bin/tailscale-upgrade.py" status >/dev/null
DONE=1
echo "TAILSCALE_UPDATER_INSTALLED backup=$BACKUP daemon_pid=$DAEMON_PID"
