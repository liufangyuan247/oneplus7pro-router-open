#!/system/bin/sh
# NATIVE_MONITOR_GUARD: maintenance and user intent are handled below.
set -u
exec 2>&1
PREFIX=/data/data/com.termux/files/usr
APP_HOME=/data/data/com.termux/files/home
SERVICE="$APP_HOME/router-stack/services/cpa-usage-keeper"
STATE="$APP_HOME/router-data/health"
export PATH=/system/bin:/system/xbin:$PREFIX/bin
unset LD_PRELOAD LD_LIBRARY_PATH
mkdir -p "$STATE"
failures=0
last_restart=$(cat "$STATE/keeper-watchdog.last-restart" 2>/dev/null || echo 0)
case "$last_restart" in ''|*[!0-9]*) last_restart=0 ;; esac
date +%s > "$STATE/keeper-watchdog.heartbeat"
echo startup > "$STATE/keeper-watchdog.status"
sleep 30
while :; do
  now=$(date +%s)
  printf '%s\n' "$now" > "$STATE/keeper-watchdog.heartbeat"
  intent=$(od -An -tu1 -j16 -N2 "$SERVICE/supervise/status" 2>/dev/null | tr -s ' ')
  set -- $intent
  if [ -f "$SERVICE/down" ] || [ "$#" != 2 ] || [ "$1" != 0 ] || [ "$2" != 117 ] || [ -f /data/local/router-releases/cpa-usage-keeper/pending.json ]; then
    failures=0
    echo disabled_or_maintenance > "$STATE/keeper-watchdog.status"
  elif ! "$PREFIX/bin/curl" --version >/dev/null 2>&1; then
    echo blocked_probe_runtime > "$STATE/keeper-watchdog.status"
    failures=0
  elif "$PREFIX/bin/curl" -fsS --noproxy '*' --connect-timeout 2 --max-time 5 http://127.0.0.1:8320/readyz >/dev/null 2>&1; then
    failures=0
    echo healthy > "$STATE/keeper-watchdog.status"
  else
    [ "$failures" -ge 3 ] || failures=$((failures + 1))
    echo readiness_failed > "$STATE/keeper-watchdog.status"
    if [ "$failures" -ge 3 ] && [ $((now-last_restart)) -ge 300 ]; then
      last_restart=$now
      echo "$now" > "$STATE/keeper-watchdog.last-restart"
      if ! /system/bin/sh "$APP_HOME/router-stack/bin/termux-service-guard" audit cpa-usage-keeper >/dev/null 2>&1; then
        echo blocked_unsafe_runtime_or_service > "$STATE/keeper-watchdog.status"
      elif "$PREFIX/bin/sv" -w 10 restart "$SERVICE"; then
        failures=0
      else
        echo restart_failed > "$STATE/keeper-watchdog.status"
      fi
    fi
  fi
  sleep 60
done
