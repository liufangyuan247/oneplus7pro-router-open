"""Android shell tests with fake commands and private state, never live rules."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest


@unittest.skipUnless(Path('/system/bin/sh').exists(), 'Android shell required')
class NetfilterRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = Path(__file__).resolve().parents[1] / 'router-network.sh'
        self.tool = self.root / 'iptables'
        self.tool.write_text('''#!/system/bin/sh
printf '%s\\n' "$*" >> "$FIXTURE/calls"
[ "$1:$2" = '-w:2' ] || exit 90
shift 2
case " $* " in
  *' -C '*|*' -S '*)
    case "$SCENARIO:$*" in
      busy:*) exit 4 ;;
      missing:*FORWARD*) exit 1 ;;
      chain-busy:*' -S '*) exit 4 ;;
      chain-busy:*) exit 1 ;;
      second-busy:*POSTROUTING*) exit 4 ;;
      recover:*FORWARD*) [ -f "$FIXTURE/recovered" ] || exit 4 ;;
      transient-write:*) exit 1 ;;
    esac
    exit 0 ;;
  *)
    printf '%s\\n' "$*" >> "$FIXTURE/writes"
    [ "$SCENARIO" != transient-write ] || exit 4
    exit 0 ;;
esac
''')
        self.tool.chmod(0o700)
        (self.root / 'runtime').mkdir()
        self.header = '''set -eu
export ROUTER_NETWORK_SOURCE_ONLY=1
. "$MANAGER"
BASE="$FIXTURE"
RUNTIME="$FIXTURE/runtime"
LOG="$FIXTURE/network.log"
ACTIVE="$FIXTURE/active"
ARMED="$FIXTURE/armed"
MANAGER_LOCK="$FIXTURE/manager.lock"
IPTABLES="$FIXTURE/iptables"
IP6TABLES="$FIXTURE/iptables"
'''

    def tearDown(self):
        self.tmp.cleanup()

    def shell(self, body, scenario='healthy'):
        return subprocess.run(['/system/bin/sh', '-c', self.header + body],
                              env={**os.environ, 'MANAGER': str(self.source),
                                   'FIXTURE': str(self.root), 'SCENARIO': scenario},
                              capture_output=True, text=True, timeout=8)

    def assert_no_writes(self):
        self.assertFalse((self.root / 'writes').exists())

    def test_unavailable_is_distinct_from_missing_and_healthy(self):
        for scenario, expected, health in [('healthy', 0, 'active'), ('missing', 1, 'inactive'),
                                           ('busy', 4, 'unavailable'), ('second-busy', 4, 'unavailable')]:
            with self.subTest(scenario=scenario):
                result = self.shell('rc=0; firewall_ready || rc=$?; echo "$rc"; firewall_health\n', scenario)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [str(expected), health])
        self.assert_no_writes()

    def test_guard_busy_never_creates_or_flushes_chains(self):
        result = self.shell('''rc=0; apply_ethernet_dhcp_guard || rc=$?; [ "$rc" = 4 ]
rc=0; apply_android_dns_guard || rc=$?; [ "$rc" = 4 ]
''', 'busy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_writes()

    def test_unknown_chain_state_does_not_insert_a_hook(self):
        result = self.shell('rc=0; ensure_jump filter FORWARD OP7_FORWARD || rc=$?; [ "$rc" = 4 ]\n', 'chain-busy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_writes()

    def test_ipv6_uses_the_same_wait_and_error_handling(self):
        result = self.shell('rc=0; ensure_jump6 filter FORWARD OP7_FORWARD || rc=$?; [ "$rc" = 4 ]\n', 'busy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_writes()

    def test_failed_mutation_returns_before_more_writes(self):
        result = self.shell('rc=0; apply_ethernet_dhcp_guard || rc=$?; [ "$rc" = 4 ]\n', 'transient-write')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'writes').read_text().splitlines(), ['-t filter -N OP7_OUTPUT'])

    def test_tproxy_unavailable_state_preserves_existing_policy(self):
        result = self.shell('''remove_mihomo_tproxy_policy() { echo unexpected >> "$FIXTURE/writes"; }
rc=0; apply_mihomo_tproxy_policy eth1 || rc=$?; [ "$rc" = 4 ]
desired_data_plane_state() { echo mihomo; }
ensure_mihomo_internal_policy() { :; }
sync_mihomo_lan_policy() { :; }
mihomo_tproxy_listener_ready() { return 0; }
ensure_dnsmasq() { echo unexpected >> "$FIXTURE/writes"; }
rc=0; reconcile_lan_data_plane eth1 || rc=$?; [ "$rc" = 4 ]
''', 'busy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_no_writes()

    def daemon_fixture(self):
        # Every networking/process helper is a private fake. The actual daemon
        # loop and netfilter checks exercise the original set -e behavior.
        return '''mkdir -p "$MANAGER_LOCK"
echo $$ > "$MANAGER_LOCK/pid"
touch "$ACTIVE" "$ARMED"
echo 'eth0 eth1 ppp0' > "$RUNTIME/interfaces"
acquire_manager_lock() { return 0; }
release_manager_lock() { :; }
trim_runtime_logs() { :; }
cleanup_legacy_proxy_artifacts() { :; }
adopt_dnsmasq() { :; }
managed_dnsmasq_alive() { return 1; }
load_config() { return 0; }
resolve_wan_iface() { echo eth0; }
resolve_lan_iface() { echo eth1; }
ensure_link_up() { :; }
has_carrier() { return 0; }
ipv4_address_present() { return 0; }
start_ppp() { :; }
find_ppp() { echo ppp0; }
record_pppoe_backend_success() { return 0; }
activate_router() { echo activate >> "$FIXTURE/activations"; }
round=0
sleep() {
  round=$((round + 1))
  touch "$FIXTURE/recovered"
  [ "$round" -lt 3 ] || exit 0
}
daemon
'''

    def test_daemon_survives_busy_guards_without_activation(self):
        result = self.shell(self.daemon_fixture(), 'busy')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'activations').exists())
        self.assert_no_writes()
        text = (self.root / 'network.log').read_text()
        self.assertEqual(text.count('reconciliation deferred'), 1, text)

    def test_daemon_recovers_after_busy_firewall_check_without_rebuild(self):
        result = self.shell(self.daemon_fixture(), 'recover')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'activations').exists())
        self.assert_no_writes()
        self.assertFalse((self.root / 'runtime/firewall-deferred').exists())
        text = (self.root / 'network.log').read_text()
        self.assertIn('reconciliation deferred', text)
        self.assertIn('checks recovered', text)

    def test_genuinely_missing_hook_still_enters_repair(self):
        result = self.shell(self.daemon_fixture(), 'missing')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'activations').exists())

    def test_preflight_keeps_live_runtime_configuration_unchanged(self):
        runtime = self.root / 'runtime'
        for name in ('dnsmasq.conf', 'dnsmasq-static-hosts', 'pppd.options'):
            (runtime / name).write_text('existing-' + name)
        result = self.shell('''load_config() { :; }
IP=/system/bin/true
TC=$IP; DNSMASQ=$IP; PPPOE=$IP; PPPD=$IP; CURL=$IP; GAWK=$IP; SS=$IP
resolve_wan_iface() { echo eth0; }
resolve_lan_iface() { echo eth1; }
write_dnsmasq_config() {
  [ "$DNSMASQ_CONFIG_VALIDATE_ONLY" = 1 ] || return 1
  echo candidate > "$RUNTIME/dnsmasq.conf"
  write_static_hosts_runtime
}
select_pppoe_backend() { echo userspace; }
write_ppp_options() { echo dummy > "$PPPD_OPTIONS"; }
mihomo_mode() { echo rule; }
validate
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ('dnsmasq.conf', 'dnsmasq-static-hosts', 'pppd.options'):
            self.assertEqual((runtime / name).read_text(), 'existing-' + name)
        self.assertFalse(list(self.root.glob('.validate.*')))

    def test_activator_checks_identity_without_requiring_final_nul(self):
        tool = self.source.parent / 'activate-staged-router-fix.sh'
        if not tool.exists():
            tool = Path(__file__).resolve().parents[3] / 'tools/android/activate-staged-router-fix.sh'
        functions = tool.read_text().split('pppd_before=', 1)[0]
        functions = functions.replace('BASE=/data/adb/router-network', 'BASE="$FIXTURE"')
        functions = functions.replace('"/proc/$pid/cmdline"', '"$FIXTURE/cmdline"')
        shell = '''set -- fixture-hash
''' + functions + '''
process_alive() { [ ! -f "$FIXTURE/signalled" ]; }
stat() { echo 0; }
kill() { echo "$*" >> "$FIXTURE/signals"; touch "$FIXTURE/signalled"; }
stop_pidfile_process "$SUPERVISOR_PID"
'''
        for suffix, correct in [(b'', True), (bytes([0]), True), (b'', False)]:
            with self.subTest(final_nul=bool(suffix), correct=correct):
                for name in ('signals', 'signalled'):
                    (self.root / name).unlink(missing_ok=True)
                (self.root / 'supervisor.pid').write_text('4242')
                args = [b'/system/bin/sh', b'/data/adb/service.d/22-router-network.sh',
                        b'supervise' if correct else b'unrelated']
                (self.root / 'cmdline').write_bytes(bytes([0]).join(args) + suffix)
                result = subprocess.run(['/system/bin/sh', '-c', shell],
                                        env={**os.environ, 'FIXTURE': str(self.root)},
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode == 0, correct, result.stderr)
                if correct:
                    self.assertEqual((self.root / 'signals').read_text().strip(), '-TERM 4242')
                else:
                    self.assertFalse((self.root / 'signals').exists())


if __name__ == '__main__':
    unittest.main()
