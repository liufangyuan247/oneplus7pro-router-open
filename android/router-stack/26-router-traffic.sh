#!/system/bin/sh
# Magisk boot hook: restart only the passive sampler on failure.
BASE=/data/adb/router-network
[ -x "$BASE/traffic-sampler" ] || exit 0
PREFIX=/data/data/com.termux/files/usr
if [ "${1:-}" != --watch ]; then
  "$PREFIX/bin/nohup" "$PREFIX/bin/flock" -n "$BASE/runtime/traffic-watchdog.lock" \
    /system/bin/sh "$0" --watch >/dev/null 2>&1 </dev/null &
  exit 0
fi
while [ -f "$BASE/armed" ]; do
  # Keep the last failure only; retries cannot create an unbounded log.
  "$BASE/traffic-sampler" >"$BASE/runtime/traffic-error.log" 2>&1
  sleep 10
done
