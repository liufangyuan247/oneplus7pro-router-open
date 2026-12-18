#!/system/bin/sh
# Fail-safe charge hysteresis for an always-powered router appliance.
# Every controller error falls back to charging enabled. Only a healthy,
# current controller is allowed to pause charging above the high threshold.

# A damaged Termux shared library must never remove sleep/date from this loop.
export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin
unset LD_PRELOAD LD_LIBRARY_PATH

STATE_DIR=/data/adb/router-stack
ENABLE_FILE="$STATE_DIR/battery-guard.enabled"
LOG_FILE="$STATE_DIR/battery-guard.log"
PID_FILE="$STATE_DIR/battery-guard.pid"
CAPACITY=/sys/class/power_supply/battery/capacity
DISABLE_CHARGE=/sys/class/power_supply/battery/op_disable_charge
USB_PRESENT=/sys/class/power_supply/usb/present
STATUS_DIR=/data/data/com.termux/files/home/router-data/admin
STATUS_FILE="$STATUS_DIR/battery-guard.status"
WATCHDOG=/data/adb/service.d/31-battery-guard-watchdog.sh
CONF_FILE="$STATE_DIR/battery-guard.conf"
LOW=40
HIGH=60
INTERVAL=10

read_value() {
  read_result=''
  { IFS= read -r read_result < "$1"; } 2>/dev/null || [ -n "$read_result" ]
}

read_config() {
  if [ -f "$CONF_FILE" ]; then
    conf_low=''
    conf_high=''
    conf_low_seen=0
    conf_high_seen=0
    while IFS='=' read -r conf_key conf_value || [ -n "$conf_key" ]; do
      case "$conf_key" in
        LOW|low) if [ "$conf_low_seen" = 0 ]; then conf_low=$conf_value; conf_low_seen=1; fi ;;
        HIGH|high) if [ "$conf_high_seen" = 0 ]; then conf_high=$conf_value; conf_high_seen=1; fi ;;
      esac
    done < "$CONF_FILE"
    if valid_capacity "$conf_low" && valid_capacity "$conf_high" && [ "$conf_low" -lt "$conf_high" ]; then
      LOW=$conf_low
      HIGH=$conf_high
    fi
  fi
}

mkdir -p "$STATE_DIR"
chmod 700 "$STATE_DIR"
# Protection is automatically enabled after every boot. Removing the marker
# still disables it for the remainder of the current boot.
touch "$ENABLE_FILE"
chmod 600 "$ENABLE_FILE"

process_matches() {
  candidate=$1
  case "$candidate" in ''|*[!0-9]*) return 1 ;; esac
  [ -r "/proc/$candidate/cmdline" ] || return 1
  # This kernel can race indefinitely while reading an exiting process. The
  # watchdog must regain control even when the procfs reader stops responding.
  command_line=$(/system/bin/timeout -k 1 2 /system/bin/tr '\000' ' ' < "/proc/$candidate/cmdline" 2>/dev/null) || return 1
  case "$command_line" in
    *'/data/adb/service.d/30-battery-guard.sh'*) return 0 ;;
    *) return 1 ;;
  esac
}

if [ -r "$PID_FILE" ]; then
  old_pid=$(cat "$PID_FILE" 2>/dev/null)
  if kill -0 "$old_pid" 2>/dev/null && process_matches "$old_pid"; then
    exit 0
  fi
  rm -f "$PID_FILE"
fi

valid_capacity() {
  case "$1" in
    ''|*[!0-9]*) return 1 ;;
  esac
  [ "$1" -ge 0 ] 2>/dev/null && [ "$1" -le 100 ] 2>/dev/null
}

valid_binary() {
  [ "$1" = "0" ] || [ "$1" = "1" ]
}

write_charge_state() {
  wanted=$1
  attempt=0
  while [ "$attempt" -lt 3 ]; do
    echo "$wanted" > "$DISABLE_CHARGE" 2>/dev/null || true
    read_value "$DISABLE_CHARGE"; actual=$read_result
    [ "$actual" = "$wanted" ] && return 0
    attempt=$((attempt + 1))
    sleep 1
  done
  return 1
}

allow_charging() {
  write_charge_state 0
}

write_status() {
  enabled=$1
  paused=$2
  healthy=$3
  capacity=$4
  present=$5
  reason=$6
  [ -d "$STATUS_DIR" ] || mkdir -p "$STATUS_DIR" 2>/dev/null || return 0
  tmp="$STATUS_FILE.tmp.$$"
  {
    echo "enabled=$enabled"
    echo "paused=$paused"
    echo "healthy=$healthy"
    echo "capacity=$capacity"
    echo "usb_present=$present"
    echo "low=$LOW"
    echo "high=$HIGH"
    echo "reason=$reason"
    echo "updated=$(date +%s)"
  } > "$tmp" 2>/dev/null || return 0
  chown 10207:10207 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$STATUS_FILE" 2>/dev/null || true
}

(
  # Status files remain world-readable with the same atomic replacement and
  # Termux ownership; avoid a chmod subprocess on every heartbeat.
  umask 022
  cleanup_done=0
  cleanup() {
    [ "$cleanup_done" = "1" ] && return 0
    cleanup_done=1
    allow_charging || true
    read_value "$CAPACITY"; capacity=$read_result
    read_value "$USB_PRESENT"; present=$read_result
    write_status 1 0 0 "${capacity:-unknown}" "${present:-unknown}" controller_exited
    rm -f "$PID_FILE"
  }
  trap 'cleanup; exit 0' HUP INT TERM
  trap cleanup EXIT

  while [ "$(getprop sys.boot_completed)" != "1" ]; do sleep 2; done

  last_applied=unknown
  watchdog_counter=0
  telemetry_counter=0
  while true; do
    read_config
    read_value "$CAPACITY"; capacity=$read_result
    read_value "$USB_PRESENT"; present=$read_result
    read_value "$DISABLE_CHARGE"; current=$read_result

    # Keep charging evidence without depending on Termux or adding a new daemon.
    # Raw current sign is device-specific; retain it rather than infer power flow.
    if [ "$telemetry_counter" -eq 0 ]; then
      log_size=$(wc -c < "$LOG_FILE" 2>/dev/null) || log_size=0
      if [ "${log_size:-0}" -gt 2097152 ]; then
        mv -f "$LOG_FILE" "$LOG_FILE.1"
        exec >> "$LOG_FILE" 2>&1
      fi
      read_value /sys/class/power_supply/battery/current_now; current_now=$read_result
      read_value /sys/class/power_supply/battery/voltage_now; voltage_now=$read_result
      read_value /sys/class/power_supply/battery/temp; battery_temp=$read_result
      read_value /sys/class/power_supply/battery/status; battery_status=${read_result:-unknown}
      [ "$battery_status" != 'Not charging' ] || battery_status=Not_charging
      read_value /sys/class/power_supply/battery/charge_counter; charge_counter=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/online; usb_online=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/real_type; usb_type=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/voltage_now; usb_voltage_now_raw=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/voltage_max; usb_voltage_max=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/current_max; usb_current_max=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/input_current_settled; usb_input_current_settled=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/pd_active; usb_pd_active=${read_result:-unknown}
      read_value /sys/class/power_supply/usb/pd_current_max; usb_pd_current_max=${read_result:-unknown}
      read_value /proc/uptime; uptime_seconds=${read_result%% *}
      # USB current limits are negotiation/charger limits, not measured draw.
      # Retain raw driver units (this device's USB voltage_now differs from
      # battery voltage_now) so a parser cannot silently invent input power.
      printf '%s telemetry uptime=%s capacity=%s usb=%s op_disable_charge=%s current_now=%s voltage_now=%s temp=%s battery_status=%s charge_counter=%s usb_online=%s usb_type=%s usb_voltage_now_raw=%s usb_voltage_max=%s usb_current_max=%s usb_input_current_settled=%s usb_pd_active=%s usb_pd_current_max=%s\n' \
        "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$uptime_seconds" "$capacity" "$present" "$current" "$current_now" "$voltage_now" "$battery_temp" \
        "$battery_status" "$charge_counter" "$usb_online" "$usb_type" "$usb_voltage_now_raw" "$usb_voltage_max" "$usb_current_max" "$usb_input_current_settled" "$usb_pd_active" "$usb_pd_current_max"
    fi
    telemetry_counter=$(((telemetry_counter + 1) % 6))

    if [ ! -f "$ENABLE_FILE" ]; then
      allow_charging || true
      write_status 0 0 1 "${capacity:-unknown}" "${present:-unknown}" disabled
      sleep "$INTERVAL"
      continue
    fi

    if ! valid_capacity "$capacity" || ! valid_binary "$present" || ! valid_binary "$current"; then
      allow_charging || true
      write_status 1 0 0 "${capacity:-unknown}" "${present:-unknown}" invalid_telemetry
      printf '%s invalid telemetry capacity=%s usb=%s state=%s; charging allowed\n' \
        "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$capacity" "$present" "$current"
      sleep "$INTERVAL"
      continue
    fi

    if [ "$present" != "1" ]; then
      desired=0
      reason=external_power_absent
    elif [ "$capacity" -le "$LOW" ]; then
      desired=0
      reason=low_threshold
    elif [ "$capacity" -ge "$HIGH" ]; then
      desired=1
      reason=high_threshold
    else
      # In the hysteresis band, retain the kernel's actual state. This also
      # makes a watchdog recovery deterministic without relying on RAM state.
      desired=$current
      reason=hysteresis
    fi

    if [ "$current" != "$desired" ]; then
      write_charge_state "$desired" || true
    fi
    read_value "$DISABLE_CHARGE"; actual=$read_result
    if [ "$actual" != "$desired" ]; then
      allow_charging || true
      read_value "$DISABLE_CHARGE"; actual=$read_result
      write_status 1 0 0 "$capacity" "$present" write_failed
      printf '%s charge-state write failed desired=%s actual=%s; charging allowed\n' \
        "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$desired" "$actual"
    else
      write_status 1 "$actual" 1 "$capacity" "$present" "$reason"
      if [ "$actual" != "$last_applied" ]; then
        printf '%s capacity=%s usb=%s op_disable_charge=%s reason=%s\n' \
          "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$capacity" "$present" "$actual" "$reason"
        last_applied=$actual
      fi
    fi

    # The primary controller also revives the watchdog if it ever disappears.
    watchdog_counter=$((watchdog_counter + 1))
    if [ "$watchdog_counter" -ge 6 ]; then
      if [ -x "$WATCHDOG" ]; then
        /system/bin/sh "$WATCHDOG" >/dev/null 2>&1 || true
      fi
      watchdog_counter=0
    fi
    sleep "$INTERVAL"
  done
) >> "$LOG_FILE" 2>&1 &

worker=$!
printf '%s\n' "$worker" > "$PID_FILE"
chmod 600 "$PID_FILE"

exit 0
