#!/usr/bin/env python3
"""Enable official OpenList browser RPC without exposing aria2's raw listener."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request


BLOCK = '''\t\t# BEGIN OpenList browser aria2 RPC
\t\t# The official OpenList UI sends JSON-RPC from its own origin. Only
\t\t# that same host's OpenList port may bypass the AriaNg web login;
\t\t# aria2 still authenticates every protected method with rpc-secret.
\t\t@openlist_aria2 {
\t\t\tpath /jsonrpc
\t\t\tmethod POST OPTIONS
\t\t\texpression "{http.request.header.Origin} == 'http://' + {http.request.host} + ':5244'"
\t\t}
\t\thandle @openlist_aria2 {
\t\t\theader {
\t\t\t\tAccess-Control-Allow-Origin "{http.request.header.Origin}"
\t\t\t\tAccess-Control-Allow-Methods "POST, OPTIONS"
\t\t\t\tAccess-Control-Allow-Headers "Content-Type"
\t\t\t\tVary "Origin"
\t\t\t\tCache-Control "no-store"
\t\t\t\tdefer
\t\t\t}
\t\t\t@openlist_aria2_preflight method OPTIONS
\t\t\trespond @openlist_aria2_preflight 204
\t\t\treverse_proxy 127.0.0.1:6800 {
\t\t\t\theader_down -Access-Control-Allow-Origin
\t\t\t\theader_down -Access-Control-Allow-Credentials
\t\t\t}
\t\t}
\t\t# END OpenList browser aria2 RPC

'''
ANCHOR = ':6880 {\n\troute {\n'


def patch_config(text):
    if BLOCK in text:
        return text
    if '# BEGIN OpenList browser aria2 RPC' in text:
        raise RuntimeError('An unfamiliar OpenList RPC block requires review')
    if text.count(ANCHOR) != 1 or '(service_auth)' not in text:
        raise RuntimeError('Unrecognized Caddy configuration; no changes made')
    return text.replace(ANCHOR, ANCHOR + BLOCK, 1)


def verify(base, secret):
    parsed = urllib.parse.urlsplit(base)
    origin = f'http://{parsed.hostname}:5244'
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path, method='GET', headers=None, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(base + path, data, headers or {}, method=method)
        try:
            response = http.open(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    preflight = {
        'Origin': origin,
        'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'content-type',
        'Sec-Fetch-Site': 'same-site',
    }
    code, headers, _ = request('/jsonrpc', 'OPTIONS', preflight)
    assert code == 204 and headers.get('Access-Control-Allow-Origin') == origin
    assert 'content-type' in headers.get('Access-Control-Allow-Headers', '').lower()
    results = {'openlist_preflight': True}
    for label, token in [('valid_secret', secret), ('wrong_secret', 'invalid-probe'), ('missing_secret', None)]:
        payload = {'jsonrpc': '2.0', 'id': 'openlist-check', 'method': 'aria2.getGlobalOption',
                   'params': [] if token is None else ['token:' + token]}
        code, headers, raw = request('/jsonrpc', 'POST',
                                    {'Origin': origin, 'Content-Type': 'application/json',
                                     'Sec-Fetch-Site': 'same-site'}, payload)
        assert headers.get('Access-Control-Allow-Origin') == origin
        assert not headers.get('Access-Control-Allow-Credentials')
        body = json.loads(raw)
        if label == 'valid_secret':
            assert code == 200 and 'dir' in body.get('result', {})
        else:
            assert 'result' not in body and 'unauthor' in body.get('error', {}).get('message', '').lower()
        results[label] = True
    for label, foreign in [('foreign_origin', 'http://untrusted.invalid'), ('null_origin', 'null')]:
        code, headers, _ = request('/jsonrpc', 'OPTIONS', {**preflight, 'Origin': foreign})
        assert code == 403 and not headers.get('Access-Control-Allow-Origin')
        results[label + '_rejected'] = True
    code, headers, _ = request('/index.html')
    assert code == 401 and headers.get('WWW-Authenticate')
    results['ariang_login_preserved'] = True
    code, _, _ = request('/jsonrpc', 'POST', {'Content-Type': 'application/json'},
                         {'jsonrpc': '2.0', 'id': 'no-origin-check',
                          'method': 'aria2.getGlobalOption', 'params': ['token:' + secret]})
    assert code == 401
    results['other_rpc_requests_keep_web_login'] = True
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--base-url', default='http://192.168.2.1:6880',
                        help='LAN-facing Caddy URL, not loopback (needed to check web authentication)')
    args = parser.parse_args()
    base = args.base_url.rstrip('/')
    url = urllib.parse.urlsplit(base)
    if url.scheme != 'http' or url.hostname in (None, 'localhost', '127.0.0.1', '::1') or url.path:
        raise SystemExit('Use the LAN-facing HTTP Caddy origin for verification')
    os.umask(0o077)
    home = Path.home()
    prefix = Path('/data/data/com.termux/files/usr')
    config = home / 'router-data/caddy/Caddyfile'
    aria_config = home / 'router-data/aria2/aria2.conf'
    options = dict(line.split('=', 1) for line in aria_config.read_text().splitlines()
                   if '=' in line and not line.lstrip().startswith('#'))
    secret = options.get('rpc-secret', '').strip()
    if len(secret) < 24 or options.get('rpc-listen-all') != 'false':
        raise SystemExit('A strong RPC secret and loopback-only aria2 are required')
    if args.check:
        print(json.dumps(verify(base, secret)))
        return
    original = config.read_text()
    updated = patch_config(original)
    if updated == original:
        print(json.dumps({'changed': False, 'checks': verify(base, secret)}))
        return
    backup = home / 'router-data/backups/openlist' / ('aria2-browser-rpc-' + time.strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(parents=True, mode=0o700)
    shutil.copy2(config, backup / 'Caddyfile')
    (backup / 'Caddyfile').chmod(0o600)
    candidate = backup / 'Caddyfile.candidate'
    candidate.write_text(updated)
    validation = subprocess.run([str(prefix / 'bin/caddy'), 'validate', '--config', str(candidate),
                                 '--adapter', 'caddyfile'], capture_output=True)
    (backup / 'validation.log').write_bytes(validation.stdout + validation.stderr)
    if validation.returncode:
        raise RuntimeError('Caddy validation failed; see private backup validation.log')
    service = home / 'router-stack/services/caddy'
    status = subprocess.check_output(['sv', 'status', str(service)], text=True)
    pid = int(re.search(r'\(pid (\d+)\)', status).group(1))
    expected = (prefix / 'bin/caddy').resolve()
    if (Path('/proc') / str(pid) / 'exe').resolve() != expected:
        raise RuntimeError('Refusing to signal an unexpected process')
    temp = config.with_name('Caddyfile.openlist-rpc.new')
    temp.write_text(updated)
    try:
        os.replace(temp, config)
        os.kill(pid, signal.SIGUSR1)
        last_error = None
        for _ in range(15):
            time.sleep(1)
            try:
                checks = verify(base, secret)
                break
            except (AssertionError, OSError, ValueError) as error:
                last_error = error
        else:
            raise RuntimeError('Post-reload checks failed') from last_error
        after = subprocess.check_output(['sv', 'status', str(service)], text=True)
        assert int(re.search(r'\(pid (\d+)\)', after).group(1)) == pid
        report = {'changed': True, 'backup': str(backup), 'checks': checks,
                  'caddy_pid_preserved': True,
                  'config_sha256': hashlib.sha256(config.read_bytes()).hexdigest()}
        (backup / 'verification.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report))
    except BaseException:
        temp.write_text(original)
        os.replace(temp, config)
        os.kill(pid, signal.SIGUSR1)
        raise


if __name__ == '__main__':
    main()
