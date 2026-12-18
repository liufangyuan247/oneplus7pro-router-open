"""All destructive tests operate on disposable temporary stores only."""
import dataclasses
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('cleanup', Path(__file__).with_name('release-cleanup.py'))
gc = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = gc
spec.loader.exec_module(gc)
NOW = 2_000_000_000.0


def identity(number):
    return f'{number:032x}'


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'store'
        self.root.mkdir()
        (self.root / 'transaction.lock').write_text('')
        self.proc = Path(self.temp.name) / 'proc'
        self.proc.mkdir()
        self.outside = Path(self.temp.name) / 'outside'
        self.outside.mkdir()
        (self.outside / 'preserve').write_text('never touch outside data')

    def cleaner(self, **kwargs):
        return gc.Cleaner(self.root, require_root_owned=False, clock=lambda: NOW,
                          proc_root=self.proc, mount_points=kwargs.pop('mount_points', []), **kwargs)

    def old(self, path, days=60):
        for item in [*path.rglob('*'), path]:
            os.utime(item, (NOW - days * gc.DAY, NOW - days * gc.DAY), follow_symlinks=False)

    def release(self, number, *, service='cpa', days=60):
        slot = self.root / service / 'releases' / identity(number)
        (slot / 'bin').mkdir(parents=True)
        (slot / 'run').write_text('private wrapper')
        (slot / 'bin/app').write_text('private executable')
        data = dict(schemaVersion=1, service=service, id=slot.name, binary='bin/app',
                    files={'run': '0' * 64, 'bin/app': '1' * 64})
        (slot / 'manifest.json').write_text(json.dumps(data))
        self.old(slot, days)
        return slot

    def job(self, number, *, service='cpa', days=60):
        path = self.root / 'jobs' / identity(number)
        path.mkdir(parents=True)
        (path / 'request.json').write_text(json.dumps({'service': service, 'id': path.name, 'action': 'check'}))
        (path / 'preparer.private.log').write_text('test log')
        self.old(path, days)
        return path

    def base(self):
        for number in range(12):
            self.release(number, days=100 - number)
        directory = self.root / 'cpa'
        for name, number in [('current', 0), ('previous', 1), ('baseline', 2), ('baseline-before-repack', 3)]:
            (directory / name).symlink_to('releases/' + identity(number))
        (directory / 'task.json').write_text(json.dumps({'id': identity(0), 'running': False, 'phase': 'SUCCEEDED'}))
        (directory / 'recovered-journal.json').write_text(json.dumps({'old': identity(4), 'new': identity(5), 'phase': 'switched'}))

    def process(self, number=1234, namespace=100, roots=()):
        path = self.proc / str(number)
        (path / 'fd').mkdir(parents=True)
        (path / 'ns').mkdir()
        (path / 'stat').write_text(f'{number} (fixture worker) S 1 1 1 0 0 0\n')
        (path / 'ns/mnt').symlink_to(f'mnt:[{namespace}]')
        records = ['11 0 8:1 / / rw - ext4 /dev/fixture rw']
        for index, root in enumerate(roots, 12):
            records.append(f'{index} 11 8:1 {root} /data/data/com.termux/files/usr/libexec rw - ext4 /dev/fixture rw')
        (path / 'mountinfo').write_text('\n'.join(records) + '\n')
        return path

    def samba(self):
        for number in range(20, 28):
            self.release(number, service='samba', days=100 - number)
        base = self.root / 'samba'
        for label, number in [('current', 20), ('previous', 21), ('baseline', 22)]:
            (base / label).symlink_to('releases/' + identity(number))
        (base / 'task.json').write_text(json.dumps({'running': False, 'phase': 'SUCCEEDED'}))

    def test_dry_run_preserves_every_pointer_and_journal_and_is_read_only(self):
        self.base()
        before = {str(p.relative_to(self.root)) for p in self.root.rglob('*')}
        result = self.cleaner().run()
        self.assertEqual({c['identity'] for c in result['candidates']}, {identity(6), identity(7), identity(8)})
        self.assertEqual(before, {str(p.relative_to(self.root)) for p in self.root.rglob('*')})
        self.assertFalse((self.root / 'cleanup-status.json').exists())
        self.assertFalse((self.root / '.cleanup-trash').exists())

    def test_apply_keeps_three_recent_unreferenced_and_is_idempotent(self):
        self.base()
        result = self.cleaner().run(apply=True)
        self.assertTrue(result['ok'])
        self.assertEqual(len(result['deleted']), 3)
        for number in (0, 1, 2, 3, 4, 5, 9, 10, 11):
            self.assertTrue((self.root / 'cpa/releases' / identity(number)).is_dir())
        self.assertFalse(list((self.root / '.cleanup-trash').iterdir()))
        again = self.cleaner().run(apply=True)
        self.assertEqual(again['deleted'], [])
        self.assertEqual(again['bytesDeleted'], 0)

    def test_active_transaction_never_plans_or_deletes(self):
        self.base()
        with (self.root / 'transaction.lock').open('r+') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.cleaner().run(apply=True)
        self.assertIn('owns the lock', result['skipped'])
        self.assertEqual(result['deleted'], [])
        self.assertFalse((self.root / '.cleanup-trash').exists())

    def test_pending_selected_and_all_service_jobs_are_retained(self):
        self.base()
        work = self.job(100)
        pending = self.root / 'cpa/pending.json'
        pending.write_text(json.dumps({'old': identity(0), 'new': identity(6), 'selected': identity(8), 'phase': 'recovery-verifying', 'resumeRequested': True}))
        result = self.cleaner().run(apply=True)
        self.assertFalse(result['ok'])
        self.assertEqual(result['deleted'], [])
        self.assertIn(identity(8), result['protectedReleases']['cpa'])
        self.assertTrue(work.exists())

    def test_corrupt_service_metadata_fails_closed_without_affecting_another(self):
        self.base()
        (self.root / 'cpa/current').unlink()
        (self.root / 'cpa/current').symlink_to('../outside')
        for number in range(20, 25):
            self.release(number, service='rclone')
        (self.root / 'rclone/current').symlink_to('releases/' + identity(20))
        (self.root / 'rclone/task.json').write_text(json.dumps({'running': False, 'phase': 'SUCCEEDED'}))
        result = self.cleaner().run(apply=True)
        self.assertFalse(result['ok'])
        self.assertEqual([d['path'] for d in result['deleted']], ['rclone/releases/' + identity(21)])
        self.assertTrue((self.root / 'cpa/releases' / identity(6)).exists())

    def test_unknown_jobs_and_protected_kms_and_recovery_artifacts_are_untouched(self):
        self.base()
        kms = self.root / 'kms'
        kms.mkdir()
        (kms / 'run').write_text('do not change KMS')
        evidence = self.root / 'controller-backups'
        evidence.mkdir()
        (evidence / 'keep').write_text('forensic and rescue evidence')
        unknown = self.job(100, service='kms')
        self.cleaner().run(apply=True)
        self.assertEqual((kms / 'run').read_text(), 'do not change KMS')
        self.assertEqual((evidence / 'keep').read_text(), 'forensic and rescue evidence')
        self.assertTrue(unknown.exists())

    def test_old_job_links_are_unlinked_without_following_them(self):
        self.base()
        work = self.job(100)
        (work / 'outside-link').symlink_to(self.outside, target_is_directory=True)
        self.old(work)
        result = self.cleaner().run(apply=True)
        self.assertTrue(any(d['path'] == 'jobs/' + identity(100) for d in result['deleted']))
        self.assertFalse(work.exists())
        self.assertEqual((self.outside / 'preserve').read_text(), 'never touch outside data')

    def test_top_level_symbolic_candidates_and_nested_mount_are_preserved(self):
        self.base()
        path = self.root / 'cpa/releases' / identity(100)
        path.symlink_to(self.outside, target_is_directory=True)
        result = self.cleaner(mount_points=[self.root / 'cpa/releases' / identity(6) / 'bin']).run(apply=True)
        self.assertTrue(path.is_symlink())
        self.assertTrue((self.root / 'cpa/releases' / identity(6)).exists())
        self.assertEqual((self.outside / 'preserve').read_text(), 'never touch outside data')
        self.assertTrue(any('mount' in b['reason'] for b in result['blocked']))

    def test_process_executable_and_inherited_log_fd_protect_artifacts(self):
        self.base()
        job = self.job(100)
        p = self.process()
        (p / 'exe').symlink_to(self.root / 'cpa/releases' / identity(8) / 'bin/app')
        (p / 'fd/1').symlink_to(job / 'preparer.private.log')
        result = self.cleaner().run(apply=True)
        self.assertIn(identity(8), result['protectedReleases']['cpa'])
        self.assertIn(identity(100), result['protectedJobs'])
        self.assertTrue(job.exists())
        self.assertTrue((self.root / 'cpa/releases' / identity(8)).exists())

    def test_recent_job_activity_resets_the_age_grace(self):
        self.base()
        work = self.job(100)
        os.utime(work / 'preparer.private.log', (NOW - gc.DAY, NOW - gc.DAY))
        result = self.cleaner().run(apply=True)
        self.assertFalse(any(d['path'] == 'jobs/' + identity(100) for d in result['deleted']))
        self.assertTrue(work.exists())

    def test_failed_removal_is_quarantined_and_resumes_after_interruption(self):
        self.base()
        cleaner = self.cleaner()
        with patch.object(cleaner, '_remove_trash', side_effect=OSError('simulated removal interruption')):
            interrupted = cleaner.run(apply=True)
        self.assertFalse(interrupted['ok'])
        trash = self.root / '.cleanup-trash'
        self.assertEqual(len(list(trash.glob('*.data'))), 1)
        self.assertEqual(len(list(trash.glob('*.json'))), 1)
        self.assertEqual(interrupted['deleted'], [])
        resumed = self.cleaner().run(apply=True)
        self.assertTrue(resumed['ok'])
        self.assertTrue(any(d['resumed'] for d in resumed['deleted']))
        self.assertFalse(list(trash.iterdir()))

    def test_quarantine_becoming_referenced_is_never_removed(self):
        self.base()
        cleaner = self.cleaner()
        with patch.object(cleaner, '_remove_trash', side_effect=OSError('simulated interruption')):
            cleaner.run(apply=True)
        sidecar = next((self.root / '.cleanup-trash').glob('*.json'))
        record = json.loads(sidecar.read_text())
        (self.root / 'cpa/pending.json').write_text(json.dumps({'old': identity(0), 'new': record['identity'], 'phase': 'recovery-failed'}))
        result = self.cleaner().run(apply=True)
        self.assertFalse(result['ok'])
        self.assertTrue(sidecar.exists())
        self.assertTrue(sidecar.with_suffix('.data').exists())

    def test_candidate_change_between_plan_and_delete_is_rejected(self):
        self.base()
        cleaner = self.cleaner()
        original = cleaner._quarantine
        def change(candidate, trash):
            (self.root / candidate.relative / 'changed').write_text('new activity')
            return original(candidate, trash)
        with patch.object(cleaner, '_quarantine', side_effect=change):
            result = cleaner.run(apply=True)
        self.assertFalse(result['ok'])
        self.assertEqual(result['deleted'], [])
        self.assertTrue((self.root / 'cpa/releases' / identity(6)).exists())

    def test_invalid_policy_and_unsafe_log_abort_before_deletion(self):
        self.base()
        (self.root / 'cleanup-policy.json').write_text(json.dumps({'releaseMinAgeDays': 0}))
        with self.assertRaises(gc.Unsafe): self.cleaner().run(apply=True)
        (self.root / 'cleanup-policy.json').unlink()
        (self.root / 'cleanup.private.jsonl').symlink_to(self.outside / 'preserve')
        with self.assertRaises(gc.Unsafe): self.cleaner().run(apply=True)
        self.assertTrue((self.root / 'cpa/releases' / identity(6)).exists())
        self.assertEqual((self.outside / 'preserve').read_text(), 'never touch outside data')

    def test_schedule_honors_interval_and_per_run_item_budget(self):
        self.base()
        (self.root / 'cleanup-policy.json').write_text(json.dumps({'maxDeleteItems': 1}))
        first = self.cleaner().run(apply=True, scheduled=True)
        self.assertEqual(len(first['deleted']), 1)
        second = self.cleaner().run(apply=True, scheduled=True)
        self.assertIn('interval', second['skipped'])
        third = self.cleaner().run(apply=True)
        self.assertEqual(len(third['deleted']), 1)

    def test_unknown_quarantine_content_is_retained_and_stops_deletion(self):
        self.base()
        trash = self.root / '.cleanup-trash'
        trash.mkdir(mode=0o700)
        unknown = trash / (identity(200) + '.data')
        unknown.mkdir()
        (unknown / 'keep').write_text('no trusted sidecar')
        result = self.cleaner().run(apply=True)
        self.assertFalse(result['ok'])
        self.assertEqual(result['deleted'], [])
        self.assertTrue((unknown / 'keep').exists())
        self.assertTrue((self.root / 'cpa/releases' / identity(6)).exists())

    def test_samba_bind_namespace_protects_old_slots_hidden_by_prefix_paths(self):
        self.base()
        self.samba()
        for number, root in [(2001, '/local/router-releases/samba/releases/' + identity(23) + '/libexec'),
                             (2002, '/data/local/router-releases/samba/releases/' + identity(24) + '/lib\\040folder')]:
            process = self.process(number, namespace=number, roots=[root])
            # Every ordinary proc symlink hides the actual root release path.
            (process / 'exe').symlink_to('/data/data/com.termux/files/usr/libexec/samba/rpcd_lsad')
            (process / 'cwd').symlink_to('/data/data/com.termux/files/home')
            (process / 'fd/1').symlink_to('/dev/null')
        result = self.cleaner().run(apply=True)
        self.assertTrue(result['mountInventoryComplete'])
        self.assertEqual(result['mountNamespaceCount'], 2)
        self.assertTrue({identity(23), identity(24)}.issubset(result['protectedReleases']['samba']))
        self.assertFalse(any(c['service'] == 'samba' for c in result['candidates']))
        for number in (23, 24):
            self.assertTrue((self.root / 'samba/releases' / identity(number)).exists())

    def test_bind_mount_job_references_are_protected(self):
        self.base()
        work = self.job(100)
        process = self.process(2001, roots=['/local/router-releases/jobs/' + identity(100) + '/bundle'])
        (process / 'exe').symlink_to('/data/data/com.termux/files/usr/bin/python')
        result = self.cleaner().run(apply=True)
        self.assertTrue(result['mountInventoryComplete'])
        self.assertIn(identity(100), result['protectedJobs'])
        self.assertTrue(work.exists())

    def test_bind_mount_quarantine_reference_prevents_resumed_removal(self):
        self.base()
        cleaner = self.cleaner()
        with patch.object(cleaner, '_remove_trash', side_effect=OSError('fixture interruption')):
            cleaner.run(apply=True)
        sidecar = next((self.root / '.cleanup-trash').glob('*.json'))
        self.process(2001, roots=['/local/router-releases/.cleanup-trash/' + sidecar.stem + '.data/libexec'])
        result = self.cleaner().run(apply=True)
        self.assertTrue(result['mountInventoryComplete'])
        self.assertFalse(result['ok'])
        self.assertEqual(result['deleted'], [])
        self.assertTrue(sidecar.exists())
        self.assertTrue(sidecar.with_suffix('.data').is_dir())

    def test_one_readable_member_is_enough_for_a_unique_mount_namespace(self):
        self.base()
        first = self.process(2001, namespace=999)
        (first / 'mountinfo').unlink()
        self.process(2002, namespace=999, roots=['/local/router-releases/cpa/releases/' + identity(6)])
        result = self.cleaner().run(apply=True)
        self.assertTrue(result['mountInventoryComplete'])
        self.assertEqual(result['mountNamespaceCount'], 1)
        self.assertIn(identity(6), result['protectedReleases']['cpa'])
        self.assertTrue((self.root / 'cpa/releases' / identity(6)).exists())

    def test_unreadable_live_namespace_blocks_all_removal_including_quarantine(self):
        self.base()
        cleaner = self.cleaner()
        with patch.object(cleaner, '_remove_trash', side_effect=OSError('fixture interruption')):
            cleaner.run(apply=True)
        trash_before = {p.name for p in (self.root / '.cleanup-trash').iterdir()}
        process = self.process(2001)
        (process / 'mountinfo').unlink()
        result = self.cleaner().run(apply=True)
        self.assertFalse(result['ok'])
        self.assertFalse(result['mountInventoryComplete'])
        self.assertEqual(result['candidates'], [])
        self.assertEqual(result['deleted'], [])
        self.assertEqual(trash_before, {p.name for p in (self.root / '.cleanup-trash').iterdir()})
        self.assertTrue((self.root / 'cpa/releases' / identity(7)).exists())

    def test_unknown_process_or_malformed_mountinfo_fails_closed(self):
        self.base()
        unknown = self.proc / '2001'
        unknown.mkdir()
        result = self.cleaner().run()
        self.assertFalse(result['mountInventoryComplete'])
        self.assertEqual(result['candidates'], [])
        unknown.rmdir()
        process = self.process(2002)
        (process / 'mountinfo').write_text('incomplete mount record\n')
        result = self.cleaner().run()
        self.assertFalse(result['mountInventoryComplete'])
        self.assertEqual(result['candidates'], [])

    def test_kernel_threads_and_zombies_do_not_require_userspace_mountinfo(self):
        self.base()
        for number, fields in [(2001, 'S 1 1 1 0 0 2097152'), (2002, 'Z 1 1 1 0 0 0')]:
            path = self.proc / str(number)
            path.mkdir()
            (path / 'stat').write_text(f'{number} (fixture kernel thread) {fields}\n')
        result = self.cleaner().run(apply=True)
        self.assertTrue(result['mountInventoryComplete'])
        self.assertEqual(len(result['deleted']), 3)


if __name__ == '__main__':
    unittest.main(verbosity=2)
