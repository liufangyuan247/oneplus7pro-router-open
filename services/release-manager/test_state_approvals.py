import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
import state_approvals as approvals


class StateApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / 'openlist'
        (self.folder / 'compatibility-reports').mkdir(parents=True)
        self.old = {'version': 'v4.2.9', 'binary': 'bin/openlist', 'files': {'bin/openlist': 'a' * 64, 'run': 'b' * 64, 'lib/libz.so.1': 'c' * 64}}
        self.new = copy.deepcopy(self.old)
        self.new['version'] = 'v4.2.10'
        self.new['files']['bin/openlist'] = 'd' * 64

    def artifact(self, data):
        files = approvals.runtime_files(data)
        return {'version': data['version'], 'sha256': data['files'][data['binary']], 'runtimeFiles': files, 'runtimeSha256': approvals.canonical_hash(files)}

    def report(self):
        return {'kind': 'isolated-state-roundtrip', 'service': 'openlist', 'status': 'PASSED_STATE_ROUNDTRIP',
                'compatible': True, 'isolationVerified': True,
                'isolation': {'privateMounts': True, 'privateNetwork': True, 'privateRootfs': True, 'candidateRunsAsRoot': False, 'hostProcfsExposed': False},
                'source': self.artifact(self.old), 'candidate': self.artifact(self.new),
                'sequence': [{'artifact': name, 'ready': True, 'openedPrivateState': True, 'changedProtectedObjects': []} for name in ('source', 'candidate', 'source')]}

    def install(self, report):
        checksum = approvals.canonical_hash(report)
        (self.folder / 'compatibility-reports' / (checksum + '.json')).write_text(json.dumps(report))
        (self.folder / 'state-compatibility.json').write_text(json.dumps({'validatedPairs': [{'reportSha256': checksum}]}))

    def test_plain_version_pair_never_approves_a_different_program(self):
        (self.folder / 'state-compatibility.json').write_text('{"compatiblePairs":[["v4.2.9","v4.2.10"]]}')
        with self.assertRaises(RuntimeError): approvals.require_approval(self.root, 'openlist', self.old, self.new, owner=os.getuid())

    def test_exact_program_and_runtime_approved_both_directions(self):
        self.install(self.report())
        approvals.require_approval(self.root, 'openlist', self.old, self.new, owner=os.getuid())
        approvals.require_approval(self.root, 'openlist', self.new, self.old, owner=os.getuid())
        changed = copy.deepcopy(self.new)
        changed['files']['bin/openlist'] = 'e' * 64
        with self.assertRaises(RuntimeError): approvals.require_approval(self.root, 'openlist', self.old, changed, owner=os.getuid())

    def test_changed_runtime_or_state_loss_is_not_approved(self):
        self.install(self.report())
        changed = copy.deepcopy(self.new)
        changed['files']['lib/libz.so.1'] = 'f' * 64
        with self.assertRaises(RuntimeError): approvals.require_approval(self.root, 'openlist', self.old, changed, owner=os.getuid())
        report = self.report()
        report['sequence'][1]['changedProtectedObjects'] = ['user-settings']
        with self.assertRaises(RuntimeError): approvals.validate_report(report, 'openlist')

    def test_only_identical_library_alias_addition_is_exempt(self):
        changed = copy.deepcopy(self.old)
        changed['files']['lib/libz.so'] = 'c' * 64
        self.assertFalse(approvals.needs_report('openlist', self.old, changed))
        changed['files']['lib/libz.so'] = 'f' * 64
        self.assertTrue(approvals.needs_report('openlist', self.old, changed))

    def test_evidence_symlink_and_writable_policy_are_rejected(self):
        self.install(self.report())
        policy = self.folder / 'state-compatibility.json'
        policy.chmod(0o666)
        with self.assertRaises(RuntimeError): approvals.require_approval(self.root, 'openlist', self.old, self.new, owner=os.getuid())
        policy.chmod(0o600)
        real = self.folder / 'saved.json'
        policy.rename(real)
        policy.symlink_to(real)
        with self.assertRaises(RuntimeError): approvals.require_approval(self.root, 'openlist', self.old, self.new, owner=os.getuid())


if __name__ == '__main__':
    unittest.main()
