import tempfile
from pathlib import Path
import unittest

from release_services import EXTRA_SPECS, binary_readiness, snapshot_resources


class AdditionalServiceTests(unittest.TestCase):
    def test_fixed_allowlist_excludes_protected_and_core_services(self):
        self.assertEqual(set(EXTRA_SPECS), {'aria2', 'caddy', 'adguardhome', 'router-admin', 'samba'})
        for name in ('kms', 'vlmcsd', 'sshd', '../samba'):
            self.assertNotIn(name, EXTRA_SPECS)
            with self.assertRaises(ValueError): binary_readiness(name)
        self.assertTrue(EXTRA_SPECS['router-admin']['skipVersionCommand'])

    def test_samba_modules_helpers_and_elf_closure_are_copied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prefix, dest = root / 'prefix', root / 'bundle'
            (prefix / 'lib/samba/vfs').mkdir(parents=True)
            (prefix / 'libexec/samba').mkdir(parents=True)
            (prefix / 'bin').mkdir()
            for relative in ('lib/samba/vfs/fixture.so', 'libexec/samba/samba-dcerpcd', 'bin/smbstatus'):
                (prefix / relative).write_bytes(b'\x7fELFfixture')
            pending = []
            copied = snapshot_resources(EXTRA_SPECS['samba'], prefix, dest, pending)
            self.assertEqual(set(copied), {'lib/samba/vfs/fixture.so', 'libexec/samba/samba-dcerpcd', 'bin/smbstatus'})
            self.assertEqual(len(pending), 3)
            for relative in copied:
                self.assertEqual((dest / relative).read_bytes(), b'\x7fELFfixture')
                self.assertFalse((dest / relative).is_symlink())

    def test_resource_links_cannot_escape_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prefix = root / 'prefix'
            (prefix / 'lib/samba').mkdir(parents=True)
            (prefix / 'libexec/samba').mkdir(parents=True)
            external = root / 'external'
            external.write_bytes(b'secret')
            (prefix / 'lib/samba/bad.so').symlink_to(external)
            with self.assertRaises(RuntimeError):
                snapshot_resources(EXTRA_SPECS['samba'], prefix, root / 'bundle', [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
