"""Verify the uploaded snapshot, then relocate only host-owned blob paths.

Local Runner Windows paths and immutable chat/tool snapshots remain untouched.
Run before starting the API. State and manifest paths are positional arguments.
"""
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

state = Path(sys.argv[1]).resolve(strict=True)
manifest = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
for relative, expected in manifest['files'].items():
    path = (state / relative).resolve(strict=True)
    if not path.is_relative_to(state) or not path.is_file():
        raise SystemExit('Snapshot path escaped data directory')
    with path.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
            raise SystemExit('Snapshot hash mismatch: ' + relative)

updated = 0
with sqlite3.connect(state / 'taxdesk.db') as connection:
    for blob_id, sha, size in connection.execute('SELECT id, sha256, size FROM document_blobs').fetchall():
        if len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
            raise SystemExit('Invalid blob digest')
        relative = Path('blobs') / sha[:2] / sha[2:4] / sha
        path = state / relative
        with path.open('rb') as stream:
            if path.stat().st_size != size or hashlib.file_digest(stream, 'sha256').hexdigest() != sha:
                raise SystemExit('Blob integrity mismatch')
        connection.execute('UPDATE document_blobs SET storage_path=? WHERE id=?',
                           ('/srv/studioos/data/' + relative.as_posix(), blob_id))
        updated += 1
    if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise SystemExit('Finance database integrity failure')
with sqlite3.connect(state / 'studio_os.db') as connection:
    if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise SystemExit('Project database integrity failure')
print(json.dumps({'snapshot_files_verified': len(manifest['files']), 'blobs_verified_and_relocated': updated}))
