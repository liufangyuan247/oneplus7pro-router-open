#!/system/bin/sh
# Magisk boot hook: restart only the passive sampler on failure.
export PATH=/system/bin:/system/xbin
unset LD_PRELOAD LD_LIBRARY_PATH
BASE=/data/adb/router-network
[ -x "$BASE/traffic-sampler" ] || exit 0
mkdir -p "$BASE/runtime"
if [ "${1:-}" != --watch ]; then
  : >>"$BASE/runtime/traffic-watchdog.lock"
  /system/bin/nohup /system/bin/sh "$0" --watch \
    <"$BASE/runtime/traffic-watchdog.lock" >/dev/null 2>&1 &
  exit 0
fi
# Android flock accepts a descriptor, not a file plus command. Standard input
# survives mksh exec, so the watcher retains its lock without Termux utilities.
/system/bin/flock -n 0 || exit 0
while [ -f "$BASE/armed" ]; do
  # Keep the last failure only; retries cannot create an unbounded log.
  "$BASE/traffic-sampler" >"$BASE/runtime/traffic-error.log" 2>&1
  status=$?
  printf '%s exit=%s\n' "$(date '+%F %T')" "$status" >"$BASE/runtime/traffic-watchdog-status"
  sleep 10
done
