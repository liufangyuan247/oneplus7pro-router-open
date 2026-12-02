#!/system/bin/sh
set -u

BASE=/data/adb/tailscale
BIN="$BASE/bin"
STATE="$BASE/state/tailscaled.state"
SOCKET="$BASE/run/tailscaled.sock"
PIDFILE="$BASE/run/tailscaled.pid"
SUPERVISOR_PIDFILE="$BASE/run/supervisor.pid"
LOG="$BASE/log/tailscaled.log"
SUPERVISOR_LOG="$BASE/log/supervisor.log"
UNDERLAY="$BASE/bin/tailscale-underlay"
NETWORK_CPU_MASK=70

export HOME="$BASE"
export XDG_CACHE_HOME="$BASE/cache"
export TMPDIR="$BASE/tmp"

mkdir -p "$BASE/run" "$BASE/log" "$BASE/cache" "$BASE/tmp" "$BASE/state"
chmod 700 "$BASE" "$BASE/run" "$BASE/state"

process_is() {
  pid="$1"
  expected="$2"
  [ -n "$pid" ] && [ -r "/proc/$pid/exe" ] || return 1
  # Compare executable inodes in the shell. Retain the readlink fallback for
  # the deleted old executable during an atomic Tailscale binary upgrade.
  [ "/proc/$pid/exe" -ef "$expected" ] && return 0
  actual="$(readlink "/proc/$pid/exe" 2>/dev/null)"
  [ "$actual" = "$expected" ] || [ "$actual" = "$expected (deleted)" ]
}

supervisor_alive() {
  [ -s "$SUPERVISOR_PIDFILE" ] || return 1
  pid="$(cat "$SUPERVISOR_PIDFILE" 2>/dev/null)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null || return 1
  tr '\000' ' ' < "/proc/$pid/cmdline" 2>/dev/null | \
    grep -Fq '25-tailscale-root.sh supervise'
}

daemon_alive() {
  [ -s "$PIDFILE" ] || return 1
  pid=''
  { IFS= read -r pid < "$PIDFILE"; } 2>/dev/null || [ -n "$pid" ] || return 1
  process_is "$pid" "$BIN/tailscaled"
}

rotate_log() {
  size=0
  [ -f "$LOG" ] && size="$(stat -c %s "$LOG" 2>/dev/null)"
  if [ "${size:-0}" -gt 2097152 ]; then
    rm -f "$LOG.2"
    [ ! -f "$LOG.1" ] || mv -f "$LOG.1" "$LOG.2"
    mv -f "$LOG" "$LOG.1"
  fi
}

log_supervisor() {
  printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$SUPERVISOR_LOG"
}

start_daemon() {
  set -- "$BIN/tailscaled" \
    --state="$STATE" \
    --socket="$SOCKET" \
    --port=41641
  # Match the router's network RPS/XPS cores (4-6), avoiding migrations to
  # the efficiency cluster and prime core. Threads inherit this affinity.
  # Keep remote access available if these cores or taskset are unavailable.
  if /system/bin/taskset "$NETWORK_CPU_MASK" /system/bin/true >/dev/null 2>&1; then
    set -- /system/bin/taskset "$NETWORK_CPU_MASK" "$@"
  else
    log_supervisor 'network CPU affinity unavailable; using scheduler defaults'
  fi
  "$@" >> "$LOG" 2>&1 &
  echo $! > "$PIDFILE"
}

if [ "${1:-}" != supervise ]; then
  if supervisor_alive; then
    exit 0
  fi
  /system/bin/sh "$0" supervise >> "$SUPERVISOR_LOG" 2>&1 &
  exit 0
fi

if supervisor_alive && [ "$(cat "$SUPERVISOR_PIDFILE" 2>/dev/null)" != "$$" ]; then
  exit 0
fi
echo $$ > "$SUPERVISOR_PIDFILE"
trap 'rm -f "$SUPERVISOR_PIDFILE"' EXIT
trap 'exit 0' INT TERM

count=0
while [ "$(getprop sys.boot_completed)" != "1" ] && [ "$count" -lt 180 ]; do
  sleep 2
  count=$((count + 1))
done

log_supervisor "supervisor started pid=$$"
while :; do
  if [ -x "$BIN/tailscale-upgrade-recover" ]; then
    if ! /system/bin/sh "$BIN/tailscale-upgrade-recover" tick; then
      log_supervisor 'upgrade recovery incomplete; deferring daemon start'
      sleep 5
      continue
    fi
  fi
  if [ -f "$BASE/enabled" ] && [ -x "$BIN/tailscaled" ]; then
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
    sysctl -w net.ipv6.conf.all.forwarding=1 >/dev/null 2>&1 || true
    if ! "$UNDERLAY" >/dev/null 2>&1; then
      log_supervisor 'underlay route unavailable; retrying'
      sleep 3
      continue
    fi

    if ! daemon_alive; then
      stale="$(cat "$PIDFILE" 2>/dev/null || true)"
      [ -z "$stale" ] || log_supervisor "discarding stale tailscaled pid=$stale"
      rotate_log
      rm -f "$PIDFILE" "$SOCKET"
      start_daemon
      log_supervisor "tailscaled started pid=$(cat "$PIDFILE")"
      sleep 5
    fi
  fi
  sleep 15
done
