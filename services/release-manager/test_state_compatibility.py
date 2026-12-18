import importlib.util
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import struct
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location('compatibility', Path(__file__).with_name('validate-state-compatibility.py'))
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)


@contextmanager
def connect(path):
    connection = sqlite3.connect(path)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


class CompatibilityEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def database(self):
        path = self.root / 'data.db'
        with connect(path) as connection:
            connection.execute('CREATE TABLE records (id INTEGER PRIMARY KEY, secret TEXT, amount INTEGER)')
            connection.execute('INSERT INTO records VALUES (1,?,42)', ('private-secret-value',))
        return path

    def test_snapshot_includes_wal_without_writing_live_database(self):
        source = self.database()
        connection = sqlite3.connect(source)
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('INSERT INTO records VALUES (2,?,7)', ('committed-wal-row',))
        connection.commit()
        before_main, before_wal = source.read_bytes(), source.with_name(source.name + '-wal').read_bytes()
        target = self.root / 'copy.db'
        v.sqlite_snapshot(source, target)
        with connect(target) as copied:
            self.assertEqual(copied.execute('SELECT count(*) FROM records').fetchone()[0], 2)
        self.assertEqual(source.read_bytes(), before_main)
        self.assertEqual(source.with_name(source.name + '-wal').read_bytes(), before_wal)
        connection.close()

    def test_additive_schema_preserves_original_data_evidence(self):
        path = self.database()
        original = v.sqlite_fingerprint(path)
        with connect(path) as connection:
            connection.execute('ALTER TABLE records ADD COLUMN note TEXT')
            connection.execute('CREATE INDEX records_amount ON records(amount)')
        after = v.sqlite_fingerprint(path, original)
        self.assertEqual(v.compare_fingerprints(original, after), [])
        self.assertNotIn('private-secret-value', json.dumps(after))

    def test_row_multiset_digest_ignores_physical_row_order(self):
        path = self.root / 'order.db'
        with connect(path) as connection:
            connection.execute('CREATE TABLE records (name TEXT, value BLOB)')
            connection.executemany('INSERT INTO records VALUES (?,?)', [('a', b'x'), ('b', b'y'), ('a', b'x')])
        before = v.sqlite_fingerprint(path)
        with connect(path) as connection:
            connection.execute('DELETE FROM records')
            connection.executemany('INSERT INTO records VALUES (?,?)', [('b', b'y'), ('a', b'x'), ('a', b'x')])
        self.assertEqual(v.sqlite_fingerprint(path), before)
        with connect(path) as connection:
            connection.execute("DELETE FROM records WHERE rowid=(SELECT min(rowid) FROM records WHERE name='a')")
        self.assertNotEqual(v.sqlite_fingerprint(path), before)

    def test_runtime_digest_covers_libraries_and_excludes_only_main_binary(self):
        manifest = {'binary': 'bin/app', 'files': {'bin/app': '1'*64, 'lib/a.so': '2'*64, 'run': '3'*64}}
        before = v.runtime_evidence(manifest)
        self.assertNotIn('bin/app', before['runtimeFiles'])
        manifest['files']['bin/app'] = '4'*64
        self.assertEqual(v.runtime_evidence(manifest), before)
        manifest['files']['lib/a.so'] = '5'*64
        self.assertNotEqual(v.runtime_evidence(manifest), before)

    def test_native_sql_row_frame_preserves_types_nul_and_adjacent_floats(self):
        with sqlite3.connect(':memory:') as connection:
            connection.execute('CREATE TABLE records (value)')
            values = [None, 1, '1', b'1', 'a\0b', 'a', '中文', 1.0000000000000002, 1.0000000000000004]
            connection.executemany('INSERT INTO records VALUES (?)', [(value,) for value in values])
            frames = [row[0] for row in connection.execute('SELECT ' + v.sqlite_row_expression(['value']) + ' FROM records')]
            self.assertTrue(all(isinstance(frame, bytes) for frame in frames))
            self.assertEqual(len(set(frames)), len(values))

    def test_vendored_source_is_the_fixed_reviewed_file(self):
        path = Path(__file__).parent / 'vendor/sqlite/shathree.c'
        self.assertEqual(v.sha(path), v.SHA3_SOURCE_SHA256)

    def test_fixed_tool_attestation_rejects_modified_binary_and_writable_parents(self):
        tool = v.STATE_HASH_TOOL
        evidence = {'schemaVersion': 1, 'kind': 'sqlite-state-hash-tool',
                    'sourceSha256': v.SHA3_SOURCE_SHA256, 'binary': 'shathree.so',
                    'architecture': 'aarch64', 'binarySha256': 'a' * 64}
        def metadata(path):
            is_file = path in (tool / 'attestation.json', tool / 'shathree.so')
            if path == Path('/data'):
                return SimpleNamespace(st_uid=1000, st_gid=1000, st_mode=stat.S_IFDIR | 0o771)
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=(stat.S_IFREG | 0o644) if is_file else (stat.S_IFDIR | 0o755))
        with patch.object(Path, 'lstat', metadata), patch.object(v, 'read_json', return_value=evidence), patch.object(v, 'sha', return_value='a' * 64):
            self.assertEqual(v.state_hash_attestation(), evidence)
            with patch.object(v, 'sha', return_value='b' * 64):
                with self.assertRaisesRegex(RuntimeError, 'attestation'): v.state_hash_attestation()
            evidence['sourceSha256'] = 'c' * 64
            with self.assertRaisesRegex(RuntimeError, 'attestation'): v.state_hash_attestation()
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFDIR | 0o775)):
            with self.assertRaisesRegex(RuntimeError, 'root-protected'): v.state_hash_attestation()
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_uid=10207, st_gid=10207, st_mode=stat.S_IFDIR | 0o755)):
            with self.assertRaisesRegex(RuntimeError, 'root-protected'): v.state_hash_attestation()
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFLNK | 0o777)):
            with self.assertRaisesRegex(RuntimeError, 'root-protected'): v.state_hash_attestation()

    def test_extension_loading_is_disabled_after_success_and_load_error(self):
        connection = MagicMock()
        with patch.object(v, 'state_hash_attestation', return_value={'test': True}):
            self.assertEqual(v.load_state_hash(connection), {'test': True})
            connection.load_extension.assert_called_once_with(str(v.STATE_HASH_TOOL / 'shathree.so'))
            self.assertEqual([call.args[0] for call in connection.enable_load_extension.call_args_list], [True, False])
            connection.reset_mock()
            connection.load_extension.side_effect = sqlite3.OperationalError('fixture load failure')
            with self.assertRaises(sqlite3.Error): v.load_state_hash(connection)
            self.assertEqual([call.args[0] for call in connection.enable_load_extension.call_args_list], [True, False])

    def test_native_query_names_original_columns_and_has_stable_primary_key_order(self):
        query = v.sqlite_native_query('table"name', ['id', 'a"b'], ['id'])
        self.assertEqual(query, 'SELECT "id","a""b" FROM "table""name" ORDER BY "id" COLLATE BINARY')
        self.assertNotIn('*', query)

    def test_cpa_nested_schema_keeps_private_secrets_and_routes(self):
        try:
            import yaml
        except ImportError:
            self.skipTest('Private CPA adapter needs PyYAML; other fixtures do not')
        original = {'config-version': 2, 'server': {'host': '', 'port': 8317},
                    'oauth': {'auth-dir': '/live/auth'}, 'routing': {'example': ['custom-route']},
                    'management': {'secret-key': 'private-test-secret'},
                    'plugins': {'enabled': True, 'dir': '/live/plugins'}}
        fixture = yaml.safe_load(v.cpa_fixture_config(yaml.safe_dump(original), 18440))
        self.assertEqual(fixture['server']['port'], 18440)
        self.assertEqual(fixture['oauth']['auth-dir'], '/state/auth')
        self.assertFalse(fixture['plugins']['enabled'])
        self.assertEqual(fixture['management']['secret-key'], original['management']['secret-key'])
        self.assertEqual(fixture['routing'], original['routing'])

    def test_destructive_migration_is_not_approved(self):
        path = self.database()
        original = v.sqlite_fingerprint(path)
        with connect(path) as connection:
            connection.execute('UPDATE records SET amount=0 WHERE id=1')
        self.assertEqual(v.compare_fingerprints(original, v.sqlite_fingerprint(path, original)), ['records'])
        with connect(path) as connection:
            connection.execute('DROP TABLE records')
        with self.assertRaisesRegex(RuntimeError, 'disappeared'):
            v.sqlite_fingerprint(path, original)

    def test_dropped_columns_are_rejected(self):
        path = self.database()
        original = v.sqlite_fingerprint(path)
        with connect(path) as connection:
            connection.execute('ALTER TABLE records DROP COLUMN secret')
        with self.assertRaisesRegex(RuntimeError, 'column disappeared'):
            v.sqlite_fingerprint(path, original)

    def test_candidate_paths_cannot_select_production_or_protected_services(self):
        home, release = self.root / 'home', self.root / 'release'
        private = home / 'router-data/backups/services/openlist/old/openlist'
        private.parent.mkdir(parents=True); private.write_bytes(b'backup')
        production = home / 'router-data/openlist/live-binary'
        production.parent.mkdir(parents=True); production.write_bytes(b'live')
        with patch.object(v, 'HOME', home), patch.object(v, 'ROOT', release):
            self.assertEqual(v.candidate_path('openlist', private), private.resolve())
            with self.assertRaisesRegex(RuntimeError, 'private backup'):
                v.candidate_path('openlist', production)
        self.assertNotIn('kms', v.SERVICES)
        self.assertNotIn('vlmcsd', v.SERVICES)

    def test_product_version_does_not_use_openlist_go_version(self):
        output = 'Go Version: go1.27.3\nVersion: v4.2.10\nWebVersion: v4.2.10\n'
        self.assertEqual(v.product_version(output, 'openlist'), 'v4.2.10')

    def test_resume_codec_and_quarantined_progress_fields(self):
        data = {b'paused': 1, b'auto_managed': 0, b'pieces': b'\x01\x00', b'file_priority': [1, 0], b'other': b'hello'}
        self.assertEqual(v.bdecode(v.bencode(data)), data)
        with self.assertRaises(RuntimeError): v.bdecode(b'd1:ai1e1:ai2ee')
        with self.assertRaises(RuntimeError): v.bdecode(b'999999:short')

    def test_signal_filter_allows_own_threads_and_rejects_host_targets(self):
        own = 12345
        def evaluate(number, first=0, second=0):
            program = v.signal_filter(own)
            memory = {0: number, 4: 0xc00000b7, 16: first & 0xffffffff, 24: second & 0xffffffff}
            position, accumulator = 0, 0
            while position < len(program):
                code, yes, no, value = program[position]
                if code == 0x20: accumulator = memory[value]; position += 1
                elif code == 0x15: position += 1 + (yes if accumulator == value else no)
                elif code == 0x06: return value
                else: self.fail('Unsupported filter instruction')
            self.fail('Filter did not return')
        allow = 0x7fff0000
        self.assertEqual(evaluate(129, own, 15), allow)
        self.assertEqual(evaluate(129, -own, 15), allow)
        self.assertEqual(evaluate(131, own, 999), allow)
        self.assertEqual(evaluate(129, 9000, 0), allow)
        for number, first in [(129, 9000), (129, -1), (130, 9000), (131, 9000), (138, 9000), (240, 9000), (424, 1), (117, 1), (271, 1), (438, 1)]:
            self.assertNotEqual(evaluate(number, first, 15), allow)
        self.assertEqual(evaluate(63, 7, 0), allow)

    def test_bbolt_metadata_and_logical_fingerprint_survive_physical_tx_change(self):
        size = 4096
        raw = bytearray(size * 3)
        for page, transaction in [(0, 1), (1, 2)]:
            start = page * size
            struct.pack_into('<QHHI', raw, start, page, 4, 0, 0)
            struct.pack_into('<IIIIQQQQQ', raw, start+16, 0xed0cdaed, 2, size, 0, 2, 0, 0, 3, transaction)
            struct.pack_into('<Q', raw, start+72, v.fnv64(raw[start+16:start+72]))
        start = 2 * size
        struct.pack_into('<QHHI', raw, start, 2, 2, 1, 0)
        struct.pack_into('<IIII', raw, start+16, 0, 16, 3, 5)
        raw[start+32:start+40] = b'keyvalue'
        path = self.root / 'kv.db'; path.write_bytes(raw)
        before = v.bolt_fingerprint(path)
        self.assertEqual(len(before['buckets']), 1)
        # A bbolt open/update may move metadata to another transaction without
        # changing user buckets. Compare logical state rather than file bytes.
        struct.pack_into('<Q', raw, size+64, 3)
        struct.pack_into('<Q', raw, size+72, v.fnv64(raw[size+16:size+72]))
        path.write_bytes(raw)
        self.assertEqual(v.bolt_fingerprint(path), before)
        raw[start+35] ^= 1; path.write_bytes(raw)
        self.assertNotEqual(v.bolt_fingerprint(path), before)


if __name__ == '__main__':
    unittest.main(verbosity=2)
