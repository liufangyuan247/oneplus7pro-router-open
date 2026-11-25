import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('share_path', Path(__file__).with_name('optimize-share-path.py'))
share_path = importlib.util.module_from_spec(spec)
spec.loader.exec_module(share_path)


class SharePathTests(unittest.TestCase):
    def test_replace_only_shared_path(self):
        text = ('[global]\n server signing = mandatory\n path = /other\n'
                '[Shared]\n path = /storage/emulated/0/RouterShare\n guest ok = no\n'
                '[Other]\n path = /keep\n')
        start, end = share_path.shared_path_span(text)
        changed = text[:start] + str(share_path.FAST) + text[end:]
        self.assertEqual(changed.replace(str(share_path.FAST), text[start:end]), text)
        self.assertIn('server signing = mandatory', changed)
        self.assertIn('[Other]\n path = /keep', changed)

    def test_crlf_and_case(self):
        text = '[SHARED]\r\n\tPATH = /custom\r\n[other]\r\n path = /second\r\n'
        start, end = share_path.shared_path_span(text)
        self.assertEqual(text[start:end], '/custom')

    def test_missing_or_duplicate_path_rejected(self):
        for text in ('[Other]\n path = /other\n', '[Shared]\n guest ok = no\n',
                     '[Shared]\n path = /first\n path = /second\n'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                share_path.shared_path_span(text)

    def test_same_directory_marker_is_removed(self):
        with tempfile.TemporaryDirectory() as temporary:
            normal = Path(temporary)
            self.assertTrue(share_path.same_directory(normal, normal))
            self.assertEqual(list(normal.iterdir()), [])

    def test_different_or_missing_directory_does_not_match(self):
        with tempfile.TemporaryDirectory() as temporary:
            normal = Path(temporary) / 'normal'
            fast = Path(temporary) / 'fast'
            normal.mkdir()
            self.assertFalse(share_path.same_directory(normal, fast))
            fast.mkdir()
            self.assertFalse(share_path.same_directory(normal, fast))
            self.assertEqual(list(normal.iterdir()), [])
            self.assertEqual(list(fast.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
