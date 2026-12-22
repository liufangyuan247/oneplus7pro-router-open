"""Controller publication fault injection. All paths are temporary fixtures."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('controller_installer', Path(__file__).with_name('install-controller.py'))
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class PowerLoss(BaseException):
    pass


class ControllerTests(unittest.TestCase):
    def test_previous_complete_inventory_survives_a_new_module(self):
        old_files = {k: v for k, v in installer.FILES.items() if k != 'application_import.py'}
        with patch.object(installer, 'FILES', old_files):
            self.write_stage('old')
            old = self.install()['current']
        self.write_stage('new')
        result = self.install()
        self.assertEqual(result['previous'], old)
        self.assertNotEqual(result['current'], old)
        installer.verify_snapshot(self.root, old, self.owner)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.root, self.home, self.stage = [self.folder / item for item in ('root', 'home', 'stage')]
        self.rescue = self.folder / 'rescue/recover-cpa.sh'
        for path in (self.root, self.home / 'router-data', self.stage, self.rescue.parent): path.mkdir(parents=True)
        self.owner = (os.getuid(), os.getgid())
        self.addCleanup(self.temp.cleanup)
        self.special = self.root / 'bin/browser-release-sandbox'
        self.special.parent.mkdir()
        self.special.write_bytes(b'never change this unrelated browser helper')
        self.special.chmod(0o700)
        self.special_inode = self.special.stat().st_ino
        self.protected = self.root / 'kms/sentinel'
        self.protected.parent.mkdir()
        self.protected.write_bytes(b'protected fixture')
        self.write_stage('new')

    def payload(self, name, version):
        if name == 'release-manager.py':
            return ("import sys,json\nfrom pathlib import Path\n"
                    "sys.path.insert(0,str(Path(__file__).resolve().parent))\nimport release_services\n"
                    f"VERSION={version!r}\nSCRIPT=Path(__file__).resolve()\nCONTROLLER=SCRIPT.parent.parent\n"
                    "def manifest(*a): return VERSION\ndef healthy(*a): return True\n"
                    "def identity(): return sys.modules[__name__]\n"
                    "if __name__=='__main__':print(json.dumps({'version':VERSION,'dependency':release_services.VERSION,'file':__file__,'script':str(SCRIPT)}))\n").encode()
        if name.endswith('.py'): return f"VERSION={version!r}\n".encode()
        return f"#!/system/bin/sh\nprintf '%s\\n' '{version}'\n".encode()

    def write_stage(self, version):
        expected = {}
        for name in installer.FILES:
            data = self.payload(name, version)
            (self.stage / name).write_bytes(data)
            expected[name] = hashlib.sha256(data).hexdigest()
        (self.stage / 'controller-sha256.json').write_text(json.dumps(expected))

    def legacy(self, version='old'):
        for name in installer.FILES:
            if name == 'retire-legacy.py': continue  # A newly introduced tool.
            target = installer.target_for(self.root, self.rescue, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.payload(name, version))
            target.chmod(installer.mode_for(name))
        (self.home / 'router-data/service-releases').symlink_to(self.root)

    def install(self, fault=lambda _: None):
        return installer.install_controller(self.root, self.home, self.stage, self.rescue,
                                            owner=self.owner, python=sys.executable, fault=fault)

    def read_entry(self):
        # A fresh interpreter reflects real CLI/import invocations and avoids
        # intentionally pinned module caches from a previous controller version.
        entry = self.root / 'manager/release-manager.py'
        code = ("import importlib.util,sys,json\n"
                f"s=importlib.util.spec_from_file_location('fixture_manager',{str(entry)!r})\n"
                "m=importlib.util.module_from_spec(s);sys.modules[s.name]=m;s.loader.exec_module(m)\n"
                "print(json.dumps({'version':m.manifest(),'dependency':m.release_services.VERSION,"
                "'identity':m.identity() is m,'file':m.__file__,'script':str(m.SCRIPT),"
                "'native':str(m.CONTROLLER/'bin/router-release-sandbox'),'healthy':m.healthy()}))\n")
        result = subprocess.run([sys.executable, '-I', '-B', '-c', code], capture_output=True, text=True, timeout=10)
        if result.returncode: self.fail(result.stderr)
        return json.loads(result.stdout)

    def unaffected(self):
        self.assertEqual(self.special.read_bytes(), b'never change this unrelated browser helper')
        self.assertEqual(self.special.stat().st_ino, self.special_inode)
        self.assertEqual(self.protected.read_bytes(), b'protected fixture')
        self.assertEqual(list(self.protected.parent.iterdir()), [self.protected])

    def test_first_conversion_keeps_coherent_legacy_until_single_activation(self):
        self.legacy()
        seen = []
        def inspect(point):
            if point.startswith('entry:') or point == 'before-activate':
                value = self.read_entry()
                self.assertEqual((value['version'], value['dependency']), ('old', 'old'))
                self.assertTrue(value['identity']); self.assertTrue(value['healthy'])
                seen.append(point)
        result = self.install(inspect)
        value = self.read_entry()
        self.assertEqual((value['version'], value['dependency']), ('new', 'new'))
        self.assertTrue(value['identity'])
        snapshot = self.root / 'controller-releases' / result['current']
        self.assertEqual(Path(value['file']), snapshot / 'manager/release-manager.py')
        self.assertEqual(Path(value['script']), snapshot / 'manager/release-manager.py')
        self.assertEqual(Path(value['native']), snapshot / 'bin/router-release-sandbox')
        self.assertEqual(len(seen), len(installer.FILES) + 1)
        self.assertTrue(installer.selected(self.root, 'controller-previous'))
        self.unaffected()

    def test_every_bootstrap_boundary_resumes_without_stage(self):
        boundaries = ['journal', 'bootstrap-pointer', *['entry:' + name for name in installer.FILES], 'before-activate', 'activated']
        for boundary in boundaries:
            with self.subTest(boundary=boundary):
                # Each interruption gets a distinct fixture root.
                nested = ControllerTests('runTest'); nested.setUp()
                try:
                    nested.legacy()
                    def crash(point):
                        if point == boundary: raise PowerLoss(point)
                    with self.assertRaises(PowerLoss): nested.install(crash)
                    if (nested.root / 'controller-current').exists():
                        value = nested.read_entry()
                        self.assertEqual(value['version'], value['dependency'])
                    # Journal recovery must use only validated root snapshots.
                    nested.stage.rename(nested.folder / 'stage-unavailable')
                    result = nested.install()
                    self.assertTrue(result['resumed'])
                    self.assertEqual(nested.read_entry()['version'], 'new')
                    self.assertFalse((nested.root / 'controller-install.pending.json').exists())
                    nested.unaffected()
                finally: nested.doCleanups()

    def test_root_copy_ignores_stage_changes_after_sealing(self):
        self.legacy()
        def mutate(point):
            if point == 'sealed:release':
                for name in installer.FILES: (self.stage / name).write_bytes(b'tampered after root copy')
        self.install(mutate)
        self.assertEqual(self.read_entry()['version'], 'new')
        self.unaffected()

    def test_stage_change_during_copy_cannot_change_active_controller(self):
        self.legacy()
        before = (self.root / 'manager/release-manager.py').read_bytes()
        def mutate(point):
            if point == 'copied:release_services.py': (self.stage / 'app_runtime.py').write_bytes(b'tampered while copying')
        with self.assertRaisesRegex(RuntimeError, 'checksum'): self.install(mutate)
        self.assertFalse((self.root / 'controller-current').exists())
        self.assertEqual((self.root / 'manager/release-manager.py').read_bytes(), before)
        self.unaffected()

    def test_stage_directory_replacement_does_not_redirect_open_copy(self):
        self.legacy()
        original = self.stage
        changed = False
        def swap(point):
            nonlocal changed
            if point == 'copied:release_services.py' and not changed:
                changed = True; original.rename(self.folder / 'original-stage')
                original.mkdir()
                for name in installer.FILES: (original / name).write_bytes(b'wrong directory')
        self.install(swap)
        self.assertEqual(self.read_entry()['version'], 'new')

    def test_next_update_switches_only_pointer_and_preserves_ingress_inodes(self):
        self.legacy(); first = self.install()
        before = {name: installer.target_for(self.root, self.rescue, name).stat().st_ino for name in installer.FILES}
        self.write_stage('third'); second = self.install()
        self.assertNotEqual(first['current'], second['current'])
        self.assertEqual(installer.selected(self.root, 'controller-previous'), first['current'])
        self.assertEqual(self.read_entry()['version'], 'third')
        for name in installer.FILES: self.assertEqual(installer.target_for(self.root, self.rescue, name).stat().st_ino, before[name])
        self.assertTrue(self.install()['alreadyInstalled'])
        self.unaffected()

    def test_corrupt_sealed_candidate_blocks_resume_without_changing_active(self):
        self.legacy()
        with self.assertRaises(PowerLoss): self.install(lambda point: (_ for _ in ()).throw(PowerLoss()) if point == 'before-activate' else None)
        journal = json.loads((self.root / 'controller-install.pending.json').read_text())
        candidate = self.root / 'controller-releases' / journal['new'] / 'manager/release-manager.py'
        candidate.write_bytes(b'corrupt root copy')
        with self.assertRaisesRegex(RuntimeError, 'checksum'): self.install()
        self.assertEqual(self.read_entry()['version'], 'old')

    def test_fresh_install_and_cli_exec_preserve_main_identity(self):
        result = self.install()
        entry = self.root / 'manager/release-manager.py'
        response = subprocess.run([sys.executable, '-I', '-B', str(entry)], capture_output=True, text=True, timeout=10)
        self.assertEqual(response.returncode, 0, response.stderr)
        value = json.loads(response.stdout)
        self.assertEqual((value['version'], value['dependency']), ('new', 'new'))
        self.assertIn(result['current'], value['file'])
        self.assertTrue((self.home / 'router-data/service-releases').is_symlink())
        self.unaffected()


if __name__ == '__main__': unittest.main(verbosity=2)
