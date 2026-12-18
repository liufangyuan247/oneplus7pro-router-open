"""Fault injection uses temporary fixtures only; never the live release store."""
import importlib.util
import json
from pathlib import Path
import tempfile
import struct
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('manager', Path(__file__).with_name('release-manager.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.base = self.root / 'base'
        self.base.mkdir()
        self.patches = [patch.object(m, 'ROOT', self.root), patch.object(m, 'BASE', self.base)]
        for p in self.patches:
            p.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def release(self, identity, version='v1.0.0'):
        slot = self.root / 'rclone/releases' / identity
        (slot / 'bin').mkdir(parents=True)
        (slot / 'run').write_bytes(b'wrapper')
        (slot / 'bin/rclone').write_bytes(b'executable')
        data = dict(id=identity, service='rclone', version=version, packageVersion=version,
                    binary='bin/rclone', preparedWithReadOnlyBase=True,
                    files={p.relative_to(slot).as_posix(): m.digest(p) for p in slot.rglob('*') if p.is_file()})
        m.durable(slot / 'manifest.json', data)
        return slot, data

    def test_inventory_and_directory_links(self):
        slot, _ = self.release('a' * 32)
        m.verify_release(slot, 'rclone')
        (slot / 'extra').write_bytes(b'unlisted')
        with self.assertRaises(RuntimeError): m.verify_release(slot, 'rclone')
        (slot / 'extra').unlink()
        (slot / 'bin/rclone').unlink()
        (slot / 'bin/rclone').symlink_to(slot / 'run')
        with self.assertRaises(RuntimeError): m.verify_release(slot, 'rclone')

    def test_failed_activation_restores_and_verifies_old(self):
        _, old = self.release('a' * 32)
        _, new = self.release('b' * 32, 'v2.0.0')
        m.pointer('rclone', old['id'])
        seen = []
        def health(name, data):
            seen.append(data['id'])
            if data['id'] == new['id']: raise RuntimeError('not ready')
        with patch.object(m, 'require_idle'), patch.object(m, 'service'), patch.object(m, 'healthy', side_effect=health):
            with self.assertRaises(RuntimeError): m.switch('rclone', new)
        self.assertEqual(m.manifest('rclone')['id'], old['id'])
        self.assertEqual(seen, [new['id'], old['id']])
        self.assertFalse((self.root / 'rclone/pending.json').exists())
        self.assertEqual(m.read(self.root / 'rclone/task.json')['phase'], 'ROLLED_BACK')

    def test_failed_rollback_keeps_journal(self):
        _, old = self.release('a' * 32)
        _, new = self.release('b' * 32)
        m.pointer('rclone', old['id'])
        with patch.object(m, 'require_idle'), patch.object(m, 'service', side_effect=RuntimeError('stop failed')):
            with self.assertRaises(RuntimeError): m.switch('rclone', new)
        self.assertTrue((self.root / 'rclone/pending.json').exists())
        self.assertEqual(m.manifest('rclone')['id'], old['id'])

    def test_rclone_excludes_own_request_and_blocks_real_job(self):
        def idle(endpoint, body=None):
            if endpoint == 'job/list': return {'jobids': [10, 11]}, '11'
            if endpoint == 'job/status': return {'finished': True}, '12'
            return {}, '13'
        with patch.object(m, 'rc', side_effect=idle): m.require_idle('rclone')
        def busy(endpoint, body=None):
            if endpoint == 'job/list': return {'jobids': [10, 11]}, '11'
            return {'finished': False}, '12'
        with patch.object(m, 'rc', side_effect=busy):
            with self.assertRaises(RuntimeError): m.require_idle('rclone')

    def test_unverified_state_migration_is_blocked_before_stop(self):
        slot, old = self.release('a' * 32)
        dest = self.root / 'qbittorrent/releases' / old['id']
        dest.parent.mkdir(parents=True);slot.rename(dest)
        old['service'] = 'qbittorrent';m.durable(dest / 'manifest.json', old)
        m.pointer('qbittorrent', old['id'])
        with patch.object(m, 'verify_release'), patch.object(m, 'service') as service:
            with self.assertRaisesRegex(RuntimeError, '兼容性'):
                m.switch('qbittorrent', dict(old, id='b' * 32, version='v2.0.0'))
            service.assert_not_called()

    def test_preparer_refuses_writable_base(self):
        with self.assertRaisesRegex(RuntimeError, 'read-only'):
            m.prepare('rclone', 'a' * 32)

    def test_recovery_phase_is_not_replaced_by_lost_worker_status(self):
        _, current = self.release('a' * 32)
        m.pointer('rclone', current['id'])
        m.durable(self.root / 'rclone/pending.json', {'old': current['id'], 'new': current['id'], 'phase': 'recovery-verifying'})
        m.durable(self.root / 'rclone/task.json', {'running': True, 'phase': 'RECOVERING'})
        self.assertEqual(m.status('rclone')['task']['phase'], 'RECOVERING')

    def test_empty_pending_journal_blocks_another_release(self):
        (self.root / 'rclone').mkdir()
        m.durable(self.root / 'rclone/pending.json', {})
        with self.assertRaises(RuntimeError): m.recover_one('rclone')

    def test_disabled_service_is_not_started_by_upgrade(self):
        services = self.root / 'services'
        (services / 'rclone').mkdir(parents=True)
        (services / 'rclone/down').touch()
        with patch.object(m, 'SERVICES', services), patch.object(m, '_start_locked') as start:
            with self.assertRaisesRegex(RuntimeError, '停用'): m.start('upgrade', 'rclone')
            start.assert_not_called()

    def test_busy_aria_and_transfer_station_are_preserved(self):
        with patch.object(m, 'aria_rpc', return_value={'numActive': '1'}):
            with self.assertRaisesRegex(RuntimeError, 'active downloads'): m.require_idle('aria2')
        home = self.root / 'home'
        blob = home / 'router-data/pairdrop/mailbox/blobs/file.part'
        blob.parent.mkdir(parents=True)
        blob.write_bytes(b'in-progress')
        with patch.object(m, 'HOME', home):
            with self.assertRaisesRegex(RuntimeError, 'unfinished upload'): m.require_idle('pairdrop')
        self.assertEqual(blob.read_bytes(), b'in-progress')

    def test_samba_directory_notification_is_not_a_file_copy(self):
        directory = self.root / 'share with spaces'
        directory.mkdir()
        prefix = 'Locked files:\nPid User(ID) DenyMode Access R/W Oplock Persistent SharePath Name Time\n-----\n'
        row = '123 0 DENY_NONE 0x100081 RDONLY NONE no ' + str(directory) + ' . Sat Dec 19 01:08:55 2026\n'
        m.samba_idle_text(prefix + row, [directory])
        with self.assertRaises(RuntimeError): m.samba_idle_text(prefix + row.replace(' . Sat', ' file.bin Sat'), [directory])
        with self.assertRaises(RuntimeError): m.samba_idle_text(prefix + row, [])
        with self.assertRaises(RuntimeError): m.samba_idle_text('unknown status')

    def test_native_resource_executable_mode_survives_seal(self):
        identity = 'a' * 32
        slot, data = self.release(identity)
        (slot / 'libexec').mkdir()
        executable = slot / 'libexec/helper'
        executable.write_bytes(b'#!/system/bin/sh\nexit 0\n')
        executable.chmod(0o755)
        data['files']['libexec/helper'] = m.digest(executable)
        data['executableFiles'] = ['libexec/helper']
        m.durable(slot / 'manifest.json', data)
        job = self.root / 'jobs' / identity
        job.mkdir(parents=True)
        slot.rename(job / 'bundle')
        with patch.object(m.os, 'chown'):
            m.seal('rclone', identity)
        self.assertEqual((slot / 'libexec/helper').stat().st_mode & 0o777, 0o755)

    def test_openlist_product_version_excludes_build_tool_version(self):
        output = 'Built At: today\nGo Version: go1.27.3 linux/arm64\nVersion: v4.2.10\nWebVersion: v4.2.10\n'
        with patch.object(m, 'command', return_value=output):
            self.assertEqual(m.runtime_version(Path('/unused'), 'openlist'), 'v4.2.10')

    def test_elf_loader_dependencies_do_not_require_android_readelf(self):
        strings = b'\0libcrypto.so.3\0'
        total = 240 + len(strings)
        header = bytearray(64)
        header[:6] = b'\x7fELF\x02\x01'
        struct.pack_into('<H', header, 18, 183)
        struct.pack_into('<Q', header, 32, 64)
        struct.pack_into('<HH', header, 54, 56, 2)
        program = struct.pack('<IIQQQQQQ', 1, 4, 0, 4096, 4096, total, total, 4096)
        program += struct.pack('<IIQQQQQQ', 2, 4, 176, 4272, 4272, 64, 64, 8)
        dynamic = struct.pack('<qQqQqQqQ', 5, 4336, 10, len(strings), 1, 1, 0, 0)
        path = self.root / 'fixture.elf'
        path.write_bytes(header + program + dynamic + strings)
        self.assertEqual(m.needed(path), ['libcrypto.so.3'])
        damaged = bytearray(path.read_bytes())
        struct.pack_into('<Q', damaged, 184, 999999)
        path.write_bytes(damaged)
        with self.assertRaisesRegex(RuntimeError, 'load segment'): m.needed(path)

    def test_arm64_relocatable_development_objects_have_no_loader_dependencies(self):
        header = bytearray(64)
        header[:6] = b'\x7fELF\x02\x01'
        struct.pack_into('<HH', header, 16, 1, 183)
        path = self.root / 'fixture.o'
        path.write_bytes(header)
        self.assertEqual(m.needed(path), [])

    def test_bundle_copies_unversioned_dlopen_aliases_as_regular_files(self):
        (self.base / 'bin').mkdir()
        (self.base / 'lib').mkdir()
        (self.base / 'bin/rclone').write_bytes(b'executable')
        library = self.base / 'lib/libz.so.1.2.3'
        library.write_bytes(b'private zlib fixture')
        (self.base / 'lib/libz.so.1').symlink_to('libz.so.1.2.3')
        (self.base / 'lib/libz.so').symlink_to('libz.so.1.2.3')
        destination = self.root / 'bundle'
        destination.mkdir()
        with patch.object(m, 'needed', side_effect=lambda p: ['libz.so.1'] if p.parent.name == 'bin' else []):
            m.bundle('rclone', self.base, destination)
        for filename in ('libz.so', 'libz.so.1'):
            target = destination / 'lib' / filename
            self.assertFalse(target.is_symlink())
            self.assertEqual(target.read_bytes(), library.read_bytes())


if __name__ == '__main__':
    unittest.main(verbosity=2)
