# Management authentication and HTTPS

The optional HTTPS deployment keeps Router Admin and StudioOS behind one
password and one in-memory browser session. It adds no resident proxy process.
Existing OpenList, CPA, Keeper, Rclone and AriaNg authentication is independent.

## Access

| Service | LAN / Tailscale | Recovery on the router phone |
| --- | --- | --- |
| Router Admin | `https://<router-address>:9443/` | `http://127.0.0.1:9090/` |
| StudioOS | `https://<router-address>:8443/` | `http://127.0.0.1:8000/` |

Remote HTTP pages redirect to HTTPS; remote HTTP mutations are rejected.
Remote requests always require the administrator password. Login lasts at most
eight hours, ends on service restart, and uses an HttpOnly, SameSite=Strict,
Secure cookie over HTTPS. There is no indefinite "remember me" login. The old
persisted session file is discarded on startup. Initial passwords are no longer
printed in service logs. Five failed logins from one address block that address
for ten minutes.

Local recovery requires a real loopback connection, a loopback Host, no
forwarding headers, and a matching browser Origin. Cross-site browser requests
are rejected even on GET and WebSocket routes. Merely supplying `Host:
127.0.0.1` or `X-Forwarded-For: 127.0.0.1` from the LAN grants no access.
Applications running on the phone can still access loopback: this is an
intentional recovery trust boundary, not hardware attestation.

## Runtime configuration

The runit launcher sources `~/router-data/admin/management.env` if present:

```sh
export ROUTER_ADMIN_HTTPS_LISTEN='0.0.0.0:9443'
export ROUTER_HTTPS_HOSTS='127.0.0.1,localhost,::1,<LAN-IP>,<Tailscale-IP>,<Tailscale-DNS-name>'
export ROUTER_STUDIO_LISTEN='0.0.0.0:8000'
export ROUTER_STUDIO_HTTPS_LISTEN='0.0.0.0:8443'
export ROUTER_STUDIO_UPSTREAM='http://127.0.0.1:18000'
```

Replace placeholders with the router's real addresses. Native TLS requires no
`X-Forwarded-Proto` trust. The listener setup fails as a whole if any configured
port cannot bind. Without the optional configuration, the original HTTP
listener remains available with finite password sessions and local recovery.

StudioOS itself must listen **only** on `127.0.0.1:18000`, configured through
`STUDIOOS_LISTEN_HOST` / `STUDIOOS_LISTEN_PORT` in its private `runtime.env`.
Move the backend and enable the gateway together during an idle maintenance
window. The gateway protects project/finance APIs, downloads and application
HTML. It preserves streaming responses and WebSockets. It strips the router's
cookie before forwarding to StudioOS. Browser login pages do not change upstream
StudioOS source releases, so ordinary upstream upgrades retain the protection.

Existing Runner calls may continue on their original address. Only an explicit
method/path allowlist of upstream routes already requiring `require_runner`
can pass without a browser session, and upstream still validates the credential.
Fake Bearer tokens do not grant access to project/finance APIs. Adding a new
Runner endpoint requires reviewing its upstream authentication before extending
the allowlist. These legacy HTTP Runner calls retain their existing transport;
migrate the Runner separately to HTTPS for transport encryption. Health probes
remain public and do not return business data. New Runner pairing is performed
through local recovery or an authenticated browser session.

## Certificates

The server creates an installation-specific ECDSA CA and stores its private key
at `~/router-data/admin/tls/router-ca.key` (0600). The CA lasts ten years; server
certificates last 90 days and renew on TLS handshakes when less than seven days
remain. Renewal keeps the same CA. Losing part of the CA identity fails closed.
TLS 1.2 is the minimum, including support for the router phone's older browser.

Other devices need to trust `router-ca.crt` once. Copy the public certificate
over the existing authenticated SSH connection and verify its SHA256 fingerprint
before importing it. The public certificate is also downloadable at
`/router-ca.crt`; an unauthenticated HTTP download alone is not a trusted way to
establish that identity. Never export or commit the CA key. Browsers show a
certificate warning until trust is installed. Tailscale public certificates can
be considered after HTTPS certificates are enabled in the tailnet console.

Keep port 18000 blocked on both IPv4 and IPv6. Permit 8443/9443 only on LAN and
Tailscale; never add WAN port forwarding. Keep each iptables multiport rule at
15 ports or fewer. The token-protected `/sub/` relay remains available at its
existing HTTP URLs and reads only saved subscription documents.

## Rollback

Before rollout, back up binary, frontend, admin password/session files, runit
launcher, management environment, StudioOS runtime environment and the root
firewall script. Do not back up live business databases for a network-only
change, and do not overwrite those databases during rollback. Stop the native
StudioOS updater during the short cutover, restore its previous running state
afterwards, and verify the local upstream, HTTPS gateway and existing Runner
authentication. Restore both backend binding and gateway together on failure.
Existing public-key SSH on port 8022 remains the independent recovery channel.
