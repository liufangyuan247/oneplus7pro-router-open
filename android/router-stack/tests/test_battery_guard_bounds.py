"""Run on Android: procfs readers and power nodes are temporary fixtures only.

The controllers' startup and control loops are never executed by these tests.
"""
from pathlib import Path
import os
import re
import shlex
import signal
import subprocess
import tempfile
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1]
ANDROID = Path('/system/bin/sh').is_file()
SCRIPTS = ('battery-guard.sh', 'battery-guard-watchdog.sh')


def function(text, name):
    match = re.search(r'^' + re.escape(name) + r'\(\) \{\n.*?^\}', text, re.M | re.S)
    if not match:
        raise AssertionError('Missing shell function: ' + name)
    return match[0]


@unittest.skipUnless(ANDROID, 'Android system shell/timeout required; no production state is modified')
class BatteryGuardBoundsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='battery-guard-bounds-')
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.proc = self.root / 'proc'
        self.cmdline = self.proc / '1234/cmdline'
        self.cmdline.parent.mkdir(parents=True)
        self.env = {'PATH': '/system/bin', 'HOME': str(self.root)}

    def run_shell(self, text, timeout=6):
        process = subprocess.Popen(['/system/bin/sh', '-c', text], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=self.env, start_new_session=True)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            self.fail('A fixture procfs read exceeded its bounded deadline')
        return process.returncode, stdout.decode(errors='replace'), stderr.decode(errors='replace')

    def probe(self, script, identity='1234', reader=None):
        source = (SOURCE / script).read_text()
        probe = function(source, 'process_matches').replace('/proc/', str(self.proc) + '/')
        if reader is not None:
            probe = probe.replace('/system/bin/tr', shlex.quote(str(reader)))
        needle = '/data/adb/service.d/30-battery-guard.sh'
        arguments = [identity] if script == 'battery-guard.sh' else [identity, needle]
        return self.run_shell(probe + '\nprocess_matches ' + shlex.join(arguments))

    def test_exact_live_controller_and_nonmatching_process(self):
        for script in SCRIPTS:
            with self.subTest(script=script):
                self.cmdline.write_bytes(b'/system/bin/sh\0/data/adb/service.d/30-battery-guard.sh\0')
                self.assertEqual(self.probe(script)[0], 0)
                self.cmdline.write_bytes(b'/system/bin/sh\0/unrelated-program\0')
                self.assertNotEqual(self.probe(script)[0], 0)

    def test_invalid_and_missing_process_ids_fail_without_a_reader(self):
        for script in SCRIPTS:
            for identity in ('', '../1234', '1234;echo', 'abc', '9999'):
                with self.subTest(script=script, identity=identity):
                    self.assertNotEqual(self.probe(script, identity)[0], 0)

    def test_hung_reader_is_killed_and_partial_matching_output_is_rejected(self):
        reader = self.root / 'hung-reader'
        # Ignore TERM across exec so this exercises timeout's final KILL, not
        # merely an ordinary sleep finishing. It consumes no CPU while waiting.
        reader.write_text("#!/system/bin/sh\ntrap '' TERM\nprintf '/data/adb/service.d/30-battery-guard.sh'\nexec /system/bin/sleep 30\n")
        reader.chmod(0o700)
        self.cmdline.write_bytes(b'fixture')
        for script in SCRIPTS:
            with self.subTest(script=script):
                started = time.monotonic()
                result = self.probe(script, reader=reader)
                self.assertNotEqual(result[0], 0, result)
                self.assertLess(time.monotonic() - started, 5)

    def telemetry(self, missing_usb=False):
        source = (SOURCE / 'battery-guard.sh').read_text()
        start = source.index('      read_value /sys/class/power_supply/battery/current_now;')
        stop = source.index('\n    fi\n    telemetry_counter=', start)
        block = source[start:stop]
        supplies = self.root / 'supplies'
        readings = {'battery/current_now': '0', 'battery/voltage_now': '3806000',
                    'battery/temp': '300', 'battery/status': 'Not charging',
                    'battery/charge_counter': '1123999'}
        if not missing_usb:
            readings.update({'usb/online': '1', 'usb/real_type': 'USB_PD',
                             'usb/voltage_now': '4843', 'usb/voltage_max': '5000000',
                             'usb/current_max': '1450000', 'usb/input_current_settled': '1450000',
                             'usb/pd_active': '1', 'usb/pd_current_max': '2000000'})
        for name, content in readings.items():
            path = supplies / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content + '\n')
        uptime = self.root / 'uptime'
        uptime.write_text('12345.67 23456.89\n')
        block = block.replace('/sys/class/power_supply/', str(supplies) + '/')
        block = block.replace('/proc/uptime', str(uptime))
        result = self.run_shell(function(source, 'read_value') + '\ncapacity=35; present=1; current=1\n' + block)
        self.assertEqual(result[0], 0, result)
        self.assertEqual(result[2], '', result)
        # No sysfs writes or control-loop execution occur even in the fixtures.
        for name, content in readings.items():
            self.assertEqual((supplies / name).read_text(), content + '\n')
        return dict(re.findall(r'([A-Za-z_]+)=([^\s]+)', result[1]))

    def test_telemetry_preserves_raw_voltage_and_limits_without_inventing_power(self):
        fields = self.telemetry()
        expected = {'capacity': '35', 'usb': '1', 'op_disable_charge': '1',
                    'current_now': '0', 'voltage_now': '3806000', 'temp': '300',
                    'battery_status': 'Not_charging', 'charge_counter': '1123999',
                    'usb_online': '1', 'usb_type': 'USB_PD', 'usb_voltage_now_raw': '4843',
                    'usb_voltage_max': '5000000', 'usb_current_max': '1450000',
                    'usb_input_current_settled': '1450000', 'usb_pd_active': '1',
                    'usb_pd_current_max': '2000000'}
        for name, value in expected.items():
            self.assertEqual(fields[name], value)
        self.assertNotIn('input_power', fields)

    def test_unsupported_usb_sensors_are_unknown_and_do_not_change_charge_policy(self):
        fields = self.telemetry(missing_usb=True)
        self.assertEqual(fields['usb_online'], 'unknown')
        self.assertEqual(fields['usb_voltage_now_raw'], 'unknown')
        self.assertEqual(fields['usb_current_max'], 'unknown')
        self.assertEqual(fields['op_disable_charge'], '1')

    def test_source_shell_syntax(self):
        for script in SCRIPTS:
            result = subprocess.run(['/system/bin/sh', '-n', str(SOURCE / script)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
