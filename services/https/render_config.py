"""Render additive Caddy HTTPS entries. Inputs/outputs may contain credentials.

This module performs no deployment, certificate export, service restart or
firewall operation. Keep rendered production files in ignored private storage.
"""
import ipaddress
import json
from pathlib import Path
import re

BEGIN = '# BEGIN router service HTTPS'
END = '# END router service HTTPS'
CA_BEGIN = '# BEGIN router service HTTPS CA'
CA_END = '# END router service HTTPS CA'


def load_spec():
    return json.loads(Path(__file__).with_name('web-services.json').read_text())


def authority(host, port):
    try:
        address = ipaddress.ip_address(host)
        host = f'[{address}]' if address.version == 6 else str(address)
    except ValueError:
        if not re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?', host):
            raise ValueError('Invalid certificate hostname') from None
    return f'{host}:{port}'


def remove_managed(text, begin, end):
    if (begin in text) != (end in text):
        raise ValueError('Incomplete managed HTTPS block')
    if begin in text:
        if text.count(begin) != 1 or text.count(end) != 1:
            raise ValueError('Duplicate managed HTTPS blocks')
        start = text.index(begin)
        finish = text.index(end, start) + len(end)
        start = text.rfind('\n', 0, start) + 1
        finish = text.find('\n', finish) + 1 if '\n' in text[finish:] else len(text)
        text = text[:start] + text[finish:]
    return text


def site_body(text, port):
    anchor = f':{port} {{'
    matches = list(re.finditer(r'(?m)^' + re.escape(anchor), text))
    if len(matches) != 1:
        raise ValueError(f'Expected one legacy site on {port}')
    opening = matches[0].end() - 1
    depth = 1
    for index in range(opening + 1, len(text)):
        if text[index] == '{': depth += 1
        if text[index] == '}': depth -= 1
        if depth == 0:
            return text[opening + 1:index]
    raise ValueError('Unterminated legacy site')


def render(text, hosts, ca_dir, spec=None, upstream_hosts=None):
    spec = spec or load_spec()
    upstream_hosts = upstream_hosts or {}
    for name, host in upstream_hosts.items():
        if name not in spec['services'] or 'upstream' not in spec['services'][name]:
            raise ValueError('Unknown upstream override')
        # Binding overrides come from verified local listeners; never accept
        # Caddy syntax or arbitrary DNS names through this input.
        ipaddress.ip_address(host)
    hosts = list(dict.fromkeys(hosts))
    if not hosts: raise ValueError('Certificate hosts are required')
    for host in hosts: authority(host, 443)
    if not ca_dir.startswith('/') or any(x in ca_dir for x in ('"', '\n', '\r')):
        raise ValueError('Invalid CA directory')
    text = remove_managed(text, CA_BEGIN, CA_END)
    text = remove_managed(text, BEGIN, END)
    if not text.lstrip().startswith('{') or '(request_guard)' not in text:
        raise ValueError('Unrecognized base Caddy configuration')
    text = text.replace('auto_https off', 'auto_https disable_redirects')
    if 'auto_https disable_redirects' not in text:
        raise ValueError('Automatic HTTP redirects must remain disabled')
    ca = f'''{CA_BEGIN}
    skip_install_trust
    pki {{
        ca local {{
            name "OnePlus Router Local CA"
            root {{
                cert "{ca_dir}/router-ca.crt"
                key "{ca_dir}/router-ca.key"
            }}
        }}
    }}
    {CA_END}
'''
    opening = text.index('{')
    text = text[:opening + 1] + '\n    ' + ca + text[opening + 1:].lstrip('\r\n')
    # A shared guard must validate the actual transport of each listener.
    text = text.replace("!= 'http://' + {http.request.hostport}",
                        "!= {http.request.scheme} + '://' + {http.request.hostport}")

    # Preserve HTTP OpenList RPC and admit only the router's new HTTPS
    # OpenList origins. aria2 continues to validate the RPC secret itself.
    origin_http = "{http.request.header.Origin} == 'http://' + {http.request.host} + ':5244'"
    origins = ', '.join("'https://" + authority(h, 15244) + "'" for h in hosts)
    origin_tls = '{http.request.header.Origin} in [' + origins + ']'
    # Normalize the previously generated expression before making it additive.
    text = re.sub(re.escape(origin_http) + r' \|\| \{http\.request\.header\.Origin\} in \[[^\n]*\]', origin_http, text)
    if origin_http not in text:
        raise ValueError('Expected protected OpenList RPC origin rule')
    text = text.replace(origin_http, origin_http + ' || ' + origin_tls)

    generated = [BEGIN, '''(router_service_tls) {
    tls internal
}
''']
    for name, target in spec['services'].items():
        if 'upstream' not in target and 'copy' not in target: continue
        addresses = ', '.join('https://' + authority(h, target['port']) for h in hosts)
        if 'copy' in target:
            body = site_body(text, target['copy'])
            if target['copy'] == 6880:
                body = re.sub(r'protocol=http&host=[^&"\s]+&port=6880&interface=jsonrpc',
                              'protocol=https&host={http.request.host}&port=16880&interface=jsonrpc', body)
        else:
            # qBittorrent validates Host's port against its backend listener.
            # Forwarded-Host retains the external origin for its CSRF checks.
            host_header = '{upstream_hostport}' if name == 'qbittorrent' else '{http.request.hostport}'
            body = f'''
    reverse_proxy {authority(upstream_hosts.get(name, '127.0.0.1'), target['upstream'])} {{
        header_up Host {host_header}
        header_up X-Forwarded-Host {{http.request.hostport}}
        header_up X-Forwarded-Proto https
        flush_interval -1
    }}
'''
        generated.append(f'{addresses} {{\n    import router_service_tls\n{body}\n}}\n')
    generated.append(END)
    return text.rstrip() + '\n\n' + '\n'.join(generated) + '\n'


def web_config(spec=None):
    spec = spec or load_spec()
    return {'version': 1, 'services': {
        name: {k: v for k, v in value.items() if k in ('scheme', 'port', 'path')}
        for name, value in spec['services'].items()}}


def tls_ports(spec=None):
    spec = spec or load_spec()
    return sorted({v['port'] for v in spec['services'].values() if 'upstream' in v or 'copy' in v})
