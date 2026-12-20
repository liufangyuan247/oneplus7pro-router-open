#!/system/bin/sh
# NATIVE_MONITOR_GUARD: maintenance and user intent are handled in probe().
# Health decisions must survive a broken Termux probing runtime.
set -u
PREFIX=/data/data/com.termux/files/usr
export PREFIX
APP_HOME=/data/data/com.termux/files/home
STACK="$APP_HOME/router-stack"
SERVICES="$STACK/services"
STATE="$APP_HOME/router-data/health"
export PATH=/system/bin:/system/xbin:$PREFIX/bin
unset LD_PRELOAD LD_LIBRARY_PATH
mkdir -p "$STATE"
beat() { date +%s > "$STATE/healthd.heartbeat"; }
status() { printf '%s %s\n' "$(date +%s)" "$*" > "$STATE/healthd.status"; beat; }
desired_up() {
  [ ! -f "$SERVICES/$1/down" ] || return 1
  intent=$(od -An -tu1 -j16 -N2 "$SERVICES/$1/supervise/status" 2>/dev/null)
  set -- $intent
  [ "$#" = 2 ] && [ "$1" = 0 ] && [ "$2" = 117 ]
}
http_status() {
  endpoint=$1; accepted=$2
  code=$("$PREFIX/bin/curl" -sS --connect-timeout 2 --max-time 5 --noproxy '*' -o /dev/null -w '%{http_code}' "$endpoint") || return 1
  case " $accepted " in *" $code "*) return 0 ;; *) return 1 ;; esac
}
aria_ready() {
  secret=$(sed -n 's/^rpc-secret=//p' "$APP_HOME/router-data/aria2/aria2.conf" | head -n 1)
  auth=''; [ -z "$secret" ] || auth="\"token:$secret\""
  body=$("$PREFIX/bin/curl" -fsS --connect-timeout 2 --max-time 5 --noproxy '*' -H 'Content-Type: application/json' -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"aria2.getVersion\",\"params\":[$auth]}" http://127.0.0.1:6800/jsonrpc) || return 1
  printf '%s' "$body" | grep -Eq '"version"[[:space:]]*:[[:space:]]*"[^" ]+' || return 1
  ! printf '%s' "$body" | grep -Eq '"error"[[:space:]]*:'
}
probe() {
  name=$1; shift
  beat
  if ! desired_up "$name"; then echo 0 > "$STATE/$name.fail"; return; fi
  if [ -f "/data/local/router-releases/$name/pending.json" ]; then echo 0 > "$STATE/$name.fail"; return; fi
  if "$@" >/dev/null 2>&1; then echo 0 > "$STATE/$name.fail"; return; fi
  count=$(cat "$STATE/$name.fail" 2>/dev/null || echo 0)
  case "$count" in ''|*[!0-9]*) count=0 ;; esac
  [ "$count" -ge 3 ] || count=$((count + 1))
  echo "$count" > "$STATE/$name.fail"
  [ "$count" -ge 3 ] || return
  # A nonresponsive transfer API cannot prove that active work is safe to stop.
  case "$name" in aria2|qbittorrent|rclone|samba)
    status "degraded $name restart_inhibited_task_safety"; return ;;
  esac
  now=$(date +%s); last=$(cat "$STATE/$name.last-restart" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  [ $((now-last)) -ge 300 ] || return
  /system/bin/sh "$STACK/bin/termux-service-guard" audit "$name" >/dev/null 2>&1 || { status "blocked $name unsafe_runtime_or_service"; return; }
  echo "$now" > "$STATE/$name.last-restart"
  if "$PREFIX/bin/sv" -w 10 restart "$SERVICES/$name"; then
    echo 0 > "$STATE/$name.fail"
  else
    status "degraded $name restart_failed"
  fi
}
status startup
sleep 25
while :; do
  status checking
  if ! "$PREFIX/bin/curl" --version >/dev/null 2>&1; then
    status blocked_probe_runtime
    sleep 60
    continue
  fi
  probe openlist http_status http://127.0.0.1:5244/ping '200'
  probe aria2 aria_ready
  probe qbittorrent http_status http://127.0.0.1:8080/api/v2/app/version '200 401 403'
  probe caddy http_status http://127.0.0.1:6880/ '200 301 302 401 403'
  [ ! -d "$SERVICES/cpa" ] || probe cpa http_status http://127.0.0.1:8317/ '200'
  if [ -d "$SERVICES/mihomo" ] && [ ! -f "$APP_HOME/router-data/mihomo/disabled" ]; then
    # A loader failure in an auxiliary tool is not a Mihomo failure.
    if "$PREFIX/bin/ss" -V >/dev/null 2>&1; then
      probe mihomo /system/bin/timeout -k 1 60 /system/bin/sh "$STACK/bin/mihomo-health-probe"
    else
      status blocked_mihomo_probe_runtime
    fi
  fi
  if [ -r "$STACK/bin/cpa-model-alias-sync-hook" ]; then
    /system/bin/timeout -k 1 15 /system/bin/sh -c '. "$1"' sh "$STACK/bin/cpa-model-alias-sync-hook" || true
  fi
  beat
  sleep 60
done
