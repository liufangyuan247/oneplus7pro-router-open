"""Exercise inbox eligibility without running updates or accessing the network."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


class LocalInboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = Path(self.temp.name)
        self.updates = self.app / "updates"
        self.incoming = self.updates / "incoming"
        self.incoming.mkdir(parents=True)
        # The only fcntl use is the real daemon's main(), never invoked here.
        spec = importlib.util.spec_from_file_location("studioos_updater_test", Path(__file__).with_name("auto-update.py"))
        self.updater = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"fcntl": types.ModuleType("fcntl")}):
            spec.loader.exec_module(self.updater)
        self.updater.APP = self.app
        self.updater.UPDATES = self.updates
        self.current_id = "20261221T171223Z-1234abcd"
        self.selected = self.app / "current"
        self.selected.mkdir()
        # No symlink privileges are needed for these Windows-native tests.
        self.write(self.selected / "release.json", {"built_at": "20261221T171223Z"})
        self.write(self.updates / "config.json", {"enabled": True})
        original_resolve = Path.resolve
        def resolve(path, *args, **kwargs):
            if path == self.selected:
                return self.app / "releases" / self.current_id
            return original_resolve(path, *args, **kwargs)
        self.addCleanup(patch.stopall)
        patch.object(Path, "resolve", resolve).start()
        self.validate = patch.object(self.updater, "validate").start()
        self.apply = patch.object(self.updater, "apply").start()
        self.github = patch.object(self.updater, "github_candidate", return_value=None).start()

    @staticmethod
    def write(path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def inbox(self, release_id, built_at):
        hint = {"release_id": release_id, "built_at": built_at}
        self.write(self.incoming / "update.json", hint)
        return hint

    def test_old_inbox_skips_archive_and_keeps_channel_check(self):
        self.inbox("20261111T142155Z-0123abcd", "20261111T142155Z")
        self.updater.check()
        self.validate.assert_not_called()
        self.apply.assert_not_called()
        self.github.assert_called_once()

    def test_selected_inbox_is_not_revalidated_even_with_newer_hint(self):
        self.inbox(self.current_id, "20261222T170000Z")
        self.updater.check()
        self.validate.assert_not_called()
        self.apply.assert_not_called()

    def test_new_inbox_requires_complete_validation_before_apply(self):
        hint = self.inbox("20261222T170000Z-12345678", "20261222T170000Z")
        self.validate.return_value = hint
        self.updater.check()
        self.validate.assert_called_once_with(self.incoming)
        self.apply.assert_called_once_with(self.incoming, hint)
        self.github.assert_not_called()

    def test_invalid_new_inbox_never_applies(self):
        self.inbox("20261222T170000Z-12345678", "20261222T170000Z")
        self.validate.side_effect = ValueError("checksum mismatch")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.updater.check()
        self.apply.assert_not_called()

    def test_changed_descriptor_is_checked_after_validation(self):
        self.inbox("20261222T170000Z-12345678", "20261222T170000Z")
        self.validate.return_value = {"release_id": self.current_id, "built_at": "20261222T170000Z"}
        self.updater.check()
        self.apply.assert_not_called()
        self.github.assert_called_once()

    def test_runtime_incompatibility_keeps_channel_check(self):
        self.inbox("20261222T170000Z-12345678", "20261222T170000Z")
        self.validate.return_value = None
        self.updater.check()
        self.apply.assert_not_called()
        self.github.assert_called_once()


if __name__ == "__main__":
    unittest.main()
