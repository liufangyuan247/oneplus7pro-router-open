"""Browser MCP adapter for the isolated service release controller."""
import base64
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time


def browser_assets(home, base, dest):
    app = home / 'router-apps/browser-mcp'
    lib = app / 'runtime' / base.relative_to('/') / 'lib'
    chromium = lib / 'chromium'
    for directory in (lib, chromium):
        if directory.resolve() != directory:
            raise RuntimeError('Chromium directory is not private')
    for name in ('headless_shell', 'icudtl.dat', 'headless_lib_data.pak',
                 'headless_lib_strings.pak', 'v8_context_snapshot.bin',
                 'snapshot_blob.bin', 'resources.pak', 'libEGL.so', 'libGLESv2.so',
                 'libffmpeg.so', 'libvk_swiftshader.so', 'libvulkan.so.1',
                 'vk_swiftshader_icd.json'):
        item = chromium / name
        if item.is_symlink() or not item.is_file():
            raise RuntimeError('Missing private Chromium resource: ' + name)
        shutil.copy2(item, dest / 'bin' / name)
    for name in ('resources', 'angledata', 'locales'):
        if (chromium / name).is_dir():
            shutil.copytree(chromium / name, dest / 'bin' / name, symlinks=True)
    shutil.copytree(app / 'node_modules', dest / 'node_modules', symlinks=True,
                    ignore=shutil.ignore_patterns('.bin'))
    return [lib, chromium], [dest / 'bin/headless_shell', *list((dest / 'bin').glob('*.so*'))]


RUN = """#!/system/bin/sh
set -eu
umask 077
HERE=$(/system/bin/dirname "$(/system/bin/readlink -f "$0")")
cd "$HERE"
unset LD_PRELOAD TERMUX_EXEC__PROC_SELF_EXE NODE_OPTIONS NODE_PATH
export PREFIX=/data/data/com.termux/files/usr
export LD_LIBRARY_PATH="$HERE/lib:$HERE/bin"
export HOME=$(/system/bin/dirname "$BROWSER_MCP_SOCKET")
export TMPDIR="$HOME" XDG_RUNTIME_DIR="$HOME" XDG_CACHE_HOME="$HOME/cache"
export XDG_CONFIG_HOME="$HOME/config" XDG_DATA_DIRS="$PREFIX/share"
export BROWSER_MCP_EXECUTABLE="$HERE/bin/headless_shell"
export PLAYWRIGHT_BROWSERS_PATH="$HOME"
ulimit -c 0
exec "$PREFIX/bin/flock" -n -F "$BROWSER_MCP_SOCKET.lock" /system/bin/nice -n 8 "$HERE/bin/node" server.mjs "$@"
"""


def rpc(sock, method, params):
    conn = http.client.HTTPConnection('localhost', timeout=25)
    try:
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(25)
        conn.sock.connect(str(sock))
        body = json.dumps(dict(jsonrpc='2.0', id=1, method=method, params=params))
        conn.request('POST', '/mcp', body, {'Content-Type':'application/json'})
        response = conn.getresponse()
        data = json.loads(response.read(1024 * 1024))
        if response.status != 200 or data.get('id') != 1 or 'result' not in data:
            raise RuntimeError('Invalid Browser MCP response')
        return data['result']
    finally:
        conn.close()


def verify_browser(sock, version, render=False):
    init = rpc(sock, 'initialize', {'protocolVersion':'2025-11-25', 'capabilities':{},
                                    'clientInfo':{'name':'release', 'version':'1'}})
    if init.get('serverInfo') != {'name':'browser-mcp', 'version':version.removeprefix('v')}:
        raise RuntimeError('Unexpected Browser MCP server')
    tools = {t['name']: t for t in rpc(sock, 'tools/list', {})['tools']}
    if 'public HTTP(S)' not in tools.get('browser_public', {}).get('description', ''):
        raise RuntimeError('Public browsing policy unavailable')
    if version != 'v1.0.0':
        if tools.get('browser_render', {}).get('annotations', {}).get('openWorldHint') is not False:
            raise RuntimeError('Offline renderer unavailable')
        if render:
            doc = {'path':'/', 'mime':'text/html', 'data':base64.b64encode(b'<h1>Ready</h1>').decode()}
            reply = rpc(sock, 'tools/call', {'name':'browser_render',
                'arguments':{'path':'/', 'inspect':'h1', 'screenshot':False},
                '_meta':{'client/session-scope':'0'*64, 'client/resources':[doc]}})
            if reply.get('isError') or json.loads(reply['content'][0]['text'])['selected']['label'] != 'Ready':
                raise RuntimeError('Isolated Chromium renderer did not initialize')


def prepare_browser(manager, task, job):
    action = task['action']
    app = manager.HOME / 'router-apps/browser-mcp'
    filenames = ['browser.mjs','server.mjs','policy.mjs','web.mjs','package.json','package-lock.json']
    attestation = {}
    if action == 'adopt':
        source = app
    elif action in ('import', 'check'):
        source = manager.HOME / '.stage/service-release-import/browser-mcp'
        filenames.append('render.mjs')
        attestation = manager.read(source / 'manifest.json')
        if (not re.fullmatch('[0-9a-f]{40}', attestation.get('upstreamCommit',''))
                or set(attestation.get('files',{})) != set(filenames)
                or attestation.get('stateCompatibility') != 'bidirectional'):
            raise RuntimeError('Invalid browser import manifest')
        def deps(path):
            return {k:v for k,v in manager.read(path / 'package-lock.json')['packages'].items() if k}
        if deps(source) != deps(app):
            raise RuntimeError('Dependency changes require a new isolated runtime')
    else:
        raise RuntimeError('Use a verified browser source import')
    release = job / 'bundle'
    release.mkdir()
    for filename in filenames:
        if (source / filename).is_symlink():
            raise RuntimeError('Source links are not allowed')
        shutil.copy2(source / filename, release / filename)
        if attestation and manager.digest(release / filename) != attestation['files'][filename]:
            raise RuntimeError('Browser import checksum mismatch')
    version = 'v' + manager.read(release / 'package.json')['version']
    libraries = manager.bundle('browser-mcp', manager.BASE, release)
    wrapper = release / 'run'
    wrapper.write_text(RUN)
    wrapper.chmod(0o755)
    with tempfile.TemporaryDirectory(prefix='mcp-', dir=manager.HOME / '.stage') as temp:
        sock = Path(temp) / 'browser.sock'
        env = dict(os.environ, BROWSER_MCP_SOCKET=str(sock), BROWSER_MCP_CONFIG=str(app / 'profiles.json'))
        proc = subprocess.Popen([wrapper, '--socket'], env=env)
        try:
            for _ in range(150):
                if proc.poll() is not None:
                    raise RuntimeError('Browser runtime exited during preflight')
                if sock.is_socket():
                    break
                time.sleep(.1)
            verify_browser(sock, version, render=True)
            maps = Path('/proc', str(proc.pid), 'maps').read_text()
            if str(manager.BASE / 'lib') + '/' in maps:
                raise RuntimeError('Node still maps shared Termux libraries')
        finally:
            proc.terminate()
            proc.wait(timeout=15)
    files = {str(p.relative_to(release)):manager.digest(p) for p in release.rglob('*') if p.is_file()}
    data = dict(schemaVersion=1, service='browser-mcp', id=task['id'], version=version,
                packageVersion=version, createdAt=manager.now(), binary='bin/node', files=files,
                packages=[], privateLibraries=sorted(libraries), preparedWithReadOnlyBase=True,
                buildInfo=attestation)
    (release / 'manifest.json').write_text(json.dumps(data))
    print(json.dumps({'prepared': True, 'version':version, 'privateLibraries':len(libraries)}))
