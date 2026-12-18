#!/system/bin/sh
set -eu
export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin
unset LD_PRELOAD LD_LIBRARY_PATH
CONTROLLER=$(/system/bin/dirname "$('/system/bin/readlink' -f "$0")")/..
exec "$CONTROLLER/bin/router-release-sandbox" --recover
