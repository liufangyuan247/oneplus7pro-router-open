"""Install the external plugin synchronizer after provisioning its private key."""
import argparse
import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from uuid import UUID

parser = argparse.ArgumentParser()
parser.add_argument('repository')
parser.add_argument('company_id', type=UUID)
args = parser.parse_args()
os.umask(0o077)
app = Path.home() / 'router-apps/studioos'
service = Path.home() / 'router-stack/services/studioos-plugin-sync'
prefix = Path(os.environ['PREFIX'])
for name in ('plugin-sync.py', 'plugin-bridge.py'):
    if not (app / name).is_file():
        raise SystemExit('Copy ' + name + ' to the application directory first')
config = app / 'config/plugin-sync.json'
if not config.exists():
    config.write_text(json.dumps({'enabled': True, 'repository': args.repository,
                                 'company_id': str(args.company_id)}, indent=2))
if service.exists():
    raise SystemExit('Service already installed; stop before replacing its scripts')
candidate = app / '.plugin-sync-service'
(candidate / 'log/main').mkdir(parents=True)
(candidate / 'run').write_text('#!' + str(prefix / 'bin/sh') + '\nexec 2>&1\nexec '
    + shlex.quote(str(prefix / 'bin/python')) + ' -u ' + shlex.quote(str(app / 'plugin-sync.py')) + '\n')
(candidate / 'log/run').write_text('#!' + str(prefix / 'bin/sh') + '\nexec '
    + shlex.quote(str(prefix / 'bin/svlogd')) + ' -tt ' + shlex.quote(str(service / 'log/main')) + '\n')
(candidate / 'run').chmod(0o700)
(candidate / 'log/run').chmod(0o700)
(candidate / 'log/main/config').write_text('s1048576\nn3\n')
candidate.rename(service)
deadline = time.monotonic() + 20
while not (service / 'supervise/ok').exists():
    if time.monotonic() > deadline:
        raise SystemExit('runit has not discovered studioos-plugin-sync')
    time.sleep(0.5)
subprocess.run(['sv', 'up', str(service)], check=True, timeout=10)
print(json.dumps({'service': 'studioos-plugin-sync', 'status': 'installed'}))
