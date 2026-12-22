"""On-device semantic tests using private fake services; no production control."""
from pathlib import Path
import os
import signal
import subprocess
import tempfile
import time
import unittest


@unittest.skipUnless(Path('/system/bin/sh').exists(), 'Android system shell required')
class HealthMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.prefix = self.root / 'prefix'
        self.services = self.home / 'router-stack/services'
        self.state = self.home / 'router-data/health'
        for p in (self.prefix / 'bin', self.home / 'router-stack/bin', self.state):
            p.mkdir(parents=True)
        for name in ('cpa', 'aria2'):
            p = self.services / name / 'supervise'
            p.mkdir(parents=True)
            self.wanted(name, 117)
        for name, body in {
            'curl': 'case "$*" in *--version*) [ ! -f "$FIXTURE_ROOT/broken" ]; exit $?;; esac\n[ ! -f "$FIXTURE_ROOT/request-failure" ] || exit 22\ncat "$FIXTURE_ROOT/reply"\n',
            'sv': 'echo called >> "$FIXTURE_ROOT/control.log"\n[ ! -f "$FIXTURE_ROOT/restart-failure" ]\n',
        }.items():
            p = self.prefix / 'bin' / name
            p.write_text('#!/system/bin/sh\n' + body)
            p.chmod(0o700)
        guard = self.home / 'router-stack/bin/termux-service-guard'
        guard.write_text('#!/system/bin/sh\nexit 0\n')
        guard.chmod(0o700)
        self.source = (Path(__file__).resolve().parents[1] / 'healthd.sh').read_text()
        self.source = self.source.replace('PREFIX=/data/data/com.termux/files/usr', 'PREFIX=' + str(self.prefix))
        self.source = self.source.replace('APP_HOME=/data/data/com.termux/files/home', 'APP_HOME=' + str(self.home))
        self.source = self.source.replace('/data/local/router-releases/', str(self.root / 'releases') + '/')
        self.functions = self.source.split('status startup\n', 1)[0]
        (self.root / 'reply').write_text('500')

    def tearDown(self):
        self.tmp.cleanup()

    def wanted(self, name, value):
        status = bytearray(20)
        status[17] = value
        (self.services / name / 'supervise/status').write_bytes(status)

    def run_shell(self, text):
        return subprocess.run(['/system/bin/sh', '-c', text], env={**os.environ, 'FIXTURE_ROOT': str(self.root)}, capture_output=True, timeout=5)

    def test_auth_response_is_alive_but_server_error_is_not(self):
        self.assertNotEqual(self.run_shell(self.functions + "\nhttp_status http://fixture '200 401 403'").returncode, 0)
        (self.root / 'reply').write_text('401')
        self.assertEqual(self.run_shell(self.functions + "\nhttp_status http://fixture '200 401 403'").returncode, 0)

    def test_network_supervisor_uses_native_tools_with_broken_termux_path(self):
        source = (Path(__file__).resolve().parents[1] / '22-router-network.sh').read_text()
        header = source.split('if [ "${1:-}" != supervise ]; then', 1)[0]
        poison = self.root / 'poison'
        poison.mkdir()
        for name in ('timeout', 'sleep', 'date'):
            tool = poison / name
            tool.write_text('#!/system/bin/sh\nexit 127\n')
            tool.chmod(0o700)
        result = subprocess.run(['/system/bin/sh', '-c', header + '\n[ "$TIMEOUT_BIN" = /system/bin/timeout ] && "$TIMEOUT_BIN" -k 1 2 /system/bin/sh -c "sleep 0.01; date +%s"'],
                                env={**os.environ, 'PATH': str(poison)}, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_user_stop_and_maintenance_do_not_probe_or_restart(self):
        marker = self.root / 'unexpected-probe'
        self.wanted('cpa', 100)
        self.assertEqual(self.run_shell(self.functions + '\nprobe cpa /system/bin/touch ' + str(marker)).returncode, 0)
        self.assertFalse(marker.exists())
        self.wanted('cpa', 117)
        p = self.root / 'releases/cpa'
        p.mkdir(parents=True)
        (p / 'pending.json').touch()
        self.run_shell(self.functions + '\nprobe cpa /system/bin/touch ' + str(marker))
        self.assertFalse(marker.exists())

    def test_downloads_are_not_restarted_on_unverifiable_tasks(self):
        self.run_shell(self.functions + '\nprobe aria2 /system/bin/false\nprobe aria2 /system/bin/false\nprobe aria2 /system/bin/false')
        self.assertFalse((self.root / 'control.log').exists())
        self.assertIn('task_safety', (self.state / 'healthd.status').read_text())

    def test_rpc_error_is_not_healthy_http_200(self):
        p = self.home / 'router-data/aria2'
        p.mkdir(parents=True)
        (p / 'aria2.conf').write_text('')
        (self.root / 'reply').write_text('{"error":{"code":1,"message":"unauthorized"}}')
        self.assertNotEqual(self.run_shell(self.functions + '\naria_ready').returncode, 0)

    def test_broken_probe_runtime_does_not_restart_applications(self):
        (self.root / 'broken').touch()
        text = self.source.replace('sleep 25', 'sleep 0').replace('sleep 60', 'break')
        self.assertEqual(self.run_shell(text).returncode, 0)
        self.assertIn('blocked_probe_runtime', (self.state / 'healthd.status').read_text())
        self.assertFalse((self.root / 'control.log').exists())

    def watchdog_source(self):
        source = (Path(__file__).resolve().parents[1] / 'keeper-watchdog.sh').read_text()
        source = source.replace('PREFIX=/data/data/com.termux/files/usr', 'PREFIX=' + str(self.prefix))
        source = source.replace('APP_HOME=/data/data/com.termux/files/home', 'APP_HOME=' + str(self.home))
        source = source.replace('/data/local/router-releases/', str(self.root / 'releases') + '/')
        source = source.replace('sleep 30', 'sleep 0')
        return 'round=0\n' + source.replace('sleep 60', 'round=$((round + 1)); [ "$round" -lt 3 ] || break')

    def test_keeper_watchdog_respects_pause_and_broken_runtime(self):
        service = self.services / 'cpa-usage-keeper/supervise'
        service.mkdir(parents=True)
        self.wanted('cpa-usage-keeper', 117)
        paused = bytearray((service / 'status').read_bytes())
        paused[16] = 1
        (service / 'status').write_bytes(paused)
        (self.root / 'request-failure').touch()
        self.assertEqual(self.run_shell(self.watchdog_source()).returncode, 0)
        self.assertIn('disabled', (self.state / 'keeper-watchdog.status').read_text())
        self.assertFalse((self.root / 'control.log').exists())
        self.wanted('cpa-usage-keeper', 117)
        (self.root / 'broken').touch()
        self.assertEqual(self.run_shell(self.watchdog_source()).returncode, 0)
        self.assertIn('blocked_probe_runtime', (self.state / 'keeper-watchdog.status').read_text())
        self.assertFalse((self.root / 'control.log').exists())

    def test_keeper_watchdog_persists_cooldown_after_failed_restart(self):
        (self.services / 'cpa-usage-keeper/supervise').mkdir(parents=True)
        self.wanted('cpa-usage-keeper', 117)
        (self.root / 'request-failure').touch()
        (self.root / 'restart-failure').touch()
        self.assertEqual(self.run_shell(self.watchdog_source()).returncode, 0)
        self.assertIn('restart_failed', (self.state / 'keeper-watchdog.status').read_text())
        self.assertEqual((self.root / 'control.log').read_text().splitlines(), ['called'])
        self.assertEqual(self.run_shell(self.watchdog_source()).returncode, 0)
        self.assertEqual((self.root / 'control.log').read_text().splitlines(), ['called'])

    def test_native_watchdog_recovers_only_stale_enabled_monitors(self):
        source = (Path(__file__).resolve().parents[1] / '27-router-monitor.sh').read_text()
        core = self.root / 'core'
        core.mkdir()
        source = source.replace('ROOT=/data/adb/router-stack', 'ROOT=' + str(core))
        source = source.replace('RELEASES=/data/local/router-releases', 'RELEASES=' + str(self.root / 'releases'))
        source = source.replace('APP_HOME=/data/data/com.termux/files/home', 'APP_HOME=' + str(self.home))
        source = source.replace('/data/adb/router-network/', str(self.root / 'network') + '/')
        source = source.replace('/data/adb/router-storage.conf', str(self.root / 'no-storage-config'))
        source = source.replace('next_runtime=0', 'next_runtime=2147483647').replace('next_audit=0', 'next_audit=2147483647')
        source = source.replace('started=$(date +%s)', 'started=0').replace('  sleep 30', '  break')
        script = core / 'monitor.sh'
        script.write_text(source)
        lock = core / 'watch.lock'
        lock.touch()
        handles = {}
        try:
            for name in ('healthd', 'cpa-usage-keeper-watchdog', 'cpa'):
                (self.services / name / 'supervise').mkdir(parents=True, exist_ok=True)
                self.wanted(name, 117)
                fifo = self.services / name / 'supervise/control'
                os.mkfifo(fifo)
                handles[name] = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            paused = self.services / 'cpa-usage-keeper-watchdog/supervise/status'
            data = bytearray(paused.read_bytes()); data[16] = 1; paused.write_bytes(data)
            with lock.open('rb') as stream:
                result = subprocess.run(['/system/bin/sh', str(script), '--watch'], stdin=stream, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(os.read(handles['healthd'], 16), b'tc')
            for name in ('cpa-usage-keeper-watchdog', 'cpa'):
                with self.assertRaises(BlockingIOError):
                    os.read(handles[name], 16)
        finally:
            for fd in handles.values():
                os.close(fd)

    def test_slow_readiness_does_not_block_infrastructure_heartbeat(self):
        source = (Path(__file__).resolve().parents[1] / '27-router-monitor.sh').read_text()
        core = self.root / 'core'
        core.mkdir()
        source = source.replace('ROOT=/data/adb/router-stack', 'ROOT=' + str(core))
        source = source.replace('RELEASES=/data/local/router-releases', 'RELEASES=' + str(self.root / 'releases'))
        source = source.replace('APP_HOME=/data/data/com.termux/files/home', 'APP_HOME=' + str(self.home))
        source = source.replace('/data/adb/router-network/', str(self.root / 'network') + '/')
        source = source.replace('/data/adb/router-storage.conf', str(self.root / 'no-storage-config'))
        source = source.replace('/data/local/router-releases/bin/router-release-sandbox', str(core / 'probe'))
        source = source.replace('next_runtime=0', 'next_runtime=2147483647').replace('  sleep 30', '  sleep 1')
        probe = core / 'probe'
        marker = core / 'probe-started'
        probe.write_text('#!/system/bin/sh\ntouch ' + str(marker) + '\nsleep 5\necho \'{"ready":true}\'\n')
        probe.chmod(0o700)
        script = core / 'monitor.sh'
        script.write_text(source)
        lock = core / 'watch.lock'
        lock.touch()
        with lock.open('rb') as stream:
            process = subprocess.Popen(['/system/bin/sh', str(script), '--watch'], stdin=stream,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            status = self.home / 'router-data/admin/monitoring/core.json'
            until = time.monotonic() + 4
            while (not marker.exists() or not status.exists()) and time.monotonic() < until:
                time.sleep(.1)
            self.assertTrue(marker.exists(), 'The deliberately slow probe did not start')
            first = status.stat().st_mtime
            time.sleep(2)
            self.assertGreater(status.stat().st_mtime, first, 'Readiness blocked the supervision heartbeat')
        finally:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
