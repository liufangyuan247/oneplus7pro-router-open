#!/data/data/com.termux/files/usr/bin/sh
# Coherent offline backup. Run during an explicitly chosen maintenance window.
# Includes both databases, attachments, originals, plugins/Git, config and source.
set -eu
umask 077
export HOME=/data/data/com.termux/files/home
export PREFIX=/data/data/com.termux/files/usr
export PATH="$PREFIX/bin:/system/bin"
APP="$HOME/router-apps/studioos"
SERVICE="$HOME/router-stack/services/studioos"
BACKUPS="$HOME/router-data/backups/studioos"
mkdir -p "$BACKUPS"
mkdir "$APP/.maintenance-lock" || { echo 'Another maintenance action is running' >&2; exit 1; }
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
DEST="$BACKUPS/studioos-$STAMP.tar.gz"
test ! -e "$DEST"
WAS_UP=0
if sv status "$SERVICE" | grep -q '^run:'; then WAS_UP=1; fi
cleanup() {
    rmdir "$APP/.maintenance-lock"
    if [ "$WAS_UP" -eq 1 ]; then sv up "$SERVICE" >/dev/null; fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' HUP TERM
# Choose a window with no active model turns or Runner operations. The service
# has a 120-second graceful shutdown deadline; do not use backups as a stop UI.
sv -w 150 down "$SERVICE"
test -L "$APP/current"
RELEASE=$(readlink "$APP/current")
case "$RELEASE" in releases/*) ;; *) echo 'Unexpected current release target' >&2; exit 1 ;; esac
tar -czf "$DEST.partial" -C "$APP" data config "$RELEASE" current \
    requirements.lock.txt serve.py studioos-service-run prepare-runtime.sh \
    control-service.py service_controls.py cutover.json
tar -tzf "$DEST.partial" >/dev/null
mv "$DEST.partial" "$DEST"
sha256sum "$DEST" > "$DEST.sha256"
echo "$DEST"
