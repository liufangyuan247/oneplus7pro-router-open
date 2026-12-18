"""Transaction tests use temporary files and fake service controls only."""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).with_name('migrate-service.py')
spec = importlib.util.spec_from_file_location('migration', SOURCE)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


class FakeManager:
    def __init__(self, root, base, name='rclone', binary='rclone'):
        self.root, self.base, self.name = root, base, name
        self.SPECS = {name: {'binary': binary}}
        self.task = {'phase': 'ADOPTED', 'running': False, 'ok': True}
        self.started = []
        self.healthy_calls = []
        self.commands = []
        self.selected = {'id': 'a' * 32, 'service': name, 'version': 'v1.0.0', 'binary': 'bin/' + binary,
                         'files': {'bin/' + binary: migration.sha256((base / 'bin' / binary).read_bytes())}}
        self.lock_was_held = False

    def durable(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.new')
        temporary.write_text(json.dumps(data))
        os.replace(temporary, path)

    def task_state(self, name, **changes):
        self.task.update(changes)
        self.durable(self.root / name / 'task.json', self.task)

    def command(self, args, **kwargs):
        self.commands.append(list(map(str, args)))
        if args[1] == 'status':
            return 'run: fixture: (pid 777) 20s'
        return ''

    def require_idle(self, name):
        pass

    def manifest(self, name):
        return self.selected

    def verify_release(self, path, name):
        assert path.name == self.selected['id']

    def healthy(self, name, selected):
        self.healthy_calls.append(name)

    def status(self, name):
        return {'current': self.selected, 'task': dict(self.task)}

    def start(self, action, name, *, inherited_lock, request_extra):
        # An independently opened FD must still observe the actual flock, not
        # merely a Python flag claiming a transaction is in progress.
        with (self.root / 'transaction.lock').open('a+b') as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.lock_was_held = True
        self.started.append((action, name, request_extra))
        pending = json.loads((self.root / name / 'pending.json').read_text())
        assert pending['phase'] == 'migration-prepared'
        assert pending['migration'] == request_extra['migration']
        assert inherited_lock.fileno() >= 0
        self.task_state(name, id='b' * 32, phase='SUCCEEDED', running=False, ok=True)
        (self.root / name / 'pending.json').unlink()
        return self.status(name)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'releases'
        self.home = Path(self.temp.name) / 'home'
        self.base = Path(self.temp.name) / 'usr'
        self.proc = Path(self.temp.name) / 'proc'
        self.root.mkdir()
        (self.base / 'bin').mkdir(parents=True)
        (self.base / 'bin/rclone').write_bytes(b'fixture executable')
        self.run = self.home / 'router-stack/services/rclone/run'
        self.run.parent.mkdir(parents=True)
        self.original = '#!/system/bin/sh\nexec "' + str(self.base / 'bin/rclone') + '" rcd\n'
        self.run.write_text(self.original)
        self.run.chmod(0o700)
        (self.proc / '777').mkdir(parents=True)
        (self.proc / '777/exe').symlink_to(self.base / 'bin/rclone')
        self.manager = FakeManager(self.root, self.base)
        for name, value in (('ROOT', self.root), ('HOME', self.home), ('BASE', self.base), ('PROC', self.proc)):
            patcher = patch.object(migration, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (patch.object(migration.os, 'geteuid', return_value=0), patch.object(migration.os, 'chown')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_journal_and_verified_backup_precede_launcher_change_and_lock_handoff(self):
        marker = self.root / 'rclone/migration-state.json'
        marker.parent.mkdir()
        marker.write_text('{"isolated":false}')
        result = migration.migrate_one('rclone', self.manager)
        self.assertTrue(result['migrated'])
        self.assertTrue(self.manager.lock_was_held)
        self.assertEqual(len(self.manager.started), 1)
        record = self.manager.started[0][2]['migration']
        backup = self.root / record['launchers'][0]['backup']
        self.assertEqual(backup.read_text(), self.original)
        self.assertEqual(migration.sha256(backup.read_bytes()), record['launchers'][0]['sha256'])
        self.assertEqual(record['originalExecutableSha256'], self.manager.selected['files']['bin/rclone'])
        self.assertIn(str(self.root / 'rclone/current/run'), self.run.read_text())
        self.assertFalse(marker.exists())
        self.assertFalse(any(command[0].endswith('/sv') and command[1] != 'status' for command in self.manager.commands))

    def test_disabled_service_is_preserved(self):
        (self.run.parent / 'down').write_bytes(b'')
        result = migration.migrate_one('rclone', self.manager)
        self.assertTrue(result['skipped'])
        self.assertEqual(self.run.read_text(), self.original)
        self.assertFalse(self.manager.started)
        self.assertFalse((self.root / 'rclone/pending.json').exists())

    def test_busy_global_transaction_cannot_change_any_launcher(self):
        with (self.root / 'transaction.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, 'Another service'):
                migration.migrate_one('rclone', self.manager)
        self.assertEqual(self.run.read_text(), self.original)
        self.assertFalse(self.manager.started)

    def test_power_loss_after_replacement_leaves_recoverable_journal_and_releases_lock(self):
        original_apply = migration.apply_launchers
        def power_loss(plan, manager):
            original_apply(plan, manager)
            raise SystemExit('simulated abrupt parent exit')
        with patch.object(migration, 'apply_launchers', side_effect=power_loss):
            with self.assertRaises(SystemExit):
                migration.migrate_one('rclone', self.manager)
        pending = json.loads((self.root / 'rclone/pending.json').read_text())
        self.assertEqual(pending['phase'], 'migration-prepared')
        backup = self.root / pending['migration']['launchers'][0]['backup']
        self.assertEqual(backup.read_text(), self.original)
        self.assertIn('/current/run', self.run.read_text())
        with (self.root / 'transaction.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse(self.manager.started)

    def test_submission_failure_is_left_to_native_recovery_without_parent_restart(self):
        self.manager.start = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError('fixture spawn failure'))
        with patch.object(migration, 'wait_for_result', side_effect=RuntimeError('native recovery owns this transaction')) as wait:
            with self.assertRaisesRegex(RuntimeError, 'native recovery owns'):
                migration.migrate_one('rclone', self.manager)
        self.assertTrue(wait.called)
        self.assertEqual(self.manager.task['phase'], 'RECOVERING')
        self.assertTrue((self.root / 'rclone/pending.json').exists())
        self.assertIn('/current/run', self.run.read_text())
        self.assertFalse(any(command[0].endswith('/sv') and command[1] != 'status' for command in self.manager.commands))

    def test_unexpected_or_symlinked_launcher_fails_before_journaling(self):
        self.run.write_text('#!/system/bin/sh\nexec unknown\n')
        with self.assertRaisesRegex(RuntimeError, 'Unexpected launcher'):
            migration.migrate_one('rclone', self.manager)
        self.assertFalse((self.root / 'rclone/pending.json').exists())
        self.run.unlink()
        self.run.symlink_to(self.base / 'bin/rclone')
        with self.assertRaisesRegex(RuntimeError, 'regular file'):
            migration.migrate_one('rclone', self.manager)

    def test_existing_private_service_is_only_verified(self):
        self.run.write_text('#!/system/bin/sh\nexec "' + str(self.root / 'rclone/current/run') + '" rcd\n')
        result = migration.migrate_one('rclone', self.manager)
        self.assertTrue(result['alreadyMigrated'])
        self.assertEqual(self.manager.healthy_calls, ['rclone'])
        self.assertFalse(self.manager.started)
        self.assertFalse((self.root / 'rclone/pending.json').exists())

    def test_protected_service_and_arbitrary_launcher_selector_are_rejected(self):
        self.manager.SPECS['kms'] = {'binary': 'kms'}
        with self.assertRaisesRegex(RuntimeError, 'Unsupported migration'):
            migration.migrate_one('kms', self.manager)
        for selector in ('../../kms/run', 'samba-helper'):
            with self.assertRaisesRegex(RuntimeError, 'selector'):
                migration.launcher_target('rclone', selector)

    def test_running_binary_must_match_adopted_original(self):
        (self.base / 'bin/rclone').write_bytes(b'changed after adoption')
        with self.assertRaisesRegex(RuntimeError, 'differs from the adopted'):
            migration.migrate_one('rclone', self.manager)
        self.assertEqual(self.run.read_text(), self.original)
        self.assertFalse((self.root / 'rclone/pending.json').exists())

    def test_application_exec_and_working_directory_migrate_together(self):
        self.manager.SPECS['pairdrop'] = {'binary': 'node', 'appRuntime': True}
        target = self.home / 'router-stack/services/pairdrop/run'
        target.parent.mkdir(parents=True)
        old_exec = 'exec "$PREFIX/bin/node" server/index.js'
        old_directory = 'cd "$APP/current"'
        target.write_text('#!/system/bin/sh\n' + old_directory + '\n' + old_exec + '\n')
        target.chmod(0o700)
        def replacements(name, entry):
            return [{'target': 'run', 'old': old_exec, 'new': "exec '" + entry + "'"},
                    {'target': 'run', 'old': old_directory, 'new': ': # private cwd'}]
        module = SimpleNamespace(migration_replacements=replacements)
        with patch.dict('sys.modules', {'app_runtime': module}):
            plan, already = migration.plan_launchers('pairdrop', self.manager)
            self.assertFalse(already)
            self.assertNotIn(old_exec, plan[0]['new'].decode())
            self.assertNotIn(old_directory, plan[0]['new'].decode())
            target.write_bytes(plan[0]['new'])
            _, already = migration.plan_launchers('pairdrop', self.manager)
            self.assertTrue(already)
            target.write_text('#!/system/bin/sh\n' + old_directory + '\nexec "' + str(self.root / 'pairdrop/current/run') + '"\n')
            # A different literal is not guessed as compatible, and a known
            # half-migration cannot silently keep the mutable application cwd.
            with self.assertRaises(RuntimeError):
                migration.plan_launchers('pairdrop', self.manager)

    def test_samba_changes_only_the_fixed_root_helper(self):
        helper = self.root / 'samba-root.sh'
        old = 'exec "$PREFIX/bin/smbd" --foreground --no-process-group --debug-stdout --configfile="$CONFIG"'
        helper.write_text('#!/system/bin/sh\n' + old + '\n')
        helper.chmod(0o700)
        self.manager.SPECS['samba'] = {'binary': 'smbd'}
        with patch.object(migration, 'SAMBA_HELPER', helper):
            plan, already = migration.plan_launchers('samba', self.manager)
        self.assertFalse(already)
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]['target'], 'samba-helper')
        self.assertIn(str(migration.RUNTIME) + ' samba --foreground', plan[0]['new'].decode())
        self.assertIn('--configfile="$CONFIG"', plan[0]['new'].decode())

    def test_native_success_after_commit_is_accepted_and_permanent_failure_is_not_waited_out(self):
        plan, _ = migration.plan_launchers('rclone', self.manager)
        self.run.write_bytes(plan[0]['new'])
        self.manager.task = {'id': 'b' * 32, 'phase': 'RECOVERED', 'running': False, 'ok': True}
        result = migration.wait_for_result('rclone', self.manager.selected, plan, 'b' * 32, self.manager, 30)
        self.assertTrue(result['migrated'])
        self.manager.task = {'phase': 'FAILED', 'running': False, 'ok': False}
        self.manager.durable(self.root / 'rclone/pending.json', {'phase': 'recovery-failed'})
        with patch.object(migration.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, '禁止继续迁移'):
                migration.wait_for_result('rclone', self.manager.selected, plan, 'b' * 32, self.manager, 30)
        sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
