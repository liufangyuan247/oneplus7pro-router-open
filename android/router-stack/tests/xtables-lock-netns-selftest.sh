#!/system/bin/sh
# All kernel rules and the deliberately held lock belong to a private fixture.
set -eu
: "${ROUTER_NETWORK_TEST_MANAGER:?set candidate path}"
: "${ROUTER_ORIGINAL_NETNS:?set original network namespace}"
[ "$(readlink /proc/self/ns/net)" != "$ROUTER_ORIGINAL_NETNS" ] || {
  echo 'Refusing to test locks in the original network namespace' >&2
  exit 2
}
TEST_ROOT="$(mktemp -d /data/local/tmp/router-xtables-test.XXXXXX)"
holder=''
cleanup() {
  touch "$TEST_ROOT/release"
  [ -z "$holder" ] || wait "$holder" 2>/dev/null || true
  case "$TEST_ROOT" in /data/local/tmp/router-xtables-test.*) rm -rf "$TEST_ROOT" ;; esac
}
trap cleanup EXIT INT TERM
export XTABLES_LOCKFILE="$TEST_ROOT/xtables.lock"
export ROUTER_NETWORK_SOURCE_ONLY=1
. "$ROUTER_NETWORK_TEST_MANAGER"

ipt -N OP7_FORWARD
ipt -A FORWARD -j OP7_FORWARD
ipt -t nat -N OP7_POSTROUTING
ipt -t nat -A POSTROUTING -j OP7_POSTROUTING
firewall_ready
# Refuse to hold any lock unless the binary honored our separate lock path.
[ -f "$XTABLES_LOCKFILE" ] || { echo 'Custom lock path unsupported' >&2; exit 2; }
before_filter="$(ipt -S)"
before_nat="$(ipt -t nat -S)"
before_routes="$("$IP" rule show)"
(
  exec 0<"$XTABLES_LOCKFILE"
  /system/bin/flock -n 0 || exit 1
  touch "$TEST_ROOT/locked"
  ticks=0
  while [ ! -f "$TEST_ROOT/release" ] && [ "$ticks" -lt 300 ]; do
    sleep 0.1
    ticks=$((ticks + 1))
  done
) &
holder=$!
ticks=0
while [ ! -f "$TEST_ROOT/locked" ] && [ "$ticks" -lt 30 ]; do
  sleep 0.1; ticks=$((ticks + 1))
done
[ -f "$TEST_ROOT/locked" ]
for check in firewall_ready apply_ethernet_dhcp_guard apply_android_dns_guard; do
  rc=0; "$check" || rc=$?
  [ "$rc" = 4 ] || { echo "Expected lock unavailable from $check, got $rc" >&2; exit 1; }
done
rc=0; apply_mihomo_tproxy_policy testlan0 || rc=$?
[ "$rc" = 4 ]
touch "$TEST_ROOT/release"
wait "$holder"
holder=''
firewall_ready
[ "$before_filter" = "$(ipt -S)" ]
[ "$before_nat" = "$(ipt -t nat -S)" ]
[ "$before_routes" = "$("$IP" rule show)" ]
echo XTABLES_LOCK_NETNS_TEST_OK
