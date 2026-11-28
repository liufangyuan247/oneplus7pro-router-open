"""Validate and stage a local source bundle without touching live data."""
import hashlib
import json
import os
import re
import sys
import tarfile
from pathlib import Path

app = Path.home() / 'router-apps' / 'studioos'
stage = Path(sys.argv[1]).resolve(strict=True)
manifest = json.loads((stage / 'release.json').read_text(encoding='utf-8'))
release_id = manifest['release_id']
if not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}', release_id):
    raise SystemExit('Invalid release ID')
release = app / 'releases' / release_id
release.mkdir(parents=True, exist_ok=False, mode=0o700)
with tarfile.open(stage / 'release.tar.gz') as archive:
    allowed = set(manifest['source']) | {'release.json'}
    members = archive.getmembers()
    if set(member.name for member in members) != allowed or any(not m.isfile() for m in members):
        raise SystemExit('Release file catalog mismatch')
    archive.extractall(release, filter='data')
for relative, expected in manifest['source'].items():
    path = (release / relative).resolve(strict=True)
    if not path.is_relative_to(release):
        raise SystemExit('Invalid release path')
    with path.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
            raise SystemExit('Release hash mismatch: ' + relative)
(release / 'data').symlink_to('../../data', target_is_directory=True)
(release / '.env').symlink_to('../../config/runtime.env')
if (app / 'current').exists() or (app / 'current').is_symlink():
    print(json.dumps({'release_id': release_id, 'source_files_verified': len(manifest['source']),
                      'activated': False}))
    sys.exit(0)
(app / 'current.new').symlink_to('releases/' + release_id, target_is_directory=True)
os.replace(app / 'current.new', app / 'current')
print(json.dumps({'release_id': release_id, 'source_files_verified': len(manifest['source']), 'activated': True}))
