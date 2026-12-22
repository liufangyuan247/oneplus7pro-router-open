"""Package source failures use fresh private indexes; no live APT writes."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('package_manager_fixture', Path(__file__).with_name('release-manager.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class PackageDownloadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base, self.work = self.root / 'prefix', self.root / 'job'
        (self.base / 'etc/apt/sources.list.d').mkdir(parents=True)
        self.work.mkdir()
        self.source = self.base / 'etc/apt/sources.list'
        self.source.write_text('deb https://mirror.example/termux/termux-main stable main\n')
        (self.base / 'etc/apt/sources.list.d/x11.list').write_text(
            'deb [signed-by=/fixed/key.gpg] https://mirror.example/termux/termux-x11 x11 main\n')
        self.patcher = patch.object(m, 'BASE', self.base)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_indexes_cache_logs_are_private_and_hooks_not_inherited(self):
        original = self.source.read_bytes()
        before = dict(os.environ)
        env = m.private_apt_environment(self.work)
        config = Path(env['APT_CONFIG'])
        values = {line.split(' ', 1)[0]: json.loads(line.split(' ', 1)[1][:-1])
                  for line in config.read_text().splitlines()}
        for name in ('Dir::State', 'Dir::State::lists', 'Dir::Cache', 'Dir::Cache::pkgcache',
                     'Dir::Cache::srcpkgcache', 'Dir::Cache::archives', 'Dir::Log'):
            self.assertTrue(Path(values[name]).is_relative_to(self.work))
        self.assertEqual(values['Dir::State::status'], str(self.base / 'var/lib/dpkg/status'))
        self.assertEqual(values['Dir::Etc::parts'], '-')
        self.assertEqual(values['Dir::Etc::main'], '-')
        for name in ('APT::Get::AllowUnauthenticated', 'Acquire::AllowInsecureRepositories',
                     'Acquire::AllowDowngradeToInsecureRepositories'):
            self.assertEqual(values[name], 'false')
        self.assertEqual(before, dict(os.environ))
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse((self.base / 'var').exists())

    def test_official_fallback_preserves_suites_key_options_and_custom_sources(self):
        source = self.base / 'etc/apt/sources.list.d/custom.sources'
        source.write_text('Types: deb\nURIs: https://custom.example/archive\nSuites: stable\n')
        env = m.private_apt_environment(self.work, official=True)
        apt = Path(env['APT_CONFIG']).parent
        self.assertEqual((apt / 'sources.list').read_text(),
                         'deb https://packages.termux.dev/apt/termux-main stable main\n')
        self.assertEqual((apt / 'sources.list.d/x11.list').read_text(),
                         'deb [signed-by=/fixed/key.gpg] https://packages.termux.dev/apt/termux-x11 x11 main\n')
        self.assertEqual((apt / 'sources.list.d/custom.sources').read_bytes(), source.read_bytes())
        self.assertIn('mirror.example', self.source.read_text())

    def test_update_precedes_resolution_and_download_uses_same_private_config(self):
        env = m.private_apt_environment(self.work)
        calls = []
        def command(args, **kwargs):
            args = list(map(str, args)); calls.append((args, kwargs))
            if args[1:] == ['update', '--error-on=any']: return ''
            if 'policy' in args: return '  Candidate: 1.2.3\n'
            if 'show' in args: return 'Package: sample\nVersion: 1.2.3\n'
            if 'download' in args:
                (kwargs['cwd'] / 'sample.deb').write_bytes(b'archive')
                return ''
            if '-x' in args: return ''
            raise AssertionError(args)
        with patch.object(m, 'command', side_effect=command):
            _, debs = m.acquire_package_attempt('sample', self.work, env, {})
        self.assertEqual(calls[0][0][1:], ['update', '--error-on=any'])
        for args, kwargs in calls:
            if Path(args[0]).name.startswith('apt-'):
                self.assertEqual(kwargs['env']['APT_CONFIG'], env['APT_CONFIG'])
        self.assertEqual(debs[0]['version'], '1.2.3')
        self.assertFalse(any('install' in args or 'upgrade' in args for args, _ in calls))

    def test_failed_mirror_restarts_whole_closure_without_partial_files(self):
        attempts = []
        def attempt(package, work, env, progress):
            attempts.append((work, env))
            if len(attempts) == 1:
                (work / 'partial-archive').write_bytes(b'old dependency')
                raise RuntimeError('mirror archive HTTP 404')
            self.assertFalse((work / 'partial-archive').exists())
            self.assertIn('packages.termux.dev', (work / 'apt/sources.list').read_text())
            return work / 'clean-prefix', [{'name': package, 'version': '2'}]
        with patch.object(m, 'acquire_package_attempt', side_effect=attempt):
            prefix, packages = m.acquire_packages('sample', self.work)
        self.assertEqual(len(attempts), 2)
        self.assertNotEqual(attempts[0][1]['APT_CONFIG'], attempts[1][1]['APT_CONFIG'])
        self.assertTrue(prefix.is_relative_to(self.work / 'package-attempt-1'))
        self.assertEqual(packages[0]['version'], '2')

    def test_failed_signature_or_download_never_uses_stale_global_index(self):
        def attempt(package, work, env, progress):
            progress.update(stage='download', package='glib')
            raise RuntimeError('signature/network error stays in private log')
        with patch.object(m, 'acquire_package_attempt', side_effect=attempt) as run:
            with self.assertRaisesRegex(RuntimeError, '依赖包下载失败（glib）'):
                m.acquire_packages('sample', self.work)
        self.assertEqual(run.call_count, 2)
        self.assertFalse((self.base / 'var').exists())

    def test_public_error_accepts_only_fixed_stage_and_valid_package_name(self):
        path = self.work / 'preparation-error.json'
        path.write_text(json.dumps({'kind': 'package-acquisition', 'stage': 'download',
                                    'package': 'https://private.example/secret'}))
        self.assertNotIn('secret', m.package_preparation_error(self.work))
        path.unlink()
        path.symlink_to(self.source)
        self.assertIn('请查看发布任务日志', m.package_preparation_error(self.work))

    def test_promote_reuses_only_selected_sealed_artifact_without_downloading(self):
        root = self.root / 'releases'
        identity, selected = 'a' * 32, 'b' * 32
        job = root / 'jobs' / identity
        job.mkdir(parents=True)
        (job / 'request.json').write_text(json.dumps({'action': 'promote', 'selected': selected}))
        candidate = {'id': selected}
        with patch.object(m, 'ROOT', root), patch.object(m, 'recover_one'), \
                patch.object(m, 'verify_release', return_value=candidate) as verify, \
                patch.object(m, 'switch') as switch, patch.object(m.subprocess, 'Popen') as prepare, \
                patch.object(m.os, 'close'):
            m.worker('qbittorrent', identity, 123)
        verify.assert_called_once_with(root / 'qbittorrent/releases' / selected, 'qbittorrent')
        switch.assert_called_once_with('qbittorrent', candidate)
        prepare.assert_not_called()

    def test_promote_rejects_missing_or_traversing_candidate_before_queue(self):
        root = self.root / 'release-root'
        root.mkdir()
        for value in ('', '../candidate', 'c' * 31, 'C' * 32):
            with self.subTest(value=value), patch.object(m, 'ROOT', root), \
                    patch.object(m, '_start_locked') as start:
                with self.assertRaisesRegex(RuntimeError, 'sealed candidate'):
                    m.start('promote', 'qbittorrent', request_extra={'selected': value})
                start.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
