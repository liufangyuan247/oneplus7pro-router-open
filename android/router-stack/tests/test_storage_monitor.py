"""Storage recovery state machine; every device/mount operation is a fake."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest


@unittest.skipUnless(Path('/system/bin/sh').exists(), 'Android shell required')
class StorageMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = Path(__file__).resolve().parents[1] / '23-router-storage.sh'
        (self.root / 'block').mkdir()
        (self.root / 'disk').mkdir()
        (self.root / 'block/new').touch()
        self.header = '''export ROUTER_STORAGE_SOURCE_ONLY=1
export ROUTER_STORAGE_CONFIG="$FIXTURE/no-config"
. "$MANAGER"
LOGROOT="$FIXTURE"; LOGFILE="$FIXTURE/log"; STATUS="$FIXTURE/status"
SOURCE="$FIXTURE/disk"; MOUNTS="$FIXTURE/mounts"; BLOCK_ROOT="$FIXTURE/block"
date() { echo 1000; }
is_block_device() { [ -f "$1" ]; }
probe_directory() {
  if [ "$FAIL_REMOVED_ONLY" = 1 ] && grep -q '/block/removed ' "$MOUNTS"; then return 1; fi
  return "$PROBE_CODE"
}
find_volume_device() { [ "$DEVICE_PRESENT" = 1 ] && echo "$FIXTURE/block/new"; }
unmount_stale() {
  echo unmount >> "$FIXTURE/operations"
  [ "$UNMOUNT_CODE" = 0 ] || return "$UNMOUNT_CODE"
  : > "$MOUNTS"
}
mount_volume() {
  echo mount >> "$FIXTURE/operations"
  [ "$MOUNT_CODE" = 0 ] || return "$MOUNT_CODE"
  printf '%s %s exfat rw 0 0\\n' "$1" "$SOURCE" > "$MOUNTS"
}
'''

    def tearDown(self):
        self.tmp.cleanup()

    def mounts(self, name='new', mode='rw'):
        (self.root / 'mounts').write_text(f'{self.root}/block/{name} {self.root}/disk exfat {mode} 0 0\n')

    def run_check(self, repeat=False, **env):
        defaults = dict(PROBE_CODE='0', DEVICE_PRESENT='1', UNMOUNT_CODE='0', MOUNT_CODE='0', FAIL_REMOVED_ONLY='1')
        result = subprocess.run(['/system/bin/sh', '-c', self.header + '\ncheck_once\n' + ('check_once\n' if repeat else '')],
                                env={**os.environ, **defaults, **env, 'MANAGER': str(self.source), 'FIXTURE': str(self.root)},
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split('=', 1) for line in (self.root / 'status').read_text().splitlines())

    def operations(self):
        p = self.root / 'operations'
        return p.read_text().splitlines() if p.exists() else []

    def test_healthy_volume_does_not_remount_or_restart(self):
        self.mounts()
        self.assertEqual(self.run_check()['state'], 'mounted')
        self.assertEqual(self.operations(), [])

    def test_stale_device_reenumeration_recovers_same_volume_path(self):
        self.mounts('removed')
        self.assertEqual(self.run_check()['state'], 'mounted')
        self.assertEqual(self.operations(), ['unmount', 'mount'])

    def test_busy_stale_mount_is_retained_with_retry_cooldown(self):
        self.mounts('removed')
        self.assertEqual(self.run_check(repeat=True, UNMOUNT_CODE='1')['state'], 'stale_busy')
        self.assertEqual(self.operations(), ['unmount'])
        self.assertIn('/block/removed ', (self.root / 'mounts').read_text())

    def test_missing_device_name_does_not_disrupt_a_readable_volume(self):
        self.mounts('removed')
        self.assertEqual(self.run_check(FAIL_REMOVED_ONLY='0')['state'], 'device_path_missing')
        self.assertEqual(self.operations(), [])

    def test_live_io_error_does_not_unmount_or_repair(self):
        self.mounts()
        self.assertEqual(self.run_check(PROBE_CODE='1')['state'], 'io_error')
        self.assertEqual(self.operations(), [])

    def test_slow_live_volume_is_not_forcibly_recovered(self):
        self.mounts()
        self.assertEqual(self.run_check(PROBE_CODE='124')['state'], 'probe_timeout')
        self.assertEqual(self.operations(), [])

    def test_read_only_volume_stays_read_only(self):
        self.mounts(mode='ro')
        self.assertEqual(self.run_check()['state'], 'read_only')
        self.assertEqual(self.operations(), [])

    def test_failed_mount_has_cooldown_without_repair(self):
        (self.root / 'mounts').write_text('')
        self.assertEqual(self.run_check(repeat=True, MOUNT_CODE='1')['state'], 'mount_failed')
        self.assertEqual(self.operations(), ['mount'])

    def test_absent_device_is_reported_without_mount(self):
        (self.root / 'mounts').write_text('')
        self.assertEqual(self.run_check(DEVICE_PRESENT='0')['state'], 'absent')
        self.assertEqual(self.operations(), [])

    def test_unexpected_mount_source_is_not_unmounted(self):
        (self.root / 'mounts').write_text(f'tmpfs {self.root}/disk tmpfs rw 0 0\n')
        self.assertEqual(self.run_check()['state'], 'unexpected_source')
        self.assertEqual(self.operations(), [])


if __name__ == '__main__':
    unittest.main()
