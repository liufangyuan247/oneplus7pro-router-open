"""Replace the private loopback validation snapshot with the final offline one.

Never use on an established production instance: it is a first-cutover tool.
The previous validation data is retained as a separate directory.
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

os.umask(0o077)
app = Path.home() / 'router-apps/studioos'
stage = Path.home() / '.stage/studioos-install'
service = Path.home() / 'router-stack/services/studioos'
config = app / 'config/runtime.env'
if (app / 'cutover.json').exists():
    raise SystemExit('Cutover already completed; refusing to replace production data')
status = subprocess.run(['sv', 'status', str(service)], capture_output=True, text=True)
if not status.stdout.startswith('down:'):
    raise SystemExit('Stop the preview service before installing the final snapshot')
existing = dict(line.split('=', 1) for line in config.read_text().splitlines() if '=' in line)
if json.loads(existing['STUDIOOS_LISTEN_HOST']) != '127.0.0.1' or json.loads(existing['STUDIOOS_LISTEN_PORT']) != '18000':
    raise SystemExit('Only a private loopback validation instance can be replaced')
incoming = app / ('incoming-' + str(uuid.uuid4()))
incoming.mkdir(mode=0o700)
with tarfile.open(stage / 'state.tar.gz') as archive:
    if any(not (m.name == 'data' or m.name.startswith('data/')) or m.issym() or m.islnk()
           for m in archive.getmembers()):
        raise SystemExit('Unexpected snapshot member')
    archive.extractall(incoming, filter='data')
subprocess.run([sys.executable, str(app / 'relocate-state.py'), str(incoming / 'data'),
                str(stage / 'state-manifest.json')], check=True)
stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
previous = app / ('validation-data-' + stamp)
shutil.copyfile(config, app / 'config/validation.env')
os.replace(app / 'data', previous)
try:
    os.replace(incoming / 'data', app / 'data')
    incoming.rmdir()
    shutil.copyfile(stage / 'runtime.env', config.with_suffix('.env.new'))
    config.with_suffix('.env.new').chmod(0o600)
    os.replace(config.with_suffix('.env.new'), config)
except Exception:
    # Keep any failed candidate for inspection; restore the validation snapshot.
    if (app / 'data').exists():
        os.replace(app / 'data', app / ('failed-state-' + stamp))
    os.replace(previous, app / 'data')
    shutil.copyfile(app / 'config/validation.env', config)
    raise
(app / 'cutover.json').write_text(json.dumps({'completed_at': stamp,
    'source_release': os.readlink(app / 'current'), 'validation_snapshot': previous.name}, indent=2))
app.chmod(0o700)
(app / 'data').chmod(0o700)
(app / 'config').chmod(0o700)
if (service / 'down').exists():
    (service / 'down').unlink()
print('Final snapshot installed; production service is ready to start.')
