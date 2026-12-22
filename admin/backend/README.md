# OnePlus Router Admin

Local-only All-in-One management console for the rooted OnePlus 7 Pro router
appliance. The Go backend runs as the Termux application UID under the existing
runit supervisor and serves the statically exported dashboard on TCP 9090.

Password sessions expire after eight hours. The optional HTTPS deployment adds
Router Admin on 9443 and an authenticated StudioOS gateway on 8443 while keeping
strict loopback recovery. See [MANAGEMENT-SECURITY.md](MANAGEMENT-SECURITY.md) for
configuration, certificate trust, Runner compatibility and rollback.

The console provides authenticated live monitoring for CPU, memory, thermal
zones, battery/PD, interfaces, clients, storage, USB and runit services. Service
actions use a fixed allowlist. Network settings are saved as a non-applied draft
until both Ethernet adapters have been identified by stable hardware identity.
Interface throughput is sampled once per second by the backend and reported as
a five-second sliding average, so multiple dashboard clients cannot disturb the
measurement window or amplify short proxy and storage-buffer bursts.

The **硬件健康** page adds UFS wear ranges, power/thermal trends and bounded
incident history within the same Go process. It reuses the five-second sampler,
uses a private pure-Go SQLite store and cannot change hardware or services.
See [hardware health](HARDWARE-HEALTH.md) for configuration, retention, resource
measurements, validation, limitations and recovery. Deployment uses a protected
Router Admin release, with the previous executable and frontend retained.

The **日志** page is a read-only OpenWrt-style diagnostic viewer. It combines
kernel, removable-storage, network, aria2, OpenList and Router Admin logs, marks
I/O errors and USB disconnects by severity, supports source/level/search filters
and refreshes every five seconds. The aggregated event view also detects stale
block-device mount records left behind after a USB disk reconnect. URL query
strings and common secret fields are redacted before log entries reach the
browser. Kernel history starts again after each device reboot.

CLIProxyAPI (CPA) is managed as the `cpa` runit service. Its service card opens
the bundled management center on TCP 8317 and exposes the same start, stop,
restart and log controls as the other application services.

CPA Usage Keeper is managed as the `cpa-usage-keeper` runit service. Its card
shows the live PID and uptime, opens the standalone dashboard on TCP 8320, and
uses the common log, start, stop and restart controls.

The **AI 服务** group includes **Browser MCP · 浏览器**. The `browser-mcp`
runit service supports start, stop, restart and logs. The card shows the
process state separately from the MCP handshake. Router Admin reads the
server version from an initialize response on the private Unix socket at
`~/router-apps/browser-mcp/state/browser.sock`. The probe does not open a
web page or launch Chromium. Keep the default socket path for this integration.
See [Browser MCP](../../services/browser-mcp/README.md) for service setup.

StudioOS is managed as the `studioos` runit service. The **业务应用** group lists
it as **StudioOS · 项目与财税**, with one **打开** button for the home page on
TCP 8000. Project and finance management share the same status, logs and service
controls. `deploy-studioos-service-card.sh` deploys the admin binary and static
frontend from `~/.stage/studioos-card/` with checksum checks and rollback; it
restarts Router Admin only.

The card reads StudioOS's active `current/release.json` and the native updater's
`updates/status.json` on every snapshot. It displays formal versions such as
`v0.4.0`, with deployment IDs retained in tooltips. An explicit manifest version
is preferred; older manifests are matched to the published release descriptor
by exact manifest SHA256. This small metadata lookup reuses the existing private
read-only GitHub credential on the router and caches verified associations in
`updates/admin-release-versions.json`. Unconfirmed builds show a pending version
label rather than borrowing the latest release's version. Requests occur in the
background, at most once per five minutes when a version is missing. No source
archives are downloaded and credentials are never returned to the browser.
Newer pending release IDs show an update badge,
with busy, maintenance, runtime, authorization and rollback states kept distinct.
Missing or stale checks do not claim the application is up to date. The card
does not run the updater to check for updates.

The **代理** page manages the standalone Mihomo core, multiple subscriptions,
proxy groups, node delay tests, connections, persistent mode/listener settings,
and whole-home transparent routing. The whole-home switch covers
both LAN clients and local Android/Termux application traffic; there is no separate
Android system-proxy switch. MetaCubeXD is reached through an authenticated reverse
proxy, while Mihomo's controller remains bound to loopback.

Each subscription card also offers **订阅中转** for Clash / Mihomo clients.
Enable it to get a persistent URL and a locally generated QR code. Public
`GET /sub/<id>/<random-token>/<subscription-name>.yaml` requests read only that subscription's local
node cache. They never download the provider URL, including when the provider
link has expired or the cache is unavailable. Changing the source URL or a failed
refresh does not invalidate the relay: it continues to serve the last saved
document until a successful update replaces it. Router activation still requires
a cache matching the configured source URL.
The response body is the original cached subscription document, byte for byte,
including all nodes, groups, rules, DNS, comments and provider definitions. No
client routing configuration is regenerated. The profile title and UTF-8 download
filename use the router subscription name with `（中转）` appended. Newly copied
URLs also end in that readable filename; previously imported token-only URLs
remain valid and serve the same original document.

Relay management uses the authenticated
`/api/mihomo/subscriptions/relay` endpoint. POST actions `enable`, `disable` and
`rotate` operate independently for each subscription and preserve its upstream
URL, active state and automatic-update policy. A 256-bit token is persisted in
the existing mode-0600 subscription store; disabling or rotating invalidates the
old URL. QR images are generated on the router without third-party services.
Clients must be able to reach the address used to open the management page;
remote users can open it through their existing Tailscale connection.

`deploy-subscription-relay.sh <binary-sha256> <web-archive-sha256>` installs
`~/.stage/router-admin-relay` and `~/.stage/router-admin-relay-web.tar.gz`, keeps
the existing service scripts, backs up the backend and frontend, verifies that
subscription cache checksums remain unchanged, and rolls back an unhealthy
release. It does not refresh subscriptions or restart the Mihomo core.

The **服务** page also contains a protected Tailscale control panel. It reports
the node state, Tailscale IP and `192.168.2.0/24` subnet-route status, and offers
start, restart, guarded stop, login and reauthorization actions. These actions
operate the existing root supervisor and do not migrate Tailscale into runit.
Tailscale also appears in the unified **网络与安全** service list with its PID,
uptime and installed version. A lightweight local process check reads its Root
supervisor state without polling peers or the Tailscale cloud on each dashboard
refresh. Start/stop/restart and logs use the same private Root helper.
The existing hourly update checker and **检查更新** button compare the installed
version with `tailscale/tailscale`'s latest official stable GitHub release.
The dedicated Root updater supports one-click upgrades, persistent progress and
rollback. It replaces matching `tailscale` and `tailscaled` binaries from the
official stable ARM64 archive after SHA256 and executable validation. A stopped,
consistent state backup allows recovery of both programs and login state if
identity, online status, versions or subnet routes fail verification. The
generic single-binary updater never handles this service.

**自动安装与维护记录** exposes optional automatic installation (off by default,
04:00–04:59 Beijing time). The existing hourly checker initiates work only after
the stable release has been published for 24 hours; remote management, active
traffic or a previously failed target defer installation. The detached worker
continues after page reload or a temporary Tailscale disconnect. Native Root
recovery also works without Python, Termux, the dashboard or Internet access.

`GET/PUT /api/services/tailscale-upgrade` reads task progress or saves
`{"enabled":false,"hour":4}`. Existing service upgrade/rollback POST endpoints
return HTTP 202 with a task for Tailscale. Install the Root helpers first using
[the updater instructions](../../android/router-stack/TAILSCALE-UPDATES.md), then
run `deploy-tailscale-updater.sh <binary-sha256> <web-archive-sha256>` against
`~/.stage/tailscale-admin/{router-admin,web.tar.gz}`. The deployer backs up and
health-checks Router Admin, checks subscription-cache hashes and restores the
old admin on failure.

Runtime paths:

- Binary: `/data/data/com.termux/files/usr/bin/router-admin`
- UI: `/data/data/com.termux/files/home/router-admin/web`
- Password: `/data/data/com.termux/files/home/router-data/admin/password`
- Remembered sessions: `/data/data/com.termux/files/home/router-data/admin/sessions.json`
  (hashed session identifiers only, mode `0600`; explicit logout revokes them)
- Network draft: `/data/data/com.termux/files/home/router-data/admin/network-draft.json`
- Service: `/data/data/com.termux/files/home/router-stack/services/router-admin`
- Browser terminal: `/api/terminal` (authenticated WebSocket, at most two sessions)
- Browser screen control: `/api/screen` (one on-demand scrcpy session)
- Deterministic wake/unlock and lock actions: `/api/device/power` (authenticated POST)
- Battery guard configuration: `/api/power/battery-guard` (authenticated GET / POST)
- Read-only system log viewer: `/api/system-logs` (authenticated GET)
- scrcpy server: `/data/data/com.termux/files/home/router-data/remote/scrcpy-server-v3.3.1`

The dashboard's Remote page provides an in-browser Termux/root terminal and
an in-browser Android screen with mouse, touch, wheel and keyboard control.
Screen encoding is limited to 1280 pixels, 30 FPS and 3 Mbit/s, starts only
while the page is connected, and is terminated when the page closes.
The encoder uses H.264 Baseline / Level 4 so the software decoder also works
when the dashboard is opened over plain LAN HTTP and WebCodecs is unavailable.
It also starts with `power_on=false`, so opening the web screen does not wake
the physical OLED panel or trigger OnePlus display/infrared power handling.
The screen toolbar can explicitly wake and dismiss an unsecured swipe lock, or
put the display back to sleep. A configured PIN, pattern, or password is never
bypassed.

Text clipboard sharing is bidirectional. With the screen focused, `Ctrl+V`
copies the browser clipboard to Android and pastes it into the focused field.
Android clipboard changes are returned to the dashboard; HTTPS pages try to
write them to the browser clipboard automatically, while the LAN HTTP page
offers a **复制手机剪切板** button because browsers forbid silent clipboard
access in an insecure context. Clipboard payloads sent by the browser are
limited to 240 KiB so they remain below the screen WebSocket read limit.

The dashboard static-site installers retain the previous site and scrcpy
assets under `router-data/backups/router-admin/<timestamp>` and check both the
health API and the home page. Once Router Admin's executable is adopted into
isolated releases, publish it through the protected import workflow rather
than overwriting `$PREFIX/bin/router-admin`. Its candidate must pass the same
exact executable/runtime state-compatibility approval as other stateful apps.

Ordinary service upgrades now use the protected
[isolated release controller](../../services/release-manager/README.md).
The API submits durable asynchronous jobs; it does not install APT packages or
replace shared Termux libraries. Unadopted services fail closed. Existing
Tailscale and StudioOS release workflows remain separate; KMS is excluded and
core supervision/SSH components stay outside ordinary app updates. The fixed
application scope includes the original six services plus aria2, Caddy,
AdGuard Home, Router Admin, Samba, PairDrop, SearXNG and Browser MCP. Being in
that scope does not prove a launcher migration has finished or enable generic
upgrades for an app without an explicitly supported update source.

Service snapshots read the sealed manifest and actual recovery result.
`RECOVERING` stays in progress until the actual process, mapped runtime and
service endpoint pass; only `RECOVERED` with `ok:true` represents verified
readiness. A first-migration rollback can leave the original service healthy
while `migration-state.json` records `isolated:false`; the card then requires
migration again and refuses ordinary upgrade/rollback. Version-name-only
`compatiblePairs` cannot authorize a switch: root `approve-state` installs a
successful isolated round-trip report bound to both main-program SHA256 and
the complete `runtimeFiles` inventory.

The existing keeper also triggers conservative daily release cleanup without
another daemon. Manual cleanup defaults to dry-run; deletion requires explicit
apply and preserves current, previous, baseline, pending and live-namespace
references. CPA has a local Android-only rescue entrypoint documented with the
controller, independent of the Agent session. Deployment status and private
acceptance reports must be checked separately from these supported capabilities.

## Reversible Android router profile

`debloat-router.sh` disables 70 nonessential Google/OnePlus applications for
Android user 0 without deleting system APKs. Core UI, Settings, WebView,
keyboard, networking/tethering, USB, media storage, DocumentsUI, file manager,
Termux and Magisk remain enabled.

Rollback data is stored on the phone at
`/sdcard/OnePlusRouter/debloat-disabled-packages.txt`; run
`su -c 'sh /sdcard/OnePlusRouter/restore-debloat.sh'` to re-enable only the
packages disabled by this profile. `com.oneplus.opbackup`, which was already
disabled by the OTA blocker, is intentionally excluded from the rollback list.

## OxygenOS Chrome compatibility

The stock OxygenOS 11 browser is Chrome 87. Next.js 16 emits class static
blocks that require a newer browser, which previously left the phone on the
server-rendered “connecting to router core” screen. `npm run export` now runs
`scripts/compat-chrome87.mjs` after the static export and transpiles every
JavaScript chunk with an esbuild `chrome87` target before deployment.
