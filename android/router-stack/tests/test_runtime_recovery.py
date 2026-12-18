"""Android/root tests; every write and package database is in a temporary sandbox."""
from pathlib import Path
import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1]
ANDROID = Path('/system/bin/sh').is_file() and os.geteuid() == 0


@unittest.skipUnless(ANDROID, 'Run on Android as root; all fixtures remain isolated')
class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='runtime-recovery-test-')
        self.root = Path(self.temp.name)
        self.prefix = self.root / 'prefix'
        self.home = self.root / 'home'
        self.kit = self.root / 'kit'
        (self.prefix / 'lib').mkdir(parents=True)
        self.home.mkdir()
        (self.kit / 'lib').mkdir(parents=True)
        self.kit.chmod(0o700)
        self.files = {'libcrypto.so.3': b'baseline-crypto', 'libicuuc.so.78.3': b'baseline-icu'}
        for name, data in self.files.items():
            (self.kit / 'lib' / name).write_bytes(data)
        (self.kit / 'files.sha256').write_text(''.join(hashlib.sha256(data).hexdigest() + '  ' + name + '\n' for name, data in self.files.items()))
        (self.kit / 'links').write_text('libicuuc.so.78 libicuuc.so.78.3\n')
        for name in ['files.sha256', 'links']:
            (self.kit / name).chmod(0o600)
        text = (SOURCE / 'runtime-recovery.sh').read_text()
        for old, new in [
            ('PREFIX=/data/data/com.termux/files/usr', 'PREFIX=' + str(self.prefix)),
            ('APP_HOME=/data/data/com.termux/files/home', 'APP_HOME=' + str(self.home)),
            ('KIT=/data/adb/router-runtime-recovery', 'KIT=' + str(self.kit)),
        ]:
            text = text.replace(old, new)
        self.script = self.root / 'recovery.sh'
        self.script.write_text(text)

    def tearDown(self):
        self.temp.cleanup()

    def run_guard(self, action):
        return subprocess.run(['/system/bin/sh', str(self.script), action], capture_output=True, text=True, timeout=15)

    def test_missing_runtime_restored_offline_including_soname_link(self):
        self.assertNotEqual(self.run_guard('audit').returncode, 0)
        self.assertFalse((self.prefix / 'lib/libcrypto.so.3').exists())
        result = self.run_guard('repair')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name, data in self.files.items():
            self.assertEqual((self.prefix / 'lib' / name).read_bytes(), data)
        self.assertEqual(os.readlink(self.prefix / 'lib/libicuuc.so.78'), 'libicuuc.so.78.3')
        self.assertEqual(self.run_guard('audit').returncode, 0)

    def test_existing_newer_runtime_is_not_rolled_back(self):
        (self.prefix / 'lib/libcrypto.so.3').write_bytes(b'newer-reviewed-release')
        self.assertEqual(self.run_guard('repair').returncode, 0)
        self.assertEqual((self.prefix / 'lib/libcrypto.so.3').read_bytes(), b'newer-reviewed-release')

    def test_existing_reviewed_library_symlink_is_preserved(self):
        (self.prefix / 'lib/crypto-reviewed').write_bytes(b'newer-reviewed-release')
        (self.prefix / 'lib/libcrypto.so.3').symlink_to('crypto-reviewed')
        self.assertEqual(self.run_guard('repair').returncode, 0)
        self.assertEqual(os.readlink(self.prefix / 'lib/libcrypto.so.3'), 'crypto-reviewed')

    def test_corrupt_offline_payload_is_rejected(self):
        (self.kit / 'lib/libcrypto.so.3').write_bytes(b'corrupt')
        self.assertNotEqual(self.run_guard('repair').returncode, 0)
        self.assertFalse((self.prefix / 'lib/libcrypto.so.3').exists())

    def test_manifest_cannot_write_outside_library_directory(self):
        (self.kit / 'files.sha256').write_text('0' * 64 + '  ../outside\n')
        self.assertNotEqual(self.run_guard('repair').returncode, 0)
        self.assertFalse((self.prefix / 'outside').exists())

    def test_root_controller_headers_ignore_broken_termux_path(self):
        poison = self.root / 'broken-termux'
        poison.mkdir()
        for name in ['sleep', 'date', 'printf', 'stat', 'id']:
            path = poison / name
            path.write_text('#!/system/bin/sh\nexit 127\n')
            path.chmod(0o700)
        for name in ['battery-guard.sh', 'battery-guard-watchdog.sh', '20-oneplus-router.device-current.sh']:
            text = (SOURCE / name).read_text()
            header = text.split('STATE_DIR=', 1)[0] if 'STATE_DIR=' in text else text.split('HOME=', 1)[0]
            env = dict(os.environ, PATH=str(poison))
            result = subprocess.run(['/system/bin/sh', '-c', header + '\ncommand -v sleep; command -v date; sleep 0.01; date +%s'], env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, name + result.stderr)
            self.assertIn('/system/bin/sleep', result.stdout)
            self.assertNotIn(str(poison), result.stdout)

    def test_charge_controller_sleeps_and_allows_low_battery_charge_with_poisoned_path(self):
        state = self.root / 'state'
        status = self.root / 'status'
        state.mkdir()
        status.mkdir()
        for name, value in [('capacity', '10'), ('usb', '1'), ('charge', '1')]:
            (self.root / name).write_text(value + '\n')
        text = (SOURCE / 'battery-guard.sh').read_text()
        for old, new in [
            ('STATE_DIR=/data/adb/router-stack', 'STATE_DIR=' + str(state)),
            ('CAPACITY=/sys/class/power_supply/battery/capacity', 'CAPACITY=' + str(self.root / 'capacity')),
            ('DISABLE_CHARGE=/sys/class/power_supply/battery/op_disable_charge', 'DISABLE_CHARGE=' + str(self.root / 'charge')),
            ('USB_PRESENT=/sys/class/power_supply/usb/present', 'USB_PRESENT=' + str(self.root / 'usb')),
            ('STATUS_DIR=/data/data/com.termux/files/home/router-data/admin', 'STATUS_DIR=' + str(status)),
            ('WATCHDOG=/data/adb/service.d/31-battery-guard-watchdog.sh', 'WATCHDOG=' + str(self.root / 'no-watchdog')),
        ]:
            text = text.replace(old, new)
        script = self.root / 'charge-controller.sh'
        script.write_text(text)
        poison = self.root / 'poison'
        poison.mkdir()
        for name in ['sleep', 'date', 'printf', 'rm', 'mv']:
            file = poison / name
            file.write_text('#!/system/bin/sh\nexit 127\n')
            file.chmod(0o700)
        process = subprocess.Popen(['/system/bin/sh', str(script)], env=dict(os.environ, PATH=str(poison)), start_new_session=True)
        try:
            process.wait(timeout=5)
            for _ in range(20):
                if (status / 'battery-guard.status').exists():
                    break
                time.sleep(.1)
            before = (status / 'battery-guard.status').read_text()
            self.assertIn('healthy=1', before)
            self.assertEqual((self.root / 'charge').read_text().strip(), '0')
            time.sleep(.3)
            self.assertEqual((status / 'battery-guard.status').read_text(), before, 'Controller did not sleep between iterations')
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            for _ in range(30):
                if not (state / 'battery-guard.pid').exists():
                    break
                time.sleep(.1)


@unittest.skipUnless(ANDROID, 'Android package-manager regression in an isolated database')
class PackageOwnershipTests(unittest.TestCase):
    def test_replaces_requires_remove_before_reinstall_for_complete_rollback(self):
        dpkg = '/data/data/com.termux/files/usr/bin/dpkg'
        builder = '/data/data/com.termux/files/usr/bin/dpkg-deb'
        environment = dict(os.environ, PATH='/data/data/com.termux/files/usr/bin:/system/bin')
        with tempfile.TemporaryDirectory(prefix='package-ownership-test-') as folder:
            root = Path(folder)
            installation = root / 'installation'
            (installation / 'var/lib/dpkg/updates').mkdir(parents=True)
            (installation / 'var/lib/dpkg/status').touch()
            packages = []
            for name, replaces in [('fixture-runtime', ''), ('fixture-compat', 'Replaces: fixture-runtime (<< 2)\n')]:
                source = root / name
                (source / 'DEBIAN').mkdir(parents=True)
                (source / 'DEBIAN').chmod(0o755)
                (source / 'usr/lib').mkdir(parents=True)
                (source / 'usr/lib/fixture.so.1').write_text('baseline')
                (source / 'DEBIAN/control').write_text(f'Package: {name}\nVersion: 1\nArchitecture: all\nMaintainer: Test\nDescription: Isolated fixture\n' + replaces)
                archive = root / (name + '.deb')
                built = subprocess.run([builder, '-Zgzip', '-z1', '--build', str(source), str(archive)], env=environment, capture_output=True, timeout=15)
                self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
                packages.append(archive)
            def command(*args):
                result = subprocess.run([dpkg, '--root=' + str(installation), '--force-bad-path', *map(str, args)], env=environment, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            command('-i', packages[0])
            command('-i', packages[1])
            command('-i', packages[0])
            command('--remove', 'fixture-compat')
            self.assertFalse((installation / 'usr/lib/fixture.so.1').exists(), 'Fixture no longer reproduces the original ownership bug')
            command('-i', packages[0])
            self.assertEqual((installation / 'usr/lib/fixture.so.1').read_text(), 'baseline')


if __name__ == '__main__':
    unittest.main(verbosity=2)
