"""Run on Termux; all installation and recovery tests use a temporary sandbox."""
import fcntl
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('updater', Path(__file__).with_name('tailscale-upgrade.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.base = self.root / 'tailscale'
        for name in ('bin', 'state', 'run', 'updates', 'backups'):
            (self.base / name).mkdir(parents=True, exist_ok=True)
        self.updates = self.base / 'updates'
        for name in ('tailscale', 'tailscaled'):
            (self.base / 'bin' / name).write_text('1.0.0')
        (self.base / 'enabled').touch()
        (self.base / 'state/identity').write_text('original-state')
        self.payload = self.root / 'payload'
        self.payload.mkdir()
        self.download_work = self.root / 'download-work'
        self.download_work.mkdir()
        for name in ('tailscale', 'tailscaled'):
            (self.payload / name).write_text('1.1.0')
        self.recover = self.root / 'recover.sh'
        content = Path(__file__).with_name('tailscale-upgrade-recover.sh').read_text()
        self.recover.write_text(content.replace('BASE=/data/adb/tailscale', 'BASE=' + str(self.base)))
        self.patches = [patch.object(m, name, value) for name, value in {
            'BASE':self.base, 'UPDATES':self.updates, 'STATUS':self.updates/'status.json',
            'POLICY':self.updates/'policy.json', 'RECOVER':self.recover}.items()]
        for p in self.patches:p.start()
        self.task = {'id':'a'*32, 'kind':'upgrade', 'running':True, 'phase':'QUEUED'}
        m.atomic(m.STATUS, self.task)

    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.temp.cleanup()

    def control(self, action):
        if action == 'stop':(self.base/'enabled').unlink(missing_ok=True)
        else:(self.base/'enabled').touch()

    def binary_version(self, path, *args):
        return Path(path).read_text()

    def test_success_backs_up_pair_and_keeps_state(self):
        with patch.object(m,'version',self.binary_version),patch.object(m,'control',self.control),patch.object(m,'healthy'):
            m.transaction(self.payload,'1.1.0',{'original':True},self.task)
        self.assertEqual((self.base/'bin/tailscale').read_text(),'1.1.0')
        self.assertEqual((self.base/'bin/tailscaled').read_text(),'1.1.0')
        backup=m.backup_version()
        self.assertEqual((backup/'state/identity').read_text(),'original-state')
        self.assertEqual((self.base/'state/identity').read_text(),'original-state')
        self.assertFalse((self.updates/'pending').exists())
        self.assertEqual(m.read_json(m.STATUS)['phase'],'SUCCEEDED')

    def test_failed_health_restores_pair_and_migrated_state(self):
        def healthy(before, expected):
            if expected=='1.1.0':
                (self.base/'state/identity').write_text('new-format')
                raise RuntimeError('route check failed')
            self.assertEqual((self.base/'state/identity').read_text(),'original-state')
            self.assertEqual((self.base/'bin/tailscale').read_text(),'1.0.0')
            self.assertEqual((self.base/'bin/tailscaled').read_text(),'1.0.0')
        with patch.object(m,'version',self.binary_version),patch.object(m,'control',self.control),patch.object(m,'healthy',healthy):
            with self.assertRaisesRegex(RuntimeError,'route check'):
                m.transaction(self.payload,'1.1.0',{},self.task)
        data=m.read_json(m.STATUS)
        self.assertTrue(data['rolledBack'])
        self.assertEqual(data['phase'],'ROLLED_BACK')
        self.assertTrue((self.base/'enabled').exists())

    def test_manual_rollback_restores_selected_state_and_backs_up_current_state(self):
        saved=self.root/'selected-state';saved.mkdir()
        (saved/'identity').write_text('selected-old-state')
        for name in ('tailscale','tailscaled'):
            (self.base/'bin'/name).write_text('1.1.0')
            (self.payload/name).write_text('1.0.0')
        (self.base/'state/identity').write_text('current-state')
        def check(before,expected):
            self.assertEqual(before,{'selected':True})
            self.assertEqual(expected,'1.0.0')
            self.assertEqual((self.base/'state/identity').read_text(),'selected-old-state')
        with patch.object(m,'version',self.binary_version),patch.object(m,'control',self.control),patch.object(m,'healthy',check):
            m.transaction(self.payload,'1.0.0',{'current':True},self.task,restore_state=saved,expected={'selected':True})
        backup=m.backup_version()
        self.assertEqual((backup/'version').read_text(),'1.1.0')
        self.assertEqual((backup/'state/identity').read_text(),'current-state')

    def journal(self, phase):
        backup=self.base/'backups'/('upgrade-'+self.task['id'])
        backup.mkdir()
        for name in ('tailscale','tailscaled'):
            (backup/name).write_text('1.0.0')
        (backup/'binaries.sha256').write_text(''.join(hashlib.sha256((backup/n).read_bytes()).hexdigest()+'  '+n+'\n' for n in ('tailscale','tailscaled')))
        (backup/'version').write_text('1.0.0')
        (backup/'was-enabled').touch()
        shutil.copytree(self.base/'state',backup/'state')
        pending=self.updates/'pending';pending.mkdir()
        for name,value in {'id':self.task['id'],'backup':str(backup),'phase':phase,'target':'1.1.0'}.items():
            (pending/name).write_text(value)
        return backup

    def test_boot_recovery_repairs_half_installed_pair_without_python(self):
        self.journal('switching')
        (self.base/'bin/tailscale').write_text('1.1.0')
        (self.base/'state/identity').write_text('new-format')
        subprocess.run(['/system/bin/sh',str(self.recover),'tick'],check=True)
        self.assertEqual((self.base/'bin/tailscale').read_text(),'1.0.0')
        self.assertEqual((self.base/'bin/tailscaled').read_text(),'1.0.0')
        self.assertEqual((self.base/'state/identity').read_text(),'original-state')
        self.assertEqual(m.read_json(m.STATUS)['phase'],'RECOVERED')
        self.assertFalse((self.updates/'pending').exists())

    def test_committed_recovery_does_not_downgrade_verified_install(self):
        self.journal('committed')
        for name in ('tailscale','tailscaled'):(self.base/'bin'/name).write_text('1.1.0')
        subprocess.run(['/system/bin/sh',str(self.recover),'tick'],check=True)
        self.assertEqual((self.base/'bin/tailscale').read_text(),'1.1.0')
        self.assertEqual(m.read_json(m.STATUS)['phase'],'SUCCEEDED')

    def test_recovery_refuses_to_touch_live_transaction(self):
        self.journal('switching')
        lock=m.lock_worker()
        try:subprocess.run(['/system/bin/sh',str(self.recover),'tick'],check=True)
        finally:lock.close()
        self.assertTrue((self.updates/'pending').exists())

    def test_control_refuses_conflicting_actions_during_upgrade(self):
        script=self.root/'control.sh'
        script.write_text(Path(__file__).with_name('tailscale-control.sh').read_text().replace('BASE=/data/adb/tailscale','BASE='+str(self.base)))
        lock=m.lock_worker()
        try:
            for action in ('start','stop','restart','login','reauth'):
                result=subprocess.run(['/system/bin/sh',str(script),action],capture_output=True)
                self.assertNotEqual(result.returncode,0)
                self.assertIn('正在升级'.encode(),result.stderr)
        finally:lock.close()
        self.assertTrue((self.base/'enabled').exists())

    def test_auto_is_disabled_by_default_and_does_not_spawn_worker(self):
        self.assertEqual(m.policy(),{'enabled':False,'hour':4})
        with patch.object(m.subprocess,'Popen') as spawn:
            m.start('upgrade',automatic=True)
        spawn.assert_not_called()

    def test_auto_rechecks_policy_after_download_before_install(self):
        before={'status':{'BackendState':'Running','Self':{'Online':True}}}
        release={'published_at':'2026-01-01T00:00:00Z'}
        self.task['automatic']=True
        with patch.object(m,'snapshot',return_value=before),patch.object(m,'version',return_value='1.0.0'),patch.object(m,'latest',return_value=('1.1.0','package.tgz')),patch.object(m,'get',return_value=json.dumps(release).encode()),patch.object(m,'busy',return_value=False),patch.object(m,'payload',return_value=self.payload),patch.object(m,'preflight'),patch.object(m,'maintenance_window',return_value=False),patch.object(m,'transaction') as install:
            m.run(self.task)
        install.assert_not_called()
        self.assertEqual(m.read_json(m.STATUS)['phase'],'DEFERRED')

    def test_inherited_lock_survives_request_process_releasing_its_copy(self):
        lock=m.lock_worker()
        code='import sys; print("ready",flush=True); sys.stdin.readline()'
        child=subprocess.Popen([sys.executable,'-c',code],pass_fds=(lock.fileno(),),stdin=subprocess.PIPE,stdout=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline().strip(),b'ready')
            lock.close()
            self.assertIsNone(m.lock_worker())
        finally:child.communicate(b'finish\n',timeout=5)
        unlocked=m.lock_worker();self.assertIsNotNone(unlocked);unlocked.close()

    def test_uptodate_does_not_download_or_restart(self):
        before={'status':{'BackendState':'Running','Self':{'Online':True}}}
        with patch.object(m,'snapshot',return_value=before),patch.object(m,'version',return_value='1.0.0'),patch.object(m,'latest',return_value=('1.0.0','package.tgz')),patch.object(m,'payload') as download,patch.object(m,'control') as control:
            m.run(self.task)
        download.assert_not_called();control.assert_not_called()
        self.assertEqual(m.read_json(m.STATUS)['phase'],'UP_TO_DATE')

    def test_bad_checksum_rejected_before_install(self):
        class Response(io.BytesIO):
            headers={}
            def geturl(self):return m.OFFICIAL+'package.tgz'
        class HTTP:
            def open(self,*args,**kwargs):return Response(b'not a valid archive')
        with patch.object(m,'get',return_value=b'0'*64),patch.object(m,'HTTP',HTTP()):
            with self.assertRaisesRegex(RuntimeError,'SHA256'):
                m.payload('1.1.0','package.tgz',self.download_work)
        self.assertEqual((self.base/'bin/tailscale').read_text(),'1.0.0')

    def test_archive_symlink_is_rejected_without_extracting(self):
        buf=io.BytesIO()
        with tarfile.open(fileobj=buf,mode='w:gz') as tar:
            info=tarfile.TarInfo('tailscale_1.1.0_arm64/tailscale')
            info.type=tarfile.SYMTYPE;info.linkname='/system/bin/sh';tar.addfile(info)
        data=buf.getvalue()
        class Response(io.BytesIO):
            headers={}
            def geturl(self):return m.OFFICIAL+'package.tgz'
        class HTTP:
            def open(self,*args,**kwargs):return Response(data)
        with patch.object(m,'get',return_value=hashlib.sha256(data).hexdigest().encode()),patch.object(m,'HTTP',HTTP()):
            with self.assertRaisesRegex(RuntimeError,'无效程序'):
                m.payload('1.1.0','package.tgz',self.download_work)

    def test_wrong_architecture_rejected_before_execution(self):
        with patch.object(m,'version') as execute:
            with self.assertRaisesRegex(RuntimeError,'ARM64'):
                m.preflight(self.payload,'1.1.0')
        execute.assert_not_called()

    def test_backup_pointer_cannot_escape_root_backup_directory(self):
        m.atomic(self.updates/'last-backup','/system')
        with self.assertRaisesRegex(RuntimeError,'恢复点无效'):m.backup_version()


if __name__=='__main__':unittest.main()
