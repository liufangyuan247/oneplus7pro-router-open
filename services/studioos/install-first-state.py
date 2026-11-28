"""First installation only; validate on loopback before final cutover."""
import json
import argparse
import os
import subprocess
import sys
import tarfile
from pathlib import Path

os.umask(0o077)
parser = argparse.ArgumentParser()
parser.add_argument('--config-only', action='store_true')
args = parser.parse_args()
app = Path.home() / 'router-apps/studioos'
stage = Path.home() / '.stage/studioos-install'
data = app / 'data'
if not args.config_only:
    if data.exists() and any(data.iterdir()):
        raise SystemExit('Data already exists: refusing to overwrite')
    with tarfile.open(stage / 'state.tar.gz') as archive:
        members = archive.getmembers()
        if any(not (m.name == 'data' or m.name.startswith('data/')) or m.issym() or m.islnk() for m in members):
            raise SystemExit('Unexpected state archive entry')
        archive.extractall(app, filter='data')
    subprocess.run([sys.executable, str(app / 'relocate-state.py'), str(data),
                    str(stage / 'state-manifest.json')], check=True)
config = app / 'config'
config.mkdir(exist_ok=True, mode=0o700)
values = dict(line.split('=', 1) for line in (stage / 'runtime.env').read_text().splitlines()
              if line and not line.startswith('#'))
values['STUDIOOS_LISTEN_HOST'] = json.dumps('127.0.0.1')
values['STUDIOOS_LISTEN_PORT'] = json.dumps('18000')
for key in ('STUDIO_OS_TAXDESK_URL', 'STUDIO_OS_TAXDESK_WEB_URL'):
    values[key] = json.dumps('http://127.0.0.1:18000/finance')
destination = config / 'runtime.env'
destination.write_text(''.join(k + '=' + v + '\n' for k, v in values.items()))
destination.chmod(0o600)
print('Candidate state installed. First activation will listen only on loopback:18000.')
