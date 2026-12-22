import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from application_import import extract_application


class ApplicationImportTests(unittest.TestCase):
    def test_valid_archive_and_unsafe_members(self):
        for name, kind, valid in [('auto-update.py', 'file', True), ('../outside', 'file', False),
                                  ('/outside', 'file', False), ('app/link', 'symlink', False),
                                  ('app\\outside', 'file', False)]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                archive = root / 'source.tar.gz'
                with tarfile.open(archive, 'w:gz') as output:
                    member = tarfile.TarInfo(name)
                    if kind == 'symlink':
                        member.type = tarfile.SYMTYPE
                        member.linkname = '/outside'
                        output.addfile(member)
                    else:
                        member.size = 4
                        output.addfile(member, io.BytesIO(b'code'))
                checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
                if valid:
                    extract_application(archive, root / 'app', checksum)
                    self.assertEqual((root / 'app/auto-update.py').read_bytes(), b'code')
                else:
                    with self.assertRaises(RuntimeError):
                        extract_application(archive, root / 'app', checksum)

    def test_checksum_failure_does_not_create_destination(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'source').write_bytes(b'bad')
            with self.assertRaisesRegex(RuntimeError, 'checksum'):
                extract_application(root / 'source', root / 'app', '0' * 64)
            self.assertFalse((root / 'app').exists())


if __name__ == '__main__': unittest.main()
