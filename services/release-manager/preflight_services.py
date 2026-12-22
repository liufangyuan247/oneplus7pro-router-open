"""Candidate checks use disposable state, never production configuration/data."""
import json
import os
from pathlib import Path
import socket
import subprocess
import time
import urllib.request


def available_port():
    with socket.socket() as stream:
        stream.bind(('127.0.0.1', 0))
        return stream.getsockname()[1]


def environment(release, work):
    release, work = Path(release), Path(work)
    env = {key: value for key, value in os.environ.items()
           if key not in ('PYTHONPATH', 'PYTHONHOME', 'LD_PRELOAD', 'TERMUX_EXEC__PROC_SELF_EXE', 'NODE_PATH')}
    for item in ('home', 'tmp', 'cache'):
        (work / item).mkdir(exist_ok=True)
    env.update(HOME=str(work / 'home'), TMPDIR=str(work / 'tmp'),
               XDG_CACHE_HOME=str(work / 'cache'), LD_LIBRARY_PATH=str(release / 'lib'),
               PATH=str(release / 'bin') + ':/system/bin')
    plan_file = release / 'app-plan.json'
    if plan_file.exists():
        plan = json.loads(plan_file.read_text())
        for key, value in plan['launchEnvironment'].items():
            env[key] = value.replace('$HERE', str(release))
    return env


def private_mappings(pid, prefix):
    maps = Path('/proc') / str(pid) / 'maps'
    for line in maps.read_text(errors='replace').splitlines():
        if str(prefix / 'lib') + '/' in line:
            raise RuntimeError('Candidate still uses a shared base library')


def check_application(name, release, work, prefix):
    release, work, prefix = Path(release), Path(work), Path(prefix)
    env = environment(release, work)
    port = available_port()
    if name == 'pairdrop':
        rtc = work / 'rtc.json'
        rtc.write_text('{"iceServers": []}')
        env.update(PORT=str(port), PAIRDROP_MAILBOX_DIR=str(work / 'mailbox'),
                   RTC_CONFIG=str(rtc), DEBUG_MODE='false', WS_FALLBACK='true')
        endpoint = '/'
    elif name == 'searxng':
        settings = work / 'settings.yml'
        settings.write_text('use_default_settings:\n  engines:\n    keep_only: [auto]\n'
                            'server:\n  secret_key: isolated-release-preflight-only\n  limiter: false\n'
                            'valkey:\n  url: false\n'
                            'engines:\n  - name: auto\n    engine: router_auto\n    disabled: false\n')
        env.update(SEARXNG_SETTINGS_PATH=str(settings), SEARXNG_BIND_ADDRESS='127.0.0.1',
                   SEARXNG_PORT=str(port), XDG_CACHE_HOME=str(work / 'cache'))
        python = release / 'bin/python3.14'
        probe = ('import sys,ssl,sqlite3,lxml.etree,msgspec,curl_cffi,waitress,searx; '
                 'assert sys.prefix == ' + repr(str(release)) + '; '
                 'assert not any(p.startswith(' + repr(str(prefix / 'lib/python')) + ') for p in sys.path)')
        result = subprocess.run([str(python), '-c', probe], env=env, capture_output=True, timeout=40)
        if result.returncode:
            (work / 'imports.private.log').write_bytes(result.stdout + result.stderr)
            raise RuntimeError('Private Python native imports failed')
        endpoint = '/healthz'
    elif name == 'studioos-updater':
        # An isolated disabled inbox exercises imports, main() and the process
        # lock without contacting GitHub or opening production application data.
        updates = work / 'home/router-apps/studioos/updates'
        updates.mkdir(parents=True)
        (updates / 'config.json').write_text('{"enabled": false}')
        endpoint = None
    else:
        raise ValueError('Unsupported temporary application check')
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with (work / 'server.private.log').open('wb') as log:
        process = subprocess.Popen([str(release / 'run')], env=env, stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError('Private application exited before readiness')
                if name == 'studioos-updater':
                    lock = updates / 'check.lock'
                    if lock.exists() and (updates / 'status.json').exists():
                        import fcntl
                        with lock.open('rb') as stream:
                            try:
                                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            except BlockingIOError:
                                private_mappings(process.pid, prefix)
                                return
                    time.sleep(.05)
                    continue
                try:
                    with http.open('http://127.0.0.1:' + str(port) + endpoint, timeout=2) as response:
                        if response.status == 200:
                            private_mappings(process.pid, prefix)
                            return
                except OSError:
                    pass
                time.sleep(.25)
            raise RuntimeError('Private application readiness deadline exceeded')
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def check_binary(name, release, work):
    release, work = Path(release), Path(work)
    if name == 'aria2':
        args = ['--no-conf=true', '--enable-rpc=true', '--rpc-listen-all=false',
                '--rpc-listen-port=' + str(available_port()), '--dir=' + str(work)]
    elif name == 'caddy':
        config = work / 'Caddyfile'
        port = available_port()
        config.write_text('{\n admin off\n auto_https off\n}\nhttp://127.0.0.1:' + str(port) + ' {\n respond "ready"\n}\n')
        args = ['validate', '--config', str(config), '--adapter', 'caddyfile']
        result = subprocess.run([str(release / 'run'), *args], env=environment(release, work),
                                capture_output=True, timeout=20)
        if result.returncode:
            (work / 'config.private.log').write_bytes(result.stdout + result.stderr)
            raise RuntimeError('Private Caddy configuration check failed')
        return
    else:
        return
    port = int(args[3].split('=', 1)[1])
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with (work / 'server.private.log').open('wb') as log:
        process = subprocess.Popen([str(release / 'run'), *args], env=environment(release, work), stdout=log, stderr=log)
        try:
            for _ in range(40):
                if process.poll() is not None: raise RuntimeError('Private Aria2 candidate exited')
                request = urllib.request.Request('http://127.0.0.1:' + str(port) + '/jsonrpc',
                    data=b'{"jsonrpc":"2.0","id":"preflight","method":"aria2.getVersion","params":[]}',
                    headers={'Content-Type': 'application/json'})
                try:
                    with http.open(request, timeout=2) as response:
                        result = json.load(response)
                        if result.get('result', {}).get('version'): return
                except OSError:
                    pass
                time.sleep(.25)
            raise RuntimeError('Private Aria2 candidate readiness failed')
        finally:
            process.terminate()
            try: process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill(); process.wait()
