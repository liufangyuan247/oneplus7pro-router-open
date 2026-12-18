#!/system/bin/sh
# Restore only missing baseline runtime files from a root-owned offline kit.
# No networking, package manager, service control, or Termux utility is used.
set -eu
export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin
unset LD_PRELOAD LD_LIBRARY_PATH
PREFIX=/data/data/com.termux/files/usr
APP_HOME=/data/data/com.termux/files/home
KIT=/data/adb/router-runtime-recovery
ACTION=${1:-audit}
case "$ACTION" in audit|repair) ;; *) exit 2 ;; esac
case "$(id -u)" in 0) ;; *) echo 'runtime-recovery: root required' >&2; exit 2 ;; esac
[ -f "$KIT/files.sha256" ] && [ -f "$KIT/links" ] || { echo 'runtime-recovery: offline kit missing' >&2; exit 1; }
[ "$(stat -c '%u:%a' "$KIT")" = 0:700 ] || { echo 'runtime-recovery: unsafe offline kit' >&2; exit 1; }
for manifest in files.sha256 links; do
    [ "$(stat -c '%u:%a' "$KIT/$manifest")" = 0:600 ] || exit 1
done
service_uid=$(stat -c '%u' "$APP_HOME")
service_gid=$(stat -c '%g' "$APP_HOME")
repaired=0
missing=0

allowed_file() {
    case "$1" in
        libcrypto.so.3|libssl.so.3|libicudata.so.78.3|libicui18n.so.78.3|libicuio.so.78.3|libicutest.so.78.3|libicutu.so.78.3|libicuuc.so.78.3) return 0 ;;
        *) return 1 ;;
    esac
}

while read -r expected name extra; do
    [ -n "$expected" ] || continue
    [ -z "${extra:-}" ] && allowed_file "$name" || exit 1
    case "$expected" in *[!0-9a-f]*|'') exit 1 ;; esac
    [ "${#expected}" -eq 64 ] || exit 1
    target="$PREFIX/lib/$name"
    # Never overwrite an existing runtime: future reviewed upgrades may replace it.
    [ -s "$target" ] && continue
    missing=$((missing + 1))
    [ "$ACTION" = repair ] || continue
    source="$KIT/lib/$name"
    [ ! -L "$source" ] && [ -s "$source" ] || exit 1
    actual=$(sha256sum "$source")
    [ "${actual%% *}" = "$expected" ] || { echo "runtime-recovery: checksum mismatch for $name" >&2; exit 1; }
    temporary="$target.runtime-recovery"
    rm -f "$temporary"
    cp "$source" "$temporary"
    chmod 644 "$temporary"
    chown "$service_uid:$service_gid" "$temporary"
    restorecon -F "$temporary" >/dev/null 2>&1 || { rm -f "$temporary"; exit 1; }
    mv -f "$temporary" "$target"
    restorecon -F "$target" >/dev/null 2>&1 || exit 1
    repaired=$((repaired + 1))
done < "$KIT/files.sha256"

while read -r name link extra; do
    [ -n "$name" ] || continue
    [ -z "${extra:-}" ] && allowed_file "$link" && [ "$name" = "${link%.3}" ] || exit 1
    target="$PREFIX/lib/$name"
    if [ -L "$target" ]; then
        [ "$(readlink "$target")" = "$link" ] && [ -s "$target" ] && continue
        echo "runtime-recovery: unexpected existing link $name; refusing overwrite" >&2
        exit 1
    fi
    [ ! -e "$target" ] || { echo "runtime-recovery: unexpected existing file $name" >&2; exit 1; }
    missing=$((missing + 1))
    [ "$ACTION" = repair ] || continue
    temporary="$target.runtime-recovery"
    rm -f "$temporary"
    ln -s "$link" "$temporary"
    chown -h "$service_uid:$service_gid" "$temporary"
    mv -f "$temporary" "$target"
    restorecon -F "$target" >/dev/null 2>&1 || exit 1
    repaired=$((repaired + 1))
done < "$KIT/links"

if [ "$missing" -gt 0 ] && [ "$ACTION" = audit ]; then
    echo "RUNTIME_DEPENDENCY_MISSING files=$missing" >&2
    exit 1
fi
echo "RUNTIME_DEPENDENCY_OK repaired=$repaired"
