import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('app_runtime', Path(__file__).with_name('app_runtime.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class ApplicationSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home, self.prefix = self.root / 'home', self.root / 'usr'
        self.home.mkdir()
        self.prefix.mkdir()
        self.release = self.root / 'release'
        self.release.mkdir()

    def file(self, path, value='asset'):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        return path

    def pairdrop(self):
        current = self.home / 'router-apps/pairdrop/current'
        for name in ('server/index.js', 'public/index.html', 'node_modules/pkg/index.js'):
            self.file(current / name)
        self.file(current / 'package.json', json.dumps({'version': '1.11.2'}))
        return current

    def test_pairdrop_freezes_code_and_leaves_mailbox_external(self):
        current = self.pairdrop()
        private = self.file(self.home / 'router-data/pairdrop/mailbox/admin.key', 'private sentinel')
        self.file(current / '.env', 'private sentinel')
        plan = m.snapshot_application('pairdrop', self.release, home=self.home, prefix=self.prefix)
        self.assertEqual(plan['appVersion'], 'v1.11.2')
        self.assertEqual(plan['entry'], 'app/server/index.js')
        self.assertTrue((self.release / 'app/server/index.js').is_file())
        self.assertFalse((self.release / 'app/.env').exists())
        self.assertNotIn('private sentinel', ''.join(p.read_text() for p in self.release.rglob('*') if p.is_file()))
        self.assertEqual(private.read_text(), 'private sentinel')

    def test_asset_symlink_cannot_read_external_config(self):
        current = self.pairdrop()
        private = self.file(self.home / 'private.key', 'private sentinel')
        (current / 'node_modules/leak').symlink_to(private)
        with self.assertRaisesRegex(RuntimeError, 'escapes'):
            m.snapshot_application('pairdrop', self.release, home=self.home, prefix=self.prefix)

    def test_searxng_has_private_stdlib_packages_and_launcher(self):
        root = self.home / 'router-apps/searxng'
        current = root / 'current'
        self.file(current / 'UPSTREAM_VERSION', '2026.10.30\n')
        self.file(current / 'searx/__init__.py')
        packages = current / 'venv/lib/python3.14/site-packages'
        self.file(packages / 'waitress/__init__.py')
        native = self.file(packages / 'native.so', '\x7fELFfixture')
        self.file(root / 'serve.py')
        self.file(root / 'router_search.py')
        self.file(self.prefix / 'lib/python3.14/os.py')
        self.file(self.prefix / 'lib/python3.14/site-packages/base_only.py', 'must not copy')
        self.file(self.home / 'router-data/searxng/settings.yml', 'private sentinel')
        plan = m.snapshot_application('searxng', self.release, home=self.home, prefix=self.prefix)
        self.assertEqual(plan['appVersion'], 'v2026.10.30')
        self.assertEqual(plan['interpreter'], 'python3.14')
        self.assertEqual(plan['launchEnvironment']['PYTHONHOME'], '$HERE')
        self.assertEqual(plan['launchEnvironment']['PYTHONNOUSERSITE'], '1')
        self.assertTrue((self.release / 'lib/python3.14/os.py').is_file())
        self.assertFalse((self.release / 'lib/python3.14/site-packages').exists())
        self.assertIn(self.release / 'app/site-packages/native.so', plan['nativeFiles'])
        self.assertTrue((self.release / 'app/launcher/router_search.py').is_file())
        self.assertEqual(native.read_text(), '\x7fELFfixture')

    def test_python_path_hooks_fail_closed(self):
        packages = self.root / 'packages'
        packages.mkdir()
        path = packages / 'external.pth'
        for value in ('/data/data/com.termux/files/usr/lib/python3.14/site-packages', '../outside', 'import os; os.environ.clear()'):
            path.write_text(value)
            with self.assertRaises(RuntimeError): m.validate_pth(packages)
        path.write_text('# safe comment\nlocal_package\n')
        m.validate_pth(packages)

    def test_browser_runtime_remaps_package_links_and_excludes_profiles(self):
        current = self.home / 'router-apps/browser-mcp'
        self.file(current / 'server.mjs')
        self.file(current / 'browser.mjs')
        self.file(current / 'package.json', json.dumps({'version': '1.0.0'}))
        self.file(current / 'package-lock.json', '{}')
        self.file(current / 'node_modules/pkg/index.js')
        profile = self.file(current / 'profiles.json', 'private sentinel')
        runtime = current / 'runtime' / str(self.prefix).lstrip('/')
        shell = self.file(runtime / 'lib/chromium/headless_shell', '\x7fELFfixture')
        shell.chmod(0o755)
        library = self.file(runtime / 'lib/libfixture.so.1', '\x7fELFfixture')
        (runtime / 'lib/libfixture.so').symlink_to(self.prefix / 'lib/libfixture.so.1')
        self.file(current / 'state/session.private', 'private state sentinel')
        plan = m.snapshot_application('browser-mcp', self.release, home=self.home, prefix=self.prefix)
        copied = self.release / 'browser-runtime/lib/libfixture.so'
        self.assertTrue(copied.is_file())
        self.assertFalse(copied.is_symlink())
        self.assertEqual(copied.read_bytes(), library.read_bytes())
        self.assertFalse((self.release / 'app/profiles.json').exists())
        self.assertFalse((self.release / 'app/state').exists())
        self.assertEqual(plan['launchEnvironment']['BROWSER_MCP_CONFIG'], str(profile))
        self.assertNotIn(str(self.prefix), plan['launchEnvironment']['LD_LIBRARY_PATH'])
        self.assertEqual(plan['args'], ['--socket'])
        self.assertIn('browser-runtime/lib/chromium/headless_shell', plan['executableFiles'])

    def test_unknown_service_is_rejected(self):
        with self.assertRaises(RuntimeError):
            m.snapshot_application('kms', self.release, home=self.home, prefix=self.prefix)

    def test_updater_seals_only_maintenance_code_and_private_python(self):
        root = self.home / 'router-apps/studioos'
        self.file(root / 'auto-update.py', 'print("maintenance")')
        self.file(root / 'current/private-data.json', 'private sentinel')
        self.file(root / 'config/runtime.env', 'private sentinel')
        self.file(self.prefix / 'lib/python3.14/os.py')
        self.file(self.prefix / 'lib/python3.14/site-packages/unwanted.py', 'private sentinel')
        plan = m.snapshot_application('studioos-updater', self.release, home=self.home, prefix=self.prefix)
        self.assertEqual(plan['entry'], 'app/auto-update.py')
        self.assertEqual(plan['runtimeKind'], 'python')
        self.assertEqual(plan['launchEnvironment']['PYTHONHOME'], '$HERE')
        self.assertEqual(sorted(p.name for p in (self.release / 'app').iterdir()), ['auto-update.py'])
        self.assertFalse((self.release / 'lib/python3.14/site-packages').exists())

    def test_updater_operator_source_does_not_overwrite_running_source(self):
        original = self.file(self.home / 'router-apps/studioos/auto-update.py', 'old')
        source = self.root / 'verified-source'
        self.file(source / 'auto-update.py', 'new')
        self.file(self.prefix / 'lib/python3.14/os.py')
        m.snapshot_application('studioos-updater', self.release, home=self.home, prefix=self.prefix, source=source)
        self.assertEqual((self.release / 'app/auto-update.py').read_text(), 'new')
        self.assertEqual(original.read_text(), 'old')

    def test_migration_changes_complete_entry_and_drops_mutable_cwd(self):
        for name in m.APP_NAMES:
            path = '/data/local/router-releases/' + name + '/current/run'
            replacements = m.migration_replacements(name, path)
            self.assertEqual(replacements[0]['new'], "exec '" + path + "'")
            self.assertNotIn('server/index.js', replacements[0]['new'])
            if name in ('pairdrop', 'searxng'):
                self.assertEqual(len(replacements), 2)
                self.assertTrue(replacements[1]['old'].startswith('cd '))
            with self.assertRaises(RuntimeError):
                m.migration_replacements(name, '/data/local/other/run')


if __name__ == '__main__':
    unittest.main(verbosity=2)
