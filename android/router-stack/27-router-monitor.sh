#!/system/bin/sh
# Root infrastructure supervision; application readiness checks are read-only.
export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin
unset LD_PRELOAD LD_LIBRARY_PATH
ROOT=/data/adb/router-stack
RELEASES=/data/local/router-releases
APP_HOME=/data/data/com.termux/files/home
STACK="$APP_HOME/router-stack"
OUT="$APP_HOME/router-data/admin/monitoring"
LOG="$ROOT/monitor.log"
mkdir -p "$ROOT"
mode=${1:-}
if [ "$mode" != --watch ] && [ "$mode" != --audit ]; then
  : >> "$ROOT/monitor.lock"
  /system/bin/nohup /system/bin/sh "$0" --watch <"$ROOT/monitor.lock" >/dev/null 2>&1 &
  exit 0
fi
if [ "$mode" = --audit ]; then
  : >> "$ROOT/monitor-audit.lock"
  exec 0<"$ROOT/monitor-audit.lock"
fi
/system/bin/flock -n 0 || exit 0
umask 077

event() {
  key=$1 state=$2
  previous=$(cat "$ROOT/monitor-$key.state" 2>/dev/null || true)
  [ "$previous" = "$state" ] && return
  printf '%s\n' "$state" > "$ROOT/monitor-$key.state"
  size=0
  [ ! -f "$LOG" ] || size=$(stat -c '%s' "$LOG" 2>/dev/null || echo 0)
  [ "${size:-0}" -le 131072 ] || mv -f "$LOG" "$LOG.1"
  printf '%s monitor %s %s\n' "$(date '+%F %T')" "$key" "$state" >> "$LOG"
}
publish() {
  target=$1
  chmod 600 "$target.new"
  chown "$owner" "$target.new"
  mv -f "$target.new" "$target"
}
matches_keeper() {
  candidate=$1
  [ "$(stat -c '%u' "/proc/$candidate" 2>/dev/null)" = 0 ] || return 1
  /system/bin/timeout -k 1 2 tr '\000' '\n' <"/proc/$candidate/cmdline" 2>/dev/null | {
    IFS= read -r first; IFS= read -r second
    case "$first:$second" in
      /system/bin/sh:/data/adb/service.d/20-oneplus-router.sh) return 0 ;;
      */busybox:sh) IFS= read -r third; [ "$third" = /data/adb/service.d/20-oneplus-router.sh ] ;;
      *) return 1 ;;
    esac
  }
}
age_of() {
  file=$1
  if [ -f "$file" ]; then stamp=$(stat -c '%Y' "$file" 2>/dev/null || echo 0); else stamp=0; fi
  case "$stamp" in ''|*[!0-9]*) stamp=0 ;; esac
  echo $((now - stamp))
}
desired_up() {
  service=$1
  [ ! -f "$STACK/services/$service/down" ] || return 1
  [ -r "$STACK/services/$service/supervise/status" ] || return 1
  intent=$(od -An -tu1 -j16 -N2 "$STACK/services/$service/supervise/status" 2>/dev/null)
  set -- $intent
  [ "$#" = 2 ] && [ "$1" = 0 ] && [ "$2" = 117 ]
}
if [ "$mode" = --audit ]; then
  owner=$(stat -c '%u:%g' "$APP_HOME" 2>/dev/null || true)
  case "$owner" in ''|*[!0-9:]*) exit 1 ;; esac
  mkdir -p "$OUT"; chown "$owner" "$OUT"; chmod 700 "$OUT"
    for service in rclone qbittorrent openlist mihomo cpa cpa-usage-keeper aria2 caddy adguardhome router-admin samba browser-mcp pairdrop searxng studioos-updater; do
      now=$(date +%s)
      if [ ! -f "$STACK/services/$service/down" ] && [ ! -r "$STACK/services/$service/supervise/status" ]; then
        result='{"ready":false,"state":"supervisor_unavailable"}'
        event "$service" error_supervisor_unavailable
      elif ! desired_up "$service"; then
        result='{"state":"disabled"}'
        event "$service" disabled
      elif [ -f "/data/local/router-releases/$service/pending.json" ]; then
        result='{"state":"maintenance"}'
        event "$service" maintenance
      elif /system/bin/timeout -k 1 8 /data/local/router-releases/bin/router-release-sandbox --check-service "$service" > "$OUT/check.tmp" 2>/dev/null; then
        result=$(cat "$OUT/check.tmp")
        event "$service" ok
      else
        # Never copy arbitrary probe stderr or credentials into public status.
        result='{"ready":false,"state":"probe_failed"}'
        event "$service" error_readiness_failed
      fi
      printf '{"sampledAt":%s,"result":%s}\n' "$now" "$result" > "$OUT/$service.json.new"
      publish "$OUT/$service.json"
    done
  exit 0
fi
started=$(date +%s)
printf '%s monitor lifecycle started\n' "$(date '+%F %T')" >> "$LOG"
next_audit=0
next_runtime=0
while :; do
  now=$(date +%s)
  printf '%s\n' "$now" > "$ROOT/monitor.heartbeat"
  if [ -f "$RELEASES/studioos-updater/pending.json" ]; then
    /system/bin/timeout -k 1 65 /data/local/router-releases/bin/router-release-sandbox --recover-live >/dev/null 2>&1 || true
  fi
  keeper_age=$(age_of "$ROOT/keeper.heartbeat")
  if [ -f "$STACK/enabled" ] && [ "$keeper_age" -gt 180 ]; then
    event keeper warning_stale_recovering
    for pid in $(pidof sh busybox 2>/dev/null); do
      if matches_keeper "$pid"; then kill -TERM "$pid" 2>/dev/null || true; fi
    done
    /system/bin/sh /data/adb/service.d/20-oneplus-router.sh
  else
    event keeper ok
  fi
  if [ -f /data/adb/router-network/armed ] && [ -x /data/adb/service.d/26-router-traffic.sh ]; then
    /system/bin/sh /data/adb/service.d/26-router-traffic.sh
    traffic_age=$(age_of "$APP_HOME/router-data/admin/traffic-counters")
    if [ "$traffic_age" -gt 20 ]; then event traffic warning_sample_stale; else event traffic ok; fi
  else
    traffic_age=-1
    event traffic disabled
  fi
  storage_age=-1
  storage_state=disabled
  if [ -f /data/adb/router-storage.conf ] && [ -x /data/adb/service.d/23-router-storage.sh ]; then
    /system/bin/sh /data/adb/service.d/23-router-storage.sh
    storage_age=$(age_of /data/adb/router-storage/storage.status)
    storage_state=$(sed -n 's/^state=//p' /data/adb/router-storage/storage.status 2>/dev/null)
    if [ "$storage_age" -gt 90 ]; then
      storage_state=stale
      event storage error_volume_monitor_stale
    else
      case "$storage_state" in
        mounted) event storage ok ;;
        absent|read_only|probe_timeout|device_path_missing) event storage "warning_volume_$storage_state" ;;
        stale_busy|io_error|mount_failed|unexpected_source) event storage "error_volume_$storage_state" ;;
        *) storage_state=unknown; event storage error_volume_unknown ;;
      esac
    fi
  fi
  owner=$(stat -c '%u:%g' "$APP_HOME" 2>/dev/null || true)
  case "$owner" in ''|*[!0-9:]*) event storage warning_waiting_for_user_data; sleep 10; continue ;; esac
  mkdir -p "$OUT"
  chown "$owner" "$OUT"
  chmod 700 "$OUT"
  if [ "$now" -ge "$next_runtime" ]; then
    next_runtime=$((now + 300))
    if /system/bin/timeout -k 1 12 /system/bin/sh "$ROOT/runtime-recovery.sh" audit >"$ROOT/monitor-runtime.log" 2>&1; then
      event runtime ok
    elif [ -f "$ROOT/runtime-maintenance" ]; then
      event runtime maintenance
    else
      # The offline helper only restores missing, checksummed baseline files;
      # it refuses to overwrite an existing or unexpected runtime.
      runtime_result=0
      /system/bin/timeout -k 1 20 /system/bin/sh -c 'exec 0< "$1"; /system/bin/flock -sn 0 || exit 3; /system/bin/sh "$2" repair' sh /data/local/router-releases/transaction.lock "$ROOT/runtime-recovery.sh" >>"$ROOT/monitor-runtime.log" 2>&1 || runtime_result=$?
      case "$runtime_result" in
        0) event runtime warning_missing_baseline_recovered ;;
        3) event runtime maintenance ;;
        *) event runtime error_recovery_requires_attention ;;
      esac
    fi
  fi
  health_age=$(age_of "$APP_HOME/router-data/health/healthd.heartbeat")
  keeper_watchdog_age=$(age_of "$APP_HOME/router-data/health/keeper-watchdog.heartbeat")
  for probe_monitor in healthd cpa-usage-keeper-watchdog; do
    case "$probe_monitor" in
      healthd) probe_age=$health_age; probe_status=healthd ;;
      cpa-usage-keeper-watchdog) probe_age=$keeper_watchdog_age; probe_status=keeper-watchdog ;;
    esac
    if ! desired_up "$probe_monitor"; then
      event "$probe_monitor" disabled
    elif [ "$probe_age" -gt 180 ] && [ $((now - started)) -gt 180 ]; then
      last=$(cat "$ROOT/monitor-$probe_monitor.last-restart" 2>/dev/null || echo 0)
      case "$last" in ''|*[!0-9]*) last=0 ;; esac
      if [ $((now - last)) -ge 180 ]; then
        event "$probe_monitor" warning_monitor_stale_restarting
        control="$STACK/services/$probe_monitor/supervise/control"
        if [ -p "$control" ] && [ ! -L "$control" ] &&
           /system/bin/timeout -k 1 2 /system/bin/sh -c 'printf tc > "$1"' sh "$control"; then
          printf '%s\n' "$now" > "$ROOT/monitor-$probe_monitor.last-restart"
        else
          event "$probe_monitor" error_monitor_recovery_failed
        fi
      fi
    elif grep -q blocked "$APP_HOME/router-data/health/$probe_status.status" 2>/dev/null; then
      event "$probe_monitor" warning_probe_runtime_blocked
    else
      event "$probe_monitor" ok
    fi
  done
  printf '{"sampledAt":%s,"keeperAge":%s,"trafficAge":%s,"healthdAge":%s,"keeperWatchdogAge":%s,"storageAge":%s,"storageState":"%s"}\n' "$now" "$keeper_age" "$traffic_age" "$health_age" "$keeper_watchdog_age" "$storage_age" "$storage_state" > "$OUT/core.json.new"
  publish "$OUT/core.json"
  if [ "$now" -ge "$next_audit" ]; then
    next_audit=$((now + 120))
    # Readiness can take time when an endpoint hangs. Its independent lock and
    # stdin keep it from blocking supervision or retaining the watcher lock.
    (/system/bin/timeout -k 1 125 /system/bin/sh "$0" --audit </dev/null >/dev/null 2>&1) &
  fi
  sleep 30
done
