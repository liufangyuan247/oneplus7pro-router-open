"""First installation only: register runit, verify both APIs, stop on failure."""
import json
import os
import shlex
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from service_controls import install_controls

os.umask(0o077)
home = Path.home()
prefix = Path(os.environ['PREFIX'])
app = home / 'router-apps/studioos'
service = home / 'router-stack/services/studioos'
assert not service.exists(), 'Existing service: use explicit maintenance/upgrade commands'
assert (app / 'current/apps/web/dist/index.html').is_file()
assert (app / 'current/apps/finance-web/dist/index.html').is_file()
assert (app / 'data/studio_os.db').is_file()
assert (app / 'data/taxdesk.db').is_file()
config = dict(line.split('=', 1) for line in (app / 'config/runtime.env').read_text().splitlines()
              if line and not line.startswith('#'))
host = json.loads(config['STUDIOOS_LISTEN_HOST'])
port = int(json.loads(config['STUDIOOS_LISTEN_PORT']))
candidate = home / '.stage/studioos-install/service'
assert not candidate.exists()
logdir = candidate / 'log/main'
logdir.mkdir(parents=True, mode=0o700)
shutil.copyfile(app / 'studioos-service-run', candidate / 'run')
(candidate / 'run').chmod(0o700)
(candidate / 'log/run').write_text(
    '#!' + str(prefix / 'bin/sh') + '\nexec ' + shlex.quote(str(prefix / 'bin/svlogd'))
    + ' -tt ' + shlex.quote(str(service / 'log/main')) + '\n')
(candidate / 'log/run').chmod(0o700)
(logdir / 'config').write_text('s1048576\nn3\n')
(candidate / 'down').touch(mode=0o600)
install_controls(candidate)
candidate.rename(service)
(service / 'down').unlink()
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    subprocess.run(['sv', 'up', str(service)], capture_output=True, timeout=10)
    deadline = time.monotonic() + 60
    while True:
        try:
            for path, status in (('/api/health', 'ok'), ('/finance/api/health', 'healthy')):
                with client.open(f'http://{host}:{port}{path}', timeout=3) as response:
                    assert json.load(response)['status'] == status
            break
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
    subprocess.run([str(home / 'router-stack/bin/termux-service-guard'), 'audit', 'studioos'], check=True)
    print(json.dumps({'status': 'STUDIOOS_ACTIVATED', 'url': f'http://{host}:{port}'}))
except Exception:
    (service / 'down').touch(mode=0o600)
    subprocess.run(['sv', '-w', '15', 'down', str(service)], capture_output=True, timeout=20)
    raise
