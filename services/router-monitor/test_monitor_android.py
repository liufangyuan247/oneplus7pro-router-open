"""Android acceptance tests. Live tests are read-only; fault tests require a
different network namespace and change only their own dummy interfaces/chains.
Run as root with an explicit candidate, never by stopping production services.
"""
import argparse
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest

parser = argparse.ArgumentParser()
parser.add_argument('--binary', type=Path, required=True)
parser.add_argument('--manager', type=Path, required=True)
parser.add_argument('--isolated-from')
options, remaining = parser.parse_known_args()
if options.isolated_from and Path('/system/bin/getprop').exists():
    parser.error('Network fault tests are forbidden on the physical Android router; use offline state fixtures or a dedicated lab device.')
HOME = Path('/data/data/com.termux/files/home')
PRODUCTION = Path('/data/adb/router-network')
PREFIX = HOME.parent / 'usr'


def run(*args):
    args=list(map(str,args))
    if Path(args[0]).name in ('iptables','ip6tables'):
        args[1:1]=['-w','5']
    result=subprocess.run(args,capture_output=True,text=True,timeout=12)
    if result.returncode:
        raise RuntimeError('Fixture command failed: '+result.stderr[:600])
    return result.stdout


class Reader:
    def __init__(self, process):
        self.process = process
        self.selector = selectors.DefaultSelector()
        self.selector.register(process.stdout, selectors.EVENT_READ)
        self.buffer = b''

    def line(self, timeout=8):
        end = time.monotonic()+timeout
        while b'\n' not in self.buffer:
            if not self.selector.select(max(0, end-time.monotonic())):
                raise TimeoutError('Monitor protocol timed out')
            raw = os.read(self.process.stdout.fileno(), 8192)
            if not raw:
                detail = Path(self.process.error_path).read_text(errors='replace')[-1500:] if hasattr(self.process, 'error_path') else ''
                raise EOFError('Monitor closed protocol: '+detail)
            self.buffer += raw
        raw, self.buffer = self.buffer.split(b'\n', 1)
        return raw.decode()

    def event(self, timeout=8):
        end = time.monotonic()+timeout
        while time.monotonic() < end:
            line = self.line(end-time.monotonic())
            if line == 'HEARTBEAT 1':
                continue
            return line
        raise TimeoutError('No state event')


class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() != 0:
            raise RuntimeError('Root required for read-only kernel table inspection')
        cls.isolated = bool(options.isolated_from)
        if cls.isolated:
            if os.readlink('/proc/self/ns/net') == options.isolated_from:
                raise RuntimeError('Refusing network faults in the original namespace')
            run(PREFIX/'bin/ip', 'link', 'set', 'lo', 'up')
            for name, address in [('ethcheck0', '192.168.1.2/24'), ('ethcheck1', '192.168.2.1/24'), ('pppcheck0', '203.0.113.2/32')]:
                run(PREFIX/'bin/ip', 'link', 'add', name, 'type', 'dummy')
                run(PREFIX/'bin/ip', 'link', 'set', name, 'up')
                run(PREFIX/'bin/ip', 'addr', 'add', address, 'dev', name)
            run(PREFIX/'bin/ip', 'route', 'add', 'default', 'dev', 'pppcheck0', 'table', '100')
            run(PREFIX/'bin/ip', 'route', 'add', '192.168.2.0/24', 'dev', 'ethcheck1', 'src', '192.168.2.1', 'table', '100')
            run(PREFIX/'bin/ip', 'route', 'add', '192.168.1.0/24', 'dev', 'ethcheck0', 'src', '192.168.1.2', 'table', '100')
            run(PREFIX/'bin/ip', '-4', 'route', 'add', 'default', 'dev', 'pppcheck0', 'metric', '50')
            run(PREFIX/'bin/ip', '-6', 'route', 'add', 'default', 'dev', 'pppcheck0', 'metric', '50')
            run(PREFIX/'bin/ip', 'rule', 'add', 'priority', '9000', 'lookup', '100')
            run(PREFIX/'bin/ip', 'rule', 'add', 'priority', '5000', 'from', '192.168.2.0/24', 'lookup', '2022')
            for family, table, chain, hook in [('iptables', 'filter', 'OP7_INPUT', 'INPUT'), ('iptables', 'filter', 'OP7_FORWARD', 'FORWARD'), ('iptables', 'filter', 'OP7_OUTPUT', 'OUTPUT'), ('iptables', 'nat', 'OP7_DNS_OUTPUT', 'OUTPUT'), ('iptables', 'nat', 'OP7_POSTROUTING', 'POSTROUTING'), ('iptables', 'mangle', 'OP7_TPROXY', 'PREROUTING'), ('ip6tables', 'filter', 'OP7_INPUT', 'INPUT'), ('ip6tables', 'filter', 'OP7_FORWARD', 'FORWARD')]:
                run(PREFIX/'bin'/family, '-t', table, '-N', chain)
                run(PREFIX/'bin'/family, '-t', table, '-A', chain, '-j', 'RETURN')
                run(PREFIX/'bin'/family, '-t', table, '-A', hook, '-j', chain)
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"mode":"rule"}')
                def log_message(self, *args):
                    pass
            cls.controller = ThreadingHTTPServer(('127.0.0.1', 9091), Handler)
            cls.thread = threading.Thread(target=cls.controller.serve_forever, daemon=True)
            cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if cls.isolated:
            cls.controller.shutdown()
            cls.controller.server_close()

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix='router-native-test-', dir='/data/local/tmp'))
        self.addCleanup(self.cleanup)
        self.base = self.folder/'base'
        (self.base/'runtime').mkdir(parents=True)
        (self.base/'config').write_text('PROXY_ENABLED=1\n')
        for name in ['armed', 'active']:
            (self.base/name).touch()
        for name in ['pppd.pid', 'dnsmasq.pid', 'runtime/interfaces', 'runtime/lan-data-plane', 'runtime/dnsmasq-policy', 'runtime/pppoe-backend']:
            if (PRODUCTION/name).exists():
                shutil.copyfile(PRODUCTION/name, self.base/name)
        self.net = Path('/sys/class/net')
        if self.isolated:
            self.net = self.folder/'net'
            (self.base/'runtime/interfaces').write_text('ethcheck0 ethcheck1 pppcheck0\n')
            for link in json.loads(run(PREFIX/'bin/ip', '-j', 'link', 'show')):
                if link['ifname'] == 'lo':
                    continue
                p = self.net/link['ifname']
                p.mkdir(parents=True)
                for key, value in {'ifindex': str(link['ifindex']), 'address': link.get('address', ''), 'carrier': '1', 'flags': '0x1003'}.items():
                    (p/key).write_text(value)
        self.children = []

    def cleanup(self):
        for p in getattr(self, 'children', []):
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)
            for stream in [p.stdin, p.stdout, p.stderr]:
                if stream is not None and not stream.closed:
                    stream.close()
        if self.folder.parent != Path('/data/local/tmp') or not self.folder.name.startswith('router-native-test-'):
            raise RuntimeError('Unsafe fixture cleanup path')
        shutil.rmtree(self.folder)

    def watch(self):
        err = (self.folder/'native.stderr').open('wb')
        self.addCleanup(err.close)
        p = subprocess.Popen([str(options.binary), 'watch', '--base', str(self.base), '--net-class', str(self.net), '--parent', str(os.getpid())], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err)
        self.children.append(p)
        p.error_path = self.folder/'native.stderr'
        reader = Reader(p)
        self.assertEqual(reader.line(), 'READY 1')
        self.arm(p, reader)
        return p, reader

    def arm(self, process, reader):
        process.stdin.write(b'ARM\n')
        process.stdin.flush()
        self.assertEqual(reader.event(), 'ARMED 1')

    def test_kernel_denies_fork_and_exec(self):
        self.assertEqual(run(options.binary, 'self-test-fork-denial').strip(), 'KERNEL_FORK_EXEC_DENIAL_OK')

    def test_stable_state_has_no_repairs_or_children(self):
        p, reader = self.watch()
        before = Path(f'/proc/{p.pid}/stat').read_text().rsplit(') ', 1)[1].split()
        deadline = time.monotonic()+12
        while time.monotonic() < deadline:
            self.assertEqual(reader.line(4), 'HEARTBEAT 1')
        after = Path(f'/proc/{p.pid}/stat').read_text().rsplit(') ', 1)[1].split()
        ticks = int(after[11])+int(after[12])-int(before[11])-int(before[12])
        self.assertLess(ticks, 20, 'Native monitor exceeded idle CPU budget')
        status = Path(f'/proc/{p.pid}/status').read_text()
        self.assertIn('NoNewPrivs:\t1', status)
        self.assertIn('Seccomp:\t2', status)
        self.assertIn('Threads:\t1', status)
        child_list = Path(f'/proc/{p.pid}/task/{p.pid}/children')
        if child_list.exists():
            self.assertEqual(child_list.read_text().strip(), '')
        self.assertEqual(int(after[13])+int(after[14]), 0)
        self.assertNotIn('/data/data/com.termux/files/usr/lib/', Path(f'/proc/{p.pid}/maps').read_text())

    def test_config_and_process_marker_changes_are_detected(self):
        p, reader = self.watch()
        (self.base/'config').write_text('PROXY_ENABLED=0\n')
        self.assertEqual(reader.event(), 'EVENT configuration')
        self.arm(p, reader)
        (self.base/'dnsmasq.pid').unlink()
        self.assertEqual(reader.event(), 'EVENT not-ready')

    def test_protocol_eof_exits_monitor(self):
        p, _ = self.watch()
        p.stdin.close()
        self.assertEqual(p.wait(timeout=3), 0)

    def test_shell_coprocess_loss_and_stall_resume_legacy(self):
        if self.isolated:
            self.skipTest('Shell fixture uses production network for its read-only probe')
        for fault in [signal.SIGKILL, signal.SIGSTOP]:
            with self.subTest(fault=fault):
                marker = self.folder/('child-'+str(fault))
                script = ('set -eu\nexport ROUTER_NETWORK_SOURCE_ONLY=1\n. "$1"\n'
                          'BASE="$2"; LOG="$2/test.log"; NATIVE_MONITOR="$3"\n'
                          'native_monitor_start\nprintf "%s\\n" "$NATIVE_MONITOR_PID" > "$4"\n'
                          'if native_monitor_wait; then echo UNEXPECTED_EVENT; else echo LEGACY_FALLBACK; fi\n'
                          'native_monitor_start\necho NATIVE_RESTARTED\nnative_monitor_stop\n')
                p = subprocess.Popen(['/system/bin/sh', '-c', script, 'fixture', str(options.manager), str(self.base), str(options.binary), str(marker)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.children.append(p)
                deadline = time.monotonic()+5
                while (not marker.exists() or not marker.read_text().strip()) and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue(marker.is_file())
                pid = int(marker.read_text())
                self.assertEqual(os.readlink(f'/proc/{pid}/exe'), str(options.binary))
                time.sleep(.5)
                os.kill(pid, fault)
                stdout, stderr = p.communicate(timeout=11)
                self.assertEqual(p.returncode, 0, stderr.decode(errors='replace'))
                self.assertIn(b'LEGACY_FALLBACK', stdout)
                self.assertNotIn(b'UNEXPECTED_EVENT', stdout)
                self.assertIn(b'NATIVE_RESTARTED', stdout)

    def test_route_address_and_owned_firewall_drift(self):
        if not self.isolated:
            self.skipTest('Fault injection requires a separate network namespace')
        p, reader = self.watch()
        run(PREFIX/'bin/ip', 'route', 'del', 'default', 'table', '100')
        self.assertIn(reader.event(), ['EVENT route', 'EVENT not-ready'])
        run(PREFIX/'bin/ip', 'route', 'add', 'default', 'dev', 'pppcheck0', 'table', '100')
        self.arm(p, reader)
        run(PREFIX/'bin/ip', 'addr', 'del', '192.168.2.1/24', 'dev', 'ethcheck1')
        self.assertIn(reader.event(), ['EVENT route', 'EVENT not-ready'])
        run(PREFIX/'bin/ip', 'addr', 'add', '192.168.2.1/24', 'dev', 'ethcheck1')
        self.arm(p, reader)
        run(PREFIX/'bin/iptables', '-I', 'OP7_INPUT', '1', '-j', 'DROP')
        try:
            self.assertEqual(reader.event(), 'EVENT not-ready')
        finally:
            run(PREFIX/'bin/iptables', '-D', 'OP7_INPUT', '1')
        self.arm(p, reader)
        run(PREFIX/'bin/iptables', '-I', 'OP7_INPUT', '1', '-s', '192.0.2.254/32', '-j', 'DROP')
        try:
            self.assertEqual(reader.event(), 'EVENT firewall')
        finally:
            run(PREFIX/'bin/iptables', '-D', 'OP7_INPUT', '1')
        self.arm(p, reader)
        run(PREFIX/'bin/tc', 'qdisc', 'add', 'dev', 'pppcheck0', 'root', 'fq_codel')
        self.assertEqual(reader.event(), 'EVENT route')
        run(PREFIX/'bin/tc', 'qdisc', 'del', 'dev', 'pppcheck0', 'root')

    def test_unrelated_boundary_rules_do_not_wake_repair(self):
        if not self.isolated:
            self.skipTest('Fault injection requires a separate network namespace')
        p, reader = self.watch()
        run(PREFIX/'bin/iptables', '-N', 'OP7_SECURITY')
        run(PREFIX/'bin/iptables', '-A', 'OP7_SECURITY', '-j', 'RETURN')
        deadline = time.monotonic()+7
        while time.monotonic() < deadline:
            self.assertEqual(reader.line(4), 'HEARTBEAT 1')
        run(PREFIX/'bin/iptables', '-F', 'OP7_SECURITY')
        run(PREFIX/'bin/iptables', '-X', 'OP7_SECURITY')


if __name__ == '__main__':
    unittest.main(argv=[__file__, *remaining], verbosity=2)
