#!/system/bin/sh
# Preserve the configured volume path; never repair filesystems or restart apps.
export PATH=/system/bin:/system/xbin:/vendor/bin:/sbin
unset LD_PRELOAD LD_LIBRARY_PATH
CONFIG="${ROUTER_STORAGE_CONFIG:-/data/adb/router-storage.conf}"
VOLUME_UUID=""
VOLUME_LABEL=ROUTER_DISK
COMPAT=/mnt/usb_disk
MOUNT_NTFS=/system_ext/bin/mount.ntfs
[ ! -r "$CONFIG" ] || . "$CONFIG"
SOURCE="${SOURCE:-/mnt/media_rw/$VOLUME_UUID}"
LOGROOT=/data/adb/router-storage
LOGFILE="$LOGROOT/storage.log"
STATUS="$LOGROOT/storage.status"
LOCKFILE="$LOGROOT/monitor.lock"
MOUNTS=/proc/mounts
BLOCK_ROOT=/dev/block
BLOCK_SYS=/sys/class/block
retry_after=0
last_device=''

log() {
  size=$(stat -c '%s' "$LOGFILE" 2>/dev/null || echo 0)
  [ "${size:-0}" -le 131072 ] || mv -f "$LOGFILE" "$LOGFILE.1"
  printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$LOGFILE"
}

publish() {
  state=$1
  old=$(sed -n 's/^state=//p' "$STATUS" 2>/dev/null)
  [ "$old" = "$state" ] || log "volume state=$state device=${device:-none}"
  {
    printf 'sampled_at=%s\nstate=%s\n' "$now" "$state"
    printf 'source=%s\ndevice=%s\n' "$SOURCE" "${device:-}"
  } > "$STATUS.new"
  chmod 600 "$STATUS.new"
  mv -f "$STATUS.new" "$STATUS"
}

prepare_compat_path() {
  if [ -L "$COMPAT" ]; then
    current=$(readlink "$COMPAT" 2>/dev/null || true)
    [ "$current" = "$SOURCE" ] || ln -snf "$SOURCE" "$COMPAT"
  elif [ -e "$COMPAT" ]; then
    log "refusing to replace existing non-symlink path: $COMPAT"
    return 1
  else
    ln -s "$SOURCE" "$COMPAT"
  fi
}

mounted_source() {
  awk -v path="$SOURCE" '$2 == path { source=$1 } END { if (source != "") print source; else exit 1 }' "$MOUNTS"
}

is_block_device() { [ -b "$1" ]; }

volume_matches() {
  /system/bin/timeout -k 1 3 /system/bin/blkid "$1" 2>/dev/null |
    grep -Fqi "UUID=\"$VOLUME_UUID\""
}

find_volume_device() {
  # Prefer vold's removable partitions over scanning internal UFS partitions.
  for candidate in "$BLOCK_ROOT"/vold/public:*; do
    is_block_device "$candidate" || continue
    if volume_matches "$candidate"; then printf '%s\n' "$candidate"; return 0; fi
  done
  for disk in "$BLOCK_SYS"/sd*; do
    [ -d "$disk" ] && [ ! -f "$disk/partition" ] || continue
    case "$(readlink -f "$disk" 2>/dev/null)" in */usb*) ;; *) continue ;; esac
    for partition in "$disk"/sd*/partition; do
      [ -f "$partition" ] || continue
      candidate="$BLOCK_ROOT/$(basename "${partition%/partition}")"
      is_block_device "$candidate" || continue
      if volume_matches "$candidate"; then printf '%s\n' "$candidate"; return 0; fi
    done
  done
  return 1
}

probe_directory() {
  /system/bin/timeout -k 1 3 /system/bin/ls -A "$SOURCE" >/dev/null 2>"$LOGROOT/probe-error.log"
}

unmount_stale() {
  # Normal unmount refuses active consumers. Never force/lazy-unmount.
  latest=$(mounted_source 2>/dev/null || true)
  [ -n "$latest" ] || return 0
  is_block_device "$latest" && return 0
  /system/bin/timeout -k 1 5 /system/bin/umount "$SOURCE" >> "$LOGFILE" 2>&1
}

mount_volume() {
  # Android vold may have completed mounting while we identified the volume.
  [ -z "$(mounted_source 2>/dev/null || true)" ] || return 0
  mkdir -p "$SOURCE"
  # Prevent non-root apps writing into the phone when the mount is absent.
  # A mounted volume keeps its own permissions.
  chmod 700 "$SOURCE"
  kind=$(/system/bin/timeout -k 1 3 /system/bin/blkid "$1" 2>/dev/null | sed -n 's/.*TYPE="\([^"]*\)".*/\1/p')
  case "$kind" in
    exfat)
      /system/bin/timeout -k 1 10 /system/bin/mount -t exfat \
        -o rw,uid=1023,gid=1023,fmask=0007,dmask=0007,noatime,nodiratime,utf8 \
        "$1" "$SOURCE" >> "$LOGFILE" 2>&1
      ;;
    ntfs)
      /system/bin/timeout -k 1 10 "$MOUNT_NTFS" \
        -o rw,uid=1023,gid=1023,fmask=0007,dmask=0007,shortname=mixed,utf8,noatime,nodiratime,big_writes,async \
        "$1" "$SOURCE" >> "$LOGFILE" 2>&1
      ;;
    *) return 1 ;;
  esac
}

check_once() {
  now=$(date +%s)
  device=$(mounted_source 2>/dev/null || true)
  if [ -n "$device" ]; then
    case "$device" in "$BLOCK_ROOT"/*) ;; *) publish unexpected_source; return ;; esac
    if ! is_block_device "$device"; then
      result=0; probe_directory || result=$?
      if [ "$result" = 0 ]; then publish device_path_missing; return; fi
      case "$result" in 124|137) publish probe_timeout; return ;; esac
      # Removed media can retain a mount record and cached capacity while all
      # directory operations fail with EIO. Only normal unmount is attempted.
      if [ "$now" -lt "$retry_after" ]; then publish stale_busy; return; fi
      retry_after=$((now + 60))
      if ! unmount_stale; then publish stale_busy; return; fi
      log 'removed stale mount for a disappeared block device'
      device=''
      retry_after=0
    else
      result=0; probe_directory || result=$?
      if [ "$result" != 0 ]; then
        # A live device may simply be slow or have genuine filesystem errors.
        # Preserve it for diagnosis instead of unmounting or repairing it.
        case "$result" in 124|137) publish probe_timeout ;; *) publish io_error ;; esac
        return
      fi
      if awk -v path="$SOURCE" '$2 == path && $4 ~ /(^|,)ro(,|$)/ { found=1 } END { exit !found }' "$MOUNTS"; then
        publish read_only
      else
        publish mounted
      fi
      return
    fi
  fi
  device=$(find_volume_device 2>/dev/null || true)
  if [ -z "$device" ]; then
    retry_after=0; last_device=''; publish absent; return
  fi
  if [ "$device" != "$last_device" ]; then last_device=$device; retry_after=0; fi
  if [ "$now" -lt "$retry_after" ]; then publish mount_failed; return; fi
  retry_after=$((now + 60))
  if mount_volume "$device"; then
    if probe_directory; then
      retry_after=0; log "mounted $device at $SOURCE"; publish mounted
    else
      publish io_error
    fi
  else
    # Filesystem repair must be an explicit, separately reviewed operation.
    publish mount_failed
  fi
}

if [ "${ROUTER_STORAGE_SOURCE_ONLY:-0}" != 1 ]; then
  [ -n "$VOLUME_UUID" ] || { echo 'storage UUID is missing' >&2; exit 1; }
  mkdir -p "$LOGROOT"; chmod 700 "$LOGROOT"
  if [ "${1:-}" != --watch ]; then
    : >> "$LOCKFILE"
    /system/bin/nohup /system/bin/sh "$0" --watch <"$LOCKFILE" >/dev/null 2>&1 &
    exit 0
  fi
  /system/bin/flock -n 0 || exit 0
  prepare_compat_path || exit 1
  pm grant com.termux android.permission.READ_EXTERNAL_STORAGE >/dev/null 2>&1 || true
  pm grant com.termux android.permission.WRITE_EXTERNAL_STORAGE >/dev/null 2>&1 || true
  cmd appops set com.termux LEGACY_STORAGE allow >/dev/null 2>&1 || true
  cmd appops set com.termux MANAGE_EXTERNAL_STORAGE allow >/dev/null 2>&1 || true
  log "watching label=$VOLUME_LABEL uuid=$VOLUME_UUID source=$SOURCE"
  while :; do check_once; sleep 15; done
fi
