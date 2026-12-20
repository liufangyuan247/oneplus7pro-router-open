#!/system/bin/sh
# Magisk service.d entry for the OnePlus 7 Pro router stack.
export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin
unset LD_PRELOAD LD_LIBRARY_PATH

HOME=/data/data/com.termux/files/home
PREFIX=/data/data/com.termux/files/usr
STACK="$HOME/router-stack"
SERVICES="$STACK/services"
LOGROOT=/data/adb/router-stack
WAKE_NAME=oneplus7-router
TERMUX_UID=10207
# 1023 is media_rw on AOSP; OxygenOS 11 owns /mnt/media_rw with its
# external_storage group 1077. Include both so root-launched Termux daemons
# can traverse Android's public USB-volume mount.
TERMUX_GIDS=1004,1007,1011,1015,1023,1028,1077,1078,1079,3001,3002,3003,3006,3009,3011,9997,50207
SERVICE_GUARD="$STACK/bin/termux-service-guard"

enforce_android_router_profile() {
  # These packages have been observed re-enabling or retaining a process even
  # after the one-time debloat pass. Re-assert only this short volatile list;
  # the full 70-package disabled-user state remains persistent in PackageManager.
  for pkg in \
    com.google.android.gms \
    com.google.android.gsf \
    com.android.vending \
    com.google.android.setupwizard \
    com.oneplus.setupwizard \
    com.oneplus.opbugreportlite \
    com.oneplus.gallery
  do
    pm disable-user --user 0 "$pkg" >/dev/null 2>&1 || true
    am force-stop "$pkg" >/dev/null 2>&1 || true
  done

  svc bluetooth disable >/dev/null 2>&1 || true
  svc nfc disable >/dev/null 2>&1 || true
  cmd location set-location-enabled false --user 0 >/dev/null 2>&1 || true
  cmd appops set com.android.chrome VIBRATE ignore >/dev/null 2>&1 || true
  cmd appops set com.google.android.inputmethod.latin VIBRATE ignore >/dev/null 2>&1 || true
  settings put system haptic_feedback_enabled 0 >/dev/null 2>&1 || true
  settings put system notification_vibration_intensity 0 >/dev/null 2>&1 || true
}

ensure_ax88179b_vendor_config() {
  # AX88179B exposes two USB configurations. OxygenOS may select configuration
  # 2 first, where the generic cdc_ncm driver creates usb0 and prevents the
  # vendor ax_usb_nic driver from binding. Configuration 1 is the native ASIX
  # interface used by the custom kernel driver. Re-assert it after every
  # hotplug so the LAN adapter recovers without ADB or manual sysfs writes.
  for usbdev in /sys/bus/usb/devices/*; do
    [ -r "$usbdev/idVendor" ] || continue
    [ -r "$usbdev/idProduct" ] || continue
    vendor="$(tr 'A-F' 'a-f' < "$usbdev/idVendor" 2>/dev/null)"
    product="$(tr 'A-F' 'a-f' < "$usbdev/idProduct" 2>/dev/null)"
    [ "$vendor:$product" = "0b95:1790" ] || continue
    [ -w "$usbdev/bConfigurationValue" ] || continue
    current="$(cat "$usbdev/bConfigurationValue" 2>/dev/null)"
    if [ "$current" != "1" ]; then
      echo "$(date '+%F %T') switching AX88179B ${usbdev##*/} from USB configuration ${current:-unknown} to 1"
      echo 1 > "$usbdev/bConfigurationValue" 2>/dev/null || true
    fi
  done
}

mkdir -p "$LOGROOT"
chmod 700 "$LOGROOT"

# Keep OxygenOS OTG host support available across unattended boots. The
# Settings value only disables OnePlus' ten-minute timeout; the persistent
# property is what makes OTG available before Android user data is unlocked.
setprop persist.sys.oem.otg_support true

# Bound the two root-side logs across reboots. Service logs are separately
# handled by svlogd (1 MiB x 5 files per service).
for logfile in keeper supervisor; do
  file="$LOGROOT/$logfile.log"
  size=0
  [ -f "$file" ] && size=$(wc -c < "$file" 2>/dev/null)
  if [ "${size:-0}" -gt 1048576 ]; then
    mv -f "$file" "$file.1"
  fi
done

(
  # Mutual supervision must not create a second keeper or supervisor.
  : >> "$LOGROOT/keeper.lock"
  exec 0<"$LOGROOT/keeper.lock"
  /system/bin/flock -n 0 || exit 0
  count=0
  while [ "$(getprop sys.boot_completed)" != "1" ] && [ "$count" -lt 120 ]; do
    sleep 2
    count=$((count + 1))
  done

  # On this dedicated router device the swipe-only keyguard is disabled. This
  # call is harmless when already unlocked and lets credential-encrypted app
  # data become available after an unattended reboot.
  wm dismiss-keyguard >/dev/null 2>&1 || true

  settings put global oneplus_otg_auto_disable 0 >/dev/null 2>&1 || true
  settings put global oem_otg_read 1 >/dev/null 2>&1 || true
  enforce_android_router_profile
  ensure_ax88179b_vendor_config

  cmd deviceidle whitelist +com.termux >/dev/null 2>&1 || true
  am set-standby-bucket com.termux active >/dev/null 2>&1 || true
  cmd appops set com.termux RUN_IN_BACKGROUND allow >/dev/null 2>&1 || true
  cmd appops set com.termux RUN_ANY_IN_BACKGROUND allow >/dev/null 2>&1 || true
  cmd appops set com.termux WAKE_LOCK allow >/dev/null 2>&1 || true

  wake_held=0
  while :; do
    date +%s > "$LOGROOT/keeper.heartbeat.new"
    mv -f "$LOGROOT/keeper.heartbeat.new" "$LOGROOT/keeper.heartbeat"
    if [ -x /data/adb/service.d/27-router-monitor.sh ]; then
      monitor_stamp=$(stat -c '%Y' "$LOGROOT/monitor.heartbeat" 2>/dev/null || echo 0)
      monitor_now=$(date +%s)
      if [ $((monitor_now - monitor_stamp)) -gt 120 ]; then
        for monitor_pid in $(pidof sh 2>/dev/null); do
          monitor_cmd=$(/system/bin/timeout -k 1 2 tr '\000' ' ' <"/proc/$monitor_pid/cmdline" 2>/dev/null || true)
          if [ "$monitor_cmd" = '/system/bin/sh /data/adb/service.d/27-router-monitor.sh --watch' ] ||
             [ "$monitor_cmd" = '/system/bin/sh /data/adb/service.d/27-router-monitor.sh --watch ' ]; then
            kill -TERM "$monitor_pid" 2>/dev/null || true
          fi
        done
      fi
      /system/bin/sh /data/adb/service.d/27-router-monitor.sh
    fi
    ensure_ax88179b_vendor_config

    if [ -f "$STACK/enabled" ] && [ -x "$STACK/bin/supervisor" ]; then
      if [ "$wake_held" -eq 0 ] && [ -w /sys/power/wake_lock ]; then
        echo "$WAKE_NAME" > /sys/power/wake_lock 2>/dev/null || true
        wake_held=1
      fi

      if ! pgrep -f "$STACK/bin/supervisor" >/dev/null 2>&1; then
        # Admission check only: repair ADB-root ownership immediately before a
        # new runsvdir supervisor is allowed to enter service. Normal running
        # loops perform no permission scan and incur no recurring CPU wakeup.
        if [ -x "$SERVICE_GUARD" ] && ! /system/bin/sh "$SERVICE_GUARD" repair; then
          echo "$(date '+%F %T') Termux service permission admission failed"
          sleep 30
          continue
        fi
        "$PREFIX/bin/setpriv" \
          --reuid "$TERMUX_UID" --regid "$TERMUX_UID" --groups "$TERMUX_GIDS" \
          "$STACK/bin/supervisor" >> "$LOGROOT/supervisor.log" 2>&1 </dev/null &
        sleep 3
        # runsv creates control FIFOs from the Magisk SELinux domain. Restore
        # the Termux app's MCS categories so routerctl can manage them later.
        restorecon -RF "$SERVICES" >/dev/null 2>&1 || true
      fi

      # A killed upgrade worker loses its flock. The static Android helper then
      # restores only that app's verified slot, even if Termux Python is broken.
      for release_service in rclone qbittorrent openlist mihomo cpa cpa-usage-keeper aria2 caddy adguardhome router-admin samba pairdrop searxng browser-mcp; do
        if [ -f "/data/local/router-releases/$release_service/pending.json" ] || \
           /system/bin/grep -Eq '"running":[[:space:]]*true' "/data/local/router-releases/$release_service/task.json" 2>/dev/null; then
          /system/bin/timeout 65 /data/local/router-releases/bin/router-release-sandbox --recover-live || \
            echo "$(date '+%F %T') isolated release recovery needs attention"
          break
        fi
      done

      # Reuse the existing monitor. The collector owns the publication lock and
      # its persisted daily policy; an hourly due-check avoids another daemon.
      IFS=' ' read -r release_uptime _ < /proc/uptime
      release_uptime=${release_uptime%%.*}
      if [ "${release_uptime:-0}" -ge "${RELEASE_CLEANUP_NEXT:-0}" ] && \
         [ -x /data/local/router-releases/bin/router-release ]; then
        RELEASE_CLEANUP_NEXT=$((release_uptime + 3600))
        (/system/bin/timeout -k 2 90 /system/bin/nice -n 15 \
          /data/local/router-releases/bin/router-release cleanup --scheduled >/dev/null 2>&1) </dev/null &
      fi

      # Protect only the router daemons from Android's low-memory killer.
      for name in runsvdir runsv openlist aria2c qbittorrent-nox caddy sshd mihomo cli-proxy-api router-admin; do
        for pid in $(pidof "$name" 2>/dev/null); do
          echo -500 > "/proc/$pid/oom_score_adj" 2>/dev/null || true
        done
      done

      # A router appliance values USB link stability over peripheral power
      # saving. Re-apply this after every hotplug; it covers the CM418 RTL8153
      # and a future second USB Ethernet adapter without hard-coding its ID.
      for usbdev in /sys/bus/usb/devices/*; do
        [ -f "$usbdev/idVendor" ] || continue
        [ -w "$usbdev/power/control" ] && \
          echo on > "$usbdev/power/control" 2>/dev/null || true
        [ -w "$usbdev/power/autosuspend_delay_ms" ] && \
          echo -1 > "$usbdev/power/autosuspend_delay_ms" 2>/dev/null || true
      done
    else
      if [ "$wake_held" -eq 1 ] && [ -w /sys/power/wake_unlock ]; then
        echo "$WAKE_NAME" > /sys/power/wake_unlock 2>/dev/null || true
        wake_held=0
      fi
    fi

    sleep 30
  done
) >> "$LOGROOT/keeper.log" 2>&1 &

exit 0
