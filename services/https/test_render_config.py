import unittest
from render_config import render, web_config, tls_ports

BASE = '''{
    admin off
    auto_https off
}
(request_guard) {
    @foreign_origin expression "{http.request.header.Origin} != '' && {http.request.header.Origin} != 'http://' + {http.request.hostport}"
}
:6880 {
    route {
        @openlist expression "{http.request.header.Origin} == 'http://' + {http.request.host} + ':5244'"
        redir /op7p-setup "/index.html#!/settings/rpc/set?protocol=http&host=192.168.2.1&port=6880&interface=jsonrpc&secret=test-secret" 302
        basic_auth { user test-hash }
        reverse_proxy 127.0.0.1:6800
    }
}
:5573 {
    basic_auth { user test-hash }
    reverse_proxy 127.0.0.1:5572
}
http://127.0.0.1:18001 {
    file_server
}
'''


class RenderTests(unittest.TestCase):
    def test_preserves_existing_routes_and_auth(self):
        text = render(BASE, ['192.168.2.1', 'fd00::1'], '/private/tls')
        self.assertIn('http://127.0.0.1:18001', text)
        self.assertEqual(text.count('basic_auth { user test-hash }'), 4)
        self.assertIn('protocol=https&host={http.request.host}&port=16880', text)
        self.assertIn('https://[fd00::1]:18317', text)
        self.assertIn('flush_interval -1', text)
        self.assertIn('skip_install_trust', text)
        self.assertNotIn('tls_insecure_skip_verify', text)
        self.assertIn('header_up Host {upstream_hostport}', text)
        self.assertIn('header_up X-Forwarded-Host {http.request.hostport}', text)

    def test_idempotent_and_keeps_root_identity(self):
        first = render(BASE, ['192.168.2.1'], '/private/tls')
        second = render(first, ['192.168.2.1'], '/private/tls')
        self.assertEqual(first, second)
        self.assertEqual(second.count('pki {'), 1)
        self.assertEqual(second.count('key "/private/tls/router-ca.key"'), 1)

    def test_rejects_invalid_host_and_incomplete_config(self):
        for host in ['bad/host', 'injected\nsite', 'user@host']:
            with self.assertRaises(ValueError): render(BASE, [host], '/private/tls')
        with self.assertRaises(ValueError): render('broken', ['router.test'], '/private/tls')

    def test_only_web_entries_are_generated(self):
        self.assertEqual(len(tls_ports()), 9)
        for name in ['sshd', 'samba', 'tailscale', 'kms', 'browser-mcp']:
            self.assertNotIn(name, web_config()['services'])

    def test_listener_override_does_not_change_public_entry(self):
        text = render(BASE, ['router.test'], '/private/tls',
                      upstream_hosts={'searxng': '192.0.2.1'})
        self.assertIn('reverse_proxy 192.0.2.1:8888', text)
        self.assertIn('https://router.test:18888', text)
        self.assertIn('reverse_proxy 127.0.0.1:8317', text)
        for overrides in ({'searxng': 'host\nmalformed'}, {'sshd': '127.0.0.1'}):
            with self.assertRaises(ValueError):
                render(BASE, ['router.test'], '/private/tls', upstream_hosts=overrides)


if __name__ == '__main__': unittest.main()
