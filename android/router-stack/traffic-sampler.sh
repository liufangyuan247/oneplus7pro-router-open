#!/system/bin/sh
# Passive IPv4 accounting. Never changes packet verdicts, routes or NAT.
set -eu
# Native Android tools avoid Termux executable startup overhead in the loop.
export PATH=/system/bin:/system/xbin
unset LD_PRELOAD LD_LIBRARY_PATH
HOME_DIR=/data/data/com.termux/files/home
BASE=/data/adb/router-network
STATE="$HOME_DIR/router-data/admin"
IPT=/system/bin/iptables
mkdir -p "$BASE/runtime" "$STATE"
# Android mksh closes high numbered shell descriptors on exec. FD 0 survives;
# the parent shell keeps its open file description after the flock applet exits.
if [ "${1:-}" != --locked ]; then
  : >>"$BASE/runtime/traffic.lock"
  exec /system/bin/sh "$0" --locked <"$BASE/runtime/traffic.lock"
fi
/system/bin/flock -n 0 || exit 0
umask 077
owner="$(stat -c '%u:%g' "$HOME_DIR")"
boot="$(cat /proc/sys/kernel/random/boot_id)"
epoch="$boot-$(date +%s)-$$"
last_interfaces="$(cat "$BASE/runtime/traffic-interfaces" 2>/dev/null || true)"

ensure_chain() {
  if ! "$IPT" -w 2 -t "$1" -S "$2" >/dev/null 2>&1; then
    "$IPT" -w 2 -t "$1" -N "$2"
    epoch="$boot-$(date +%s)-$$"
  fi
}
ensure_jump() {
  table="$1" hook="$2" direction="$3" iface="$4" chain="$5"
  "$IPT" -w 2 -t "$table" -C "$hook" "$direction" "$iface" -j "$chain" 2>/dev/null ||
    "$IPT" -w 2 -t "$table" -I "$hook" 1 "$direction" "$iface" -j "$chain"
}
reconcile() {
  ensure_chain raw OP7_TRAFFIC_UP
  ensure_chain mangle OP7_TRAFFIC_DOWN
  ensure_chain mangle OP7_TRAFFIC_LOCAL_IN
  ensure_chain mangle OP7_TRAFFIC_LOCAL_OUT
  # raw runs before Mihomo's terminating mangle/TPROXY target.
  ensure_jump raw PREROUTING -i "$lan" OP7_TRAFFIC_UP
  ensure_jump mangle POSTROUTING -o "$lan" OP7_TRAFFIC_DOWN
  ensure_jump mangle INPUT -i "$wan" OP7_TRAFFIC_LOCAL_IN
  ensure_jump mangle OUTPUT -o "$wan" OP7_TRAFFIC_LOCAL_OUT
  for chain in OP7_TRAFFIC_LOCAL_IN OP7_TRAFFIC_LOCAL_OUT; do
    "$IPT" -w 2 -t mangle -C "$chain" -j RETURN 2>/dev/null ||
      "$IPT" -w 2 -t mangle -A "$chain" -j RETURN
  done
  # Only add rules; active counters are never flushed when clients change.
  awk -v lan="$lan" '
    function valid(ip, a,n,i) {
      n=split(ip,a,"."); if(n!=4) return 0
      for(i=1;i<=4;i++) if(a[i]!~/^[0-9]+$/ || a[i]>255) return 0
      return 1
    }
    FILENAME=="/proc/net/arp" {if($6==lan && valid($1)) seen[$1]=1; next}
    {if(valid($3)) seen[$3]=1}
    END {for(ip in seen) print ip}
  ' /proc/net/arp "$HOME_DIR/router-data/dnsmasq/dnsmasq.leases" > "$BASE/runtime/traffic-ips"
  for direction in up down; do
    if [ "$direction" = up ]; then
      table=raw chain=OP7_TRAFFIC_UP match=-s
    else
      table=mangle chain=OP7_TRAFFIC_DOWN match=-d
    fi
    "$IPT" -w 2 -t "$table" -S "$chain" > "$BASE/runtime/traffic-rules"
    awk 'FNR==NR {if($1=="-A") {ip=$4; sub(/\/32$/,"",ip); seen[ip]=1}; next}
      !seen[$1] {print $1}' "$BASE/runtime/traffic-rules" "$BASE/runtime/traffic-ips" > "$BASE/runtime/traffic-missing"
    while IFS= read -r ip; do
      "$IPT" -w 2 -t "$table" -A "$chain" "$match" "$ip/32" -j RETURN
    done < "$BASE/runtime/traffic-missing"
  done
}
while [ -f "$BASE/armed" ]; do
  interfaces="$(cat "$STATE/active-interfaces" 2>/dev/null || true)"
  set -- $interfaces
  if [ "$#" -ne 3 ]; then sleep 5; continue; fi
  lan="$2" wan="$3"
  case "$lan$wan" in *[!a-zA-Z0-9_.:-]*|'') sleep 5; continue ;; esac
  if [ "$last_interfaces" != "$interfaces" ]; then
    # An interface change needs a fresh series. Remove only this sampler's
    # jumps; leave every other subsystem's chains untouched.
    if [ -n "$last_interfaces" ]; then
      set -- $last_interfaces
      "$IPT" -w 2 -t raw -D PREROUTING -i "$2" -j OP7_TRAFFIC_UP 2>/dev/null || true
      "$IPT" -w 2 -t mangle -D POSTROUTING -o "$2" -j OP7_TRAFFIC_DOWN 2>/dev/null || true
      "$IPT" -w 2 -t mangle -D INPUT -i "$3" -j OP7_TRAFFIC_LOCAL_IN 2>/dev/null || true
      "$IPT" -w 2 -t mangle -D OUTPUT -o "$3" -j OP7_TRAFFIC_LOCAL_OUT 2>/dev/null || true
    fi
    epoch="$boot-$(date +%s)-$$"
    last_interfaces="$interfaces"
    printf '%s\n' "$interfaces" > "$BASE/runtime/traffic-interfaces"
  fi
  reconcile
  # The native reader uses read-only getsockopt and wakes once per 5 seconds.
  # It returns on new clients, lost jumps, interface changes, or after 5 minutes.
  "$BASE/traffic-collector" "$epoch" "$wan" "$lan" "$owner"
  sleep 1
done
