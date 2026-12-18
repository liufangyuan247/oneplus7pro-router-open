#!/system/bin/sh
# A local rescue entrypoint: no Python, CPA API, package manager or Agent needed.
set -eu
export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin
unset LD_PRELOAD LD_LIBRARY_PATH
[ "$(id -u)" = 0 ] || { echo 'Run with su -c /data/adb/router-stack/recover-cpa.sh' >&2; exit 1; }
/system/bin/sh /data/adb/router-stack/runtime-recovery.sh repair
CONTROLLER=$(/system/bin/dirname "$('/system/bin/readlink' -f "$0")")/..
exec "$CONTROLLER/bin/router-release-sandbox" --rescue-cpa
