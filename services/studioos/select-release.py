"""Explicit source switch: requires a stopped service, never changes state."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

app = Path.home() / 'router-apps/studioos'
service = Path.home() / 'router-stack/services/studioos'
release_id = sys.argv[1]
if not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}', release_id):
    raise SystemExit('Invalid release ID')
status = subprocess.run(['sv', 'status', str(service)], capture_output=True, text=True)
if not status.stdout.startswith('down:'):
    raise SystemExit('Service must be stopped before switching source')
release = app / 'releases' / release_id
if not (release / 'release.json').is_file():
    raise SystemExit('Release has not been staged')
previous = os.readlink(app / 'current')
pending = app / 'current.new'
pending.symlink_to('releases/' + release_id, target_is_directory=True)
os.replace(pending, app / 'current')
print(json.dumps({'selected': release_id, 'previous': previous}))
