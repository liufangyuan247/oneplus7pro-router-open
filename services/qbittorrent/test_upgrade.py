import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('upgrader', Path(__file__).with_name('upgrade-qbittorrent.py'))
upgrader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrader)


class UpgradeBrokerTests(unittest.TestCase):
    def test_legacy_entrypoint_only_submits_protected_job(self):
        with patch('sys.argv', ['upgrade']), patch.object(upgrader.os, 'geteuid', return_value=10000), patch.object(upgrader.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='{"task":{"phase":"QUEUED"}}')) as run:
            result = upgrader.main()
        self.assertTrue(result['queued'])
        self.assertEqual(run.call_args.args[0], [upgrader.SU, '-c', upgrader.BROKER + ' upgrade ' + upgrader.SERVICE])

    def test_broker_failure_never_falls_back_to_package_install(self):
        with patch('sys.argv', ['upgrade']), patch.object(upgrader.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stdout='unavailable')) as run:
            with self.assertRaises(RuntimeError): upgrader.main()
        self.assertEqual(run.call_count, 1)


if __name__ == '__main__':
    unittest.main()
