#!/data/data/com.termux/files/usr/bin/python
"""Build the pinned SQLite extension in a new private staging folder, never install it."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
from unittest.mock import patch
import uuid

SOURCE_SHA256 = '96dedceafa129936a0501f15ea3ac051b1ff91f544f8457c1905e8f8aae6ca2e'
GIT_BLOB_SHA1 = '7cb0027e1227e08c7ede4e7c0a92708189826911'
PREFIX = Path('/data/data/com.termux/files/usr')
HOME = Path('/data/data/com.termux/files/home')
FLAGS = ['-shared', '-fPIC', '-O2', '-I' + str(PREFIX / 'include')]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def fixture(extension):
    """Use a tiny owned DB; the protected production loader has no override."""
    spec = importlib.util.spec_from_file_location('state_validation', Path(__file__).with_name('validate-state-compatibility.py'))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory(dir=extension.parent, prefix='fixture-') as folder:
        database = Path(folder) / 'fixture.db'
        with sqlite3.connect(database) as connection:
            connection.execute('CREATE TABLE records(id INTEGER PRIMARY KEY, value, payload TEXT)')
            values = [None, 1, '1', b'1', 'a\0b', 'a', '中文', 1.0000000000000002, 1.0000000000000004]
            rows = [(i + 1, values[i % len(values)], 'x' * 800) for i in range(4096)]
            connection.executemany('INSERT INTO records VALUES (?,?,?)', rows)
            connection.execute('CREATE TABLE unkeyed(value)')
            connection.executemany('INSERT INTO unkeyed VALUES (?)', [(x,) for x in values])
            connection.execute('CREATE TABLE nullable(key TEXT PRIMARY KEY, value)')
            connection.executemany('INSERT INTO nullable VALUES (?,?)', [(None, 'a'), (None, 'b')])
        # This test-only patch cannot be selected through the production CLI.
        with patch.object(module, 'STATE_HASH_TOOL', extension.parent), patch.object(module, 'state_hash_attestation', return_value={}):
            start = time.monotonic()
            initial = module.sqlite_fingerprint(database, service='cpa-usage-keeper')
            elapsed = time.monotonic() - start
            assert initial['records']['method'] == 'sha3-256-ordered-primary-key-v1'
            assert initial['unkeyed']['method'] == initial['nullable']['method'] == 'sha256-typed-row-multiset-v2'
            with sqlite3.connect(database) as connection:
                module.load_state_hash(connection)
                # SQL is deliberately identical for the true scalar-type check.
                scalars = []
                connection.execute('CREATE TEMP TABLE scalar(value)')
                for value in values:
                    connection.execute('DELETE FROM scalar'); connection.execute('INSERT INTO scalar VALUES (?)', (value,))
                    scalars.append(connection.execute("SELECT sha3_query('SELECT value FROM scalar')").fetchone()[0])
                assert len(set(scalars)) == len(values)
                disabled = False
                try: connection.execute('SELECT load_extension(?)', (str(extension),)).fetchone()
                except sqlite3.Error: disabled = True
                assert disabled
                readonly = False
                try: connection.execute("SELECT sha3_query('DELETE FROM records')").fetchone()
                except sqlite3.Error: readonly = True
                assert readonly
                connection.execute('ALTER TABLE records ADD COLUMN extra TEXT')
                connection.execute('CREATE INDEX record_payload ON records(payload)')
            assert module.compare_fingerprints(initial, module.sqlite_fingerprint(database, initial, 'cpa-usage-keeper')) == []
            with sqlite3.connect(database) as connection:
                connection.execute('DELETE FROM records')
                connection.executemany('INSERT INTO records(id,value,payload) VALUES (?,?,?)', reversed(rows))
            assert module.compare_fingerprints(initial, module.sqlite_fingerprint(database, initial, 'cpa-usage-keeper')) == []
            with sqlite3.connect(database) as connection:
                connection.execute("UPDATE records SET value='changed' WHERE id=1")
            assert module.compare_fingerprints(initial, module.sqlite_fingerprint(database, initial, 'cpa-usage-keeper')) == ['records']
            with sqlite3.connect(database) as connection:
                connection.execute('DELETE FROM records WHERE id=2')
            assert module.compare_fingerprints(initial, module.sqlite_fingerprint(database, initial, 'cpa-usage-keeper')) == ['records']
    return {'passed': True, 'fixtureRows': 4096, 'firstFullFingerprintSeconds': elapsed,
            'typedNulAndAdjacentFloatDistinction': True, 'additiveColumnsAndIndexesPreserved': True,
            'physicalRowOrderIgnored': True,
            'changedAndDeletedRowsDetected': True, 'nullableAndUnkeyedUseMultiset': True,
            'extensionLoadingDisabledAfterLoad': True, 'writeStatementRejected': True,
            'productionDatabaseRead': False, 'productionServiceChanged': False}


def main():
    if os.name != 'posix' or os.uname().machine != 'aarch64' or not Path('/system/bin/sh').exists():
        raise RuntimeError('Build requires the existing ARM64 Android Termux toolchain')
    if os.geteuid() == 0: raise RuntimeError('Build as the ordinary Termux user; root installation requires separate review')
    os.umask(0o077); os.nice(15)
    if hasattr(os, 'sched_setaffinity'): os.sched_setaffinity(0, {0, 1, 2, 3})
    source = Path(__file__).with_name('vendor') / 'sqlite/shathree.c'
    if digest(source) != SOURCE_SHA256: raise RuntimeError('Vendored SQLite source SHA256 mismatch')
    base = HOME / '.stage/state-hash-build'
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    if base.is_symlink() or base.resolve() != base: raise RuntimeError('Unsafe private build folder')
    output = base / uuid.uuid4().hex; output.mkdir(mode=0o700)
    temporary = output / 'tmp'; temporary.mkdir(mode=0o700)
    environment = {'PATH': str(PREFIX / 'bin') + ':/system/bin', 'HOME': str(HOME),
                   'TMPDIR': str(temporary), 'PREFIX': str(PREFIX)}
    subprocess.run([str(PREFIX / 'bin/clang'), *FLAGS, str(source), '-o', str(output / 'shathree.so')],
                   check=True, timeout=120, env=environment)
    evidence = {'schemaVersion': 1, 'kind': 'sqlite-state-hash-tool', 'sourceSha256': SOURCE_SHA256,
                'sourceGitBlobSha1': GIT_BLOB_SHA1, 'architecture': 'aarch64', 'binary': 'shathree.so',
                'binarySha256': digest(output / 'shathree.so'), 'compiler': str(PREFIX / 'bin/clang'),
                'flags': FLAGS, 'sqliteVersion': sqlite3.sqlite_version,
                'fixture': fixture(output / 'shathree.so')}
    (output / 'attestation.json').write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'build': str(output), 'attestation': evidence}, ensure_ascii=False))


if __name__ == '__main__':
    main()
