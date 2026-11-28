#!/system/bin/sh
set -eu
STAGE="${ROUTER_STAGE:-/data/local/tmp/oneplus7pro-router}"
SRC="$STAGE/android/router-stack"
BASE=/data/adb/router-network
[ -s "$SRC/traffic-sampler.sh" ] && [ -s "$SRC/26-router-traffic.sh" ]
[ -x "$SRC/traffic-collector" ] || { echo 'compile traffic-collector.c with Termux clang in the staging directory first' >&2; exit 1; }
mkdir -p "$BASE/runtime" /data/adb/service.d
cp "$SRC/traffic-sampler.sh" "$BASE/traffic-sampler.new"
cp "$SRC/traffic-collector" "$BASE/traffic-collector.new"
cp "$SRC/26-router-traffic.sh" /data/adb/service.d/26-router-traffic.sh.new
chown root:root "$BASE/traffic-sampler.new" /data/adb/service.d/26-router-traffic.sh.new
chown root:root "$BASE/traffic-collector.new"
chmod 700 "$BASE/traffic-sampler.new" /data/adb/service.d/26-router-traffic.sh.new
chmod 700 "$BASE/traffic-collector.new"
mv -f "$BASE/traffic-sampler.new" "$BASE/traffic-sampler"
mv -f "$BASE/traffic-collector.new" "$BASE/traffic-collector"
mv -f /data/adb/service.d/26-router-traffic.sh.new /data/adb/service.d/26-router-traffic.sh
echo 'Installed passive IPv4 sampler. Boot hook starts it on next boot; for live start run its service.d hook once.'
