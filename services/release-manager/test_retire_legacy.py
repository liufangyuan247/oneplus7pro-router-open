"""Retirement and old-installer guards use disposable fixtures only."""
import fcntl
import importlib.util
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('retirement', Path(__file__).with_name('retire-legacy.py'))
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)

ADMIN_SCRIPTS = (
    'admin/backend/install-router-admin.sh',
    'admin/backend/deploy-router-admin-root.sh',
    'admin/backend/deploy-adguardhome-service-card.sh',
    'admin/backend/deploy-pairdrop-service-card.sh',
    'admin/backend/deploy-samba-service-card.sh',
    'admin/backend/deploy-studioos-service-card.sh',
    'admin/backend/deploy-subscription-relay.sh',
    'admin/backend/deploy-tailscale-updater.sh',
    'admin/backend/deploy-usage-keeper-service-card.sh',
)


class RetirementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.root, self.home, self.base = self.path / 'root', self.path / 'home', self.path / 'usr'
        self.root.mkdir()
        self.home.mkdir()
        (self.base / 'bin').mkdir(parents=True)
        for name, value in (('ROOT', self.root), ('HOME', self.home), ('BASE', self.base)):
            p = patch.object(r, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in (patch.object(r.os, 'geteuid', return_value=0), patch.object(r.os, 'chown'),
                  patch.object(r.subprocess, 'run', return_value=SimpleNamespace(returncode=0))):
            p.start()
            self.addCleanup(p.stop)

    def managed(self, name):
        (self.root / name / 'current').mkdir(parents=True)

    def test_stale_staged_upgrader_is_never_installed(self):
        self.managed('rclone')
        target = self.base / 'bin/upgrade-rclone.py'
        target.write_text('old live updater')
        target.chmod(0o700)
        staged = self.home / '.stage/release-manager-controller/upgrade-rclone.py'
        staged.parent.mkdir(parents=True)
        staged.write_text("raise RuntimeError('stale dpkg installer must not be installed')")
        self.assertEqual(r.retire_known_entrypoints(), 1)
        code = target.read_text()
        self.assertEqual(code, r.compatibility_shim('rclone'))
        self.assertNotIn('dpkg', code)
        self.assertNotIn('stale', code)
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)
        self.assertEqual(r.retire_known_entrypoints(), 0)

    def test_compatibility_shim_only_calls_fixed_broker_and_never_installs(self):
        namespace = {'__name__': 'fixture_shim'}
        exec(compile(r.compatibility_shim('qbittorrent'), '<private fixture>', 'exec'), namespace)
        with patch('sys.argv', ['fixture']), patch.object(namespace['subprocess'], 'run',
             return_value=SimpleNamespace(returncode=0, stdout='{"task":{"phase":"QUEUED"}}')) as run:
            result = namespace['main']()
        self.assertTrue(result['queued'])
        self.assertEqual(run.call_args.args[0], ['/data/local/router-releases/bin/router-release', 'upgrade', 'qbittorrent'])
        with self.assertRaises(RuntimeError):
            r.compatibility_shim('kms')

    def test_pairdrop_fixed_staging_entrypoint_is_guarded_and_history_is_untouched(self):
        self.managed('pairdrop')
        target = self.home / '.stage/pairdrop/deploy-pairdrop.sh'
        target.parent.mkdir(parents=True)
        old = '#!/system/bin/sh\necho legacy-body\n'
        target.write_text(old)
        history = self.home / '.stage/service-updates-20261218/evidence.sh'
        history.parent.mkdir(parents=True)
        history.write_text('incident evidence must remain unchanged')
        self.assertEqual(r.retire_known_entrypoints(), 1)
        self.assertIn('ISOLATED_RELEASE_LEGACY_BLOCK', target.read_text())
        self.assertEqual(history.read_text(), 'incident evidence must remain unchanged')
        self.assertEqual(r.retire_known_entrypoints(), 0)

    def test_all_paths_are_prechecked_before_first_write(self):
        self.managed('rclone')
        self.managed('qbittorrent')
        target = self.base / 'bin/upgrade-rclone.py'
        target.write_text('old live updater')
        external = self.path / 'external'
        external.write_text('do not alter this target')
        (self.base / 'bin/upgrade-qbittorrent.py').symlink_to(external)
        with self.assertRaisesRegex(RuntimeError, 'entrypoint link'):
            r.retire_known_entrypoints()
        self.assertEqual(target.read_text(), 'old live updater')
        self.assertEqual(external.read_text(), 'do not alter this target')

    def test_busy_transaction_prevents_retirement(self):
        self.managed('rclone')
        target = self.base / 'bin/upgrade-rclone.py'
        target.write_text('old live updater')
        with (self.root / 'transaction.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                r.main()
        self.assertEqual(target.read_text(), 'old live updater')


class RepositoryGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = Path(os.environ.get('LEGACY_TEST_REPO', Path(__file__).resolve().parents[2]))
        cls.shell = '/system/bin/sh' if Path('/system/bin/sh').exists() else '/bin/sh'

    def guard_prefix(self, relative, marker, end):
        source = (self.repo / relative).read_text()
        start = source.index(marker)
        self.assertLess(start, source.index('PREFIX='), 'Guard must precede original bootstrap work')
        tail = source[start:]
        return tail[:tail.index(end) + len(end)]

    def assert_guard_blocks(self, prefix, service):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / 'releases'
            pointer = root / service / 'current'
            pointer.parent.mkdir(parents=True)
            # A dangling selected pointer must also block a legacy deployment;
            # corruption is not a reason to silently replace the whole stack.
            pointer.symlink_to('missing-release')
            sentinel = Path(folder) / 'unexpected-body'
            prefix = prefix.replace('/data/local/router-releases', str(root))
            self.assertIn(str(root), prefix)
            script = '#!/system/bin/sh\nset -eu\n' + prefix + '\nprintf changed > ' + shlex.quote(str(sentinel)) + '\n'
            result = subprocess.run([self.shell, '-c', script], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse(sentinel.exists())

    def test_old_admin_deployers_cannot_overwrite_managed_binary_or_launcher(self):
        for relative in ADMIN_SCRIPTS:
            with self.subTest(script=relative):
                prefix = self.guard_prefix(relative, '# ISOLATED_RELEASE_LEGACY_ADMIN_BLOCK', '\nfi\n')
                self.assert_guard_blocks(prefix, 'router-admin')

    def test_original_whole_stack_installer_rejects_each_managed_service(self):
        relative = 'android/router-stack/install-termux.sh'
        prefix = self.guard_prefix(relative, '# ISOLATED_RELEASE_FIRST_INSTALL_ONLY', '\ndone\n')
        for service in ('rclone', 'qbittorrent', 'openlist', 'mihomo', 'cpa', 'cpa-usage-keeper',
                        'aria2', 'caddy', 'adguardhome', 'router-admin', 'samba', 'pairdrop', 'searxng', 'browser-mcp'):
            with self.subTest(service=service):
                self.assert_guard_blocks(prefix, service)

    def test_health_integration_does_not_install_user_staged_updaters(self):
        source = (self.repo / 'services/release-manager/install-integration.py').read_text()
        self.assertNotIn("changes[path] = (STAGE / ('upgrade-'", source)
        self.assertNotIn("STAGE / ('upgrade-'", source)


if __name__ == '__main__':
    unittest.main(verbosity=2)
