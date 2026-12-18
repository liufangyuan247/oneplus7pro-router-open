"""Register the prepared on-device MCP provider as a separate Termux runit service."""
import os
import shlex
import subprocess
import time
from pathlib import Path

if Path('/data/local/router-releases/browser-mcp/current/manifest.json').is_file():
    raise SystemExit('Browser MCP is managed by isolated releases; use its verified source import workflow')

os.umask(0o077)
root = Path.home() / 'router-apps/browser-mcp'
service = Path.home() / 'router-stack/services/browser-mcp'
prefix = Path(os.environ['PREFIX'])
socket = Path(os.environ.get('BROWSER_MCP_SOCKET', root / 'state/browser.sock'))
config = socket.parent
site = os.environ.get('BROWSER_MCP_SITE', '')
profiles = os.environ.get('BROWSER_MCP_CONFIG', '')
origins = os.environ.get('BROWSER_MCP_ORIGINS', '')
if root != Path(__file__).resolve().parent or service.exists() or not service.parent.is_dir():
    raise SystemExit('Install from ~/router-apps/browser-mcp on first registration only')
if not config.is_dir() or config.is_symlink() or config.stat().st_mode & 0o077:
    raise SystemExit('The socket needs an existing private directory (0700)')
if not socket.is_absolute() or socket.exists() or len(os.fsencode(socket)) > 106:
    raise SystemExit('Invalid socket path or provider already running')
if not origins and not site and not profiles:
    raise SystemExit('Configure BROWSER_MCP_CONFIG or a browser origin')
if not (root / ('runtime' + str(prefix)) / 'lib/chromium/headless_shell').is_file():
    raise SystemExit('Run bash prepare.sh before registration')
for filename in ('server.mjs', 'browser.mjs', 'web.mjs', 'policy.mjs', 'render.mjs'):
    subprocess.run(['node', '--check', str(root / filename)], check=True)
environment = [prefix / 'bin/env', 'BROWSER_MCP_SOCKET=' + str(socket),
               'BROWSER_MCP_CONFIG=' + profiles,
               'BROWSER_MCP_ORIGINS=' + origins, 'BROWSER_MCP_SITE=' + site]
subprocess.run([*environment, prefix / 'bin/bash', root / 'run.sh', '--stdio'],
               stdin=subprocess.DEVNULL, timeout=15, check=True)
candidate = root / '.runit'
(candidate / 'log/main').mkdir(parents=True)
for file, command in [
    ('run', [*environment, prefix / 'bin/bash', root / 'run.sh', '--socket']),
    ('log/run', [prefix / 'bin/svlogd', '-tt', service / 'log/main']),
]:
    script = candidate / file
    script.write_text(f'#!{prefix}/bin/sh\nexec 2>&1\nexec ' + shlex.join(map(str, command)) + '\n')
    script.chmod(0o700)
(candidate / 'log/main/config').write_text('s1048576\nn3\n')
candidate.rename(service)
for _ in range(40):
    if socket.is_socket():
        print('Browser MCP listening on', socket)
        break
    time.sleep(0.5)
else:
    raise SystemExit('Check sv status and log/main/current for browser-mcp')
