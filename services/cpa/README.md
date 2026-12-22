# CLIProxyAPI on the OnePlus 7 Pro router

The phone runs a device-specific CLIProxyAPI build as the `cpa` runit service. The
binary is built for Android/ARM64 from the matching upstream tag. A small local
replacement for `github.com/wlynxg/anet` avoids its obsolete Go 1.26 Android
`go:linkname` references while retaining the public interface-enumeration API
used by Pion.

## Phone paths

- Binary: `/data/local/router-releases/cpa/current/bin/cli-proxy-api`
- Persistent configuration: `~/router-data/cpa/config.yaml`
- Build metadata: `buildInfo` in the active release's `manifest.json`
- OAuth/account files: `~/router-data/cpa/auth`
- Client API key: `~/router-data/cpa/api-key`
- Management key: `~/router-data/cpa/management-key`
- Service: `~/router-stack/services/cpa`
- Rotated logs: `~/router-stack/services/cpa/log/main`
- CPA application and request logs: `~/router-data/cpa/auth/logs` (128 MB cap)
- Management center: `http://192.168.2.1:8317/management.html`

The management key intentionally reuses the router-admin password so the two
local consoles have one operator credential. The client API key remains
independent. Both key files and the CPA configuration are mode 0600; the auth
directory is mode 0700. Do not commit their contents to this workspace.

The existing router firewall accepts management traffic from the LAN and
Tailscale interfaces, then drops new input arriving from PPPoE/WAN. CPA is also
covered by runit restart, the health monitor and the Magisk low-memory
protection loop.

## Isolated upgrades

The current build is `v8.1.36-op7.4` from upstream commit
`49290bdec9e0eb8fb5b0f7c37300e1de2c404daa`. Android ARM64 SHA-256 is
`12e4e5d2db3320c5677d00cab7e9d5fcb8a707af7b0862e257eb3a1e4ad30039`.
It keeps the Android anet replacement and longest-prefix routing. Upstream
handles refresh-journal durability with syncfs. The official management page
is `v1.29.9` (SHA-256 `63930daf9177d0796772922d5192db6db75cada7b6415b529a4a21c0fb5e675a`).

Stage `binary` and `manifest.json` under `~/.stage/service-release-import/cpa/`.
Use `/data/local/router-releases/bin/router-release` for check-import, approve-state
after the isolated old/new/old round trip, and promote. Confirm the running
executable and live API before releasing Keeper. The legacy installers below
are historical references only.

## Local source and historical installers

- `source/`: pinned upstream source checkout
- `source/third_party/anet-android/`: Android build compatibility module
- `build/cli-proxy-api-android`: deployed Android/ARM64 binary
- `install-cpa.sh`: idempotent binary, data and runit installer
- `deploy-cpa-build.sh`: checksum-verifies and atomically deploys a custom build
  plus its build manifest, then health-checks the API and a real model request;
  any failure restores the previous binary and metadata
- `cpa-start.sh`: bounded readiness gate that starts CPA only after configured
  Mihomo-backed model and Antigravity egress are usable; stage it as
  `~/.stage/cpa-start` alongside the CPA binary before installation
- `deploy-cpa-start.sh`: installs the readiness gate on an existing phone with
  automatic run/start backups and health-checked rollback. Root-driven ADB
  deployments restore and verify Termux ownership before restarting the
  service, so a future root-owned `0700` file fails safely before interruption.
- `enable-cpa-health-probe.sh`: adds the CPA HTTP health probe
- `enable-cpa-oom-protection.sh`: adds CPA to the Magisk OOM protection loop
- `enable-cpa-request-logging.sh`: enables persistent application and detailed
  request logs with bounded disk usage and automatic rollback on failed restart
- `configure-antigravity-model-aliases.sh`: idempotently maps the Antigravity
  client model `gemini-3.8-flash` to CPA's provider model
  `gemini-3.8-flash-high`, then verifies the original client model name with a
  real streaming request and rolls back on failure.
- `sync-model-aliases.py`: previews or batch-adds unambiguous Gemini and Claude aliases
  through CPA's official management API. This replaces the older one-model
  helper for routine alias maintenance; see [automatic aliases](MODEL-ALIASES.md).
- `patches/0001-antigravity-longest-model-prefix.patch`: resolves unknown Gemini
  and Claude request names using configured wildcard aliases, then the longest
  registered Antigravity prefix, after exact routing. See [matching rules](MODEL-ALIASES.md).
- `patches/0002-codex-refresh-journal-sandbox.patch`: synchronizes new Codex
  refresh-journal directories through their existing ancestor, preserving durable
  claims and receipts without opening unrelated Android sandbox parents such as
  `/data/data`. This fallback is only needed for older releases.

Re-running `install-cpa.sh` preserves an existing `config.yaml`, account files
and keys. It only replaces the executable and regenerates credentials when
they are absent or match the rejected weak bootstrap value.

The previous December 13 Android build was `v8.1.23-op7.3`, based on upstream
`v8.1.23` (`60c4f9a7395c20c140d244740a766158137efbae`). Its public build
manifest is `build-info.v8.1.23-op7.3.json`; local changes are the Android `anet`
replacement, model-prefix routing and refresh-journal sandbox patches documented
above. The official Management Center page at that time was `v1.29.6`, SHA256
`d3fdd62f5d33c3fd78fd0d40d14661671789381e67be424bb6280f6b1cc9521f`.
The model-prefix update was tested on an isolated listener before deployment,
including exact/wildcard/fallback precedence and complete native Gemini streams.
Wildcard maintenance replaces nine equivalent exact aliases with nine patterns;
existing bare names remain routable. Other configuration and provider aliases
are preserved. No additional resident proxy or polling loop is installed.

The 2026-12-13 upgrade retained all three compatibility changes. Codex
authentication, handler/routing and Antigravity transport checks passed, as did
an isolated Android startup with the existing configuration and aliases.
Production Codex Responses streaming completed successfully. Configuration,
keys, account count and management HTML were verified after deployment.

Upstream `v8.1.23` has one catalog-test mismatch: its embedded GPT-5.5 model
advertises audio input, but the corresponding test expects only text/image.
The failure was reproduced in an unmodified checkout. All remaining registry
tests passed; the upstream model-capability data and test source were retained.

The 2026-12-07 upgrade passed the existing Codex authentication, request-handler,
credential-routing, Antigravity transport and model-registry tests. An isolated
Android listener verified startup, aliases and routing configuration. Production
Chat Completions and a complete Codex Responses stream passed; the Responses
probe passed again after the Usage Keeper upgrade restarted CPA. Configuration,
keys, account count and aliases were preserved. The binary and management HTML
matched their recorded checksums. Usage Keeper was upgraded to `v2.2.1-android`
with its official frontend, existing session and usage history preserved.

The 2026-12-04 upgrade passed the existing Codex authentication, request-handler,
credential-routing, Antigravity transport/OAuth and model-registry tests. An
isolated Android listener verified startup, aliases and routing configuration.
Production Codex requests passed through Chat Completions and Responses with
complete streams. Configuration and key hashes matched the pre-upgrade values;
the deployed management HTML and binary matched their recorded checksums.
Usage Keeper remained ready. Antigravity production validation could not complete.

The 2026-12-02 upgrade was cross-compiled on Windows and verified on an isolated
Android listener before deployment. Native Gemini, the unknown-name prefix
fallback, Claude Messages and Codex Responses all completed real streams both
in isolation and on the production listener. The upgrade transaction preserved
configuration, keys, account routing and network-service processes, and backed
up the stopped OAuth/Bolt state together with the old binary and management
page under `~/router-data/backups/cpa-related/20261202-120206-final`.
Usage Keeper `v2.2.0-android` retained its existing login and continued collecting
usage after the CPA restart.

The `op7.3` hotfix reproduced the refresh failure as the unprivileged Termux user,
then passed the native Android Codex authentication suite (116 test cases and
subcases), including renewal, durable receipts, cross-process locking and restart
recovery. After an isolated startup with no upstream credentials, production
automatically renewed the Codex credential and completed a `gpt-6.1-sol` stream.
Configuration, keys, account routing, network services and Usage Keeper were
preserved. The stopped binary and credential state are backed up under
`~/router-data/backups/cpa-refresh-journal/20261202-160818`. A binary rollback must
preserve any credentials and receipts rotated after this backup.

## OpenAI API credits before Codex subscription usage

Use a native `api-keys.codex` group for an official OpenAI API key. Give it a
higher `priority` than the existing file-backed Codex subscription and expose
the same model names. Clients keep one CPA endpoint and their existing client
key; CPA selects the higher-priority credential and fails over before streaming
output when the upstream refuses a request. Neither client-side model aliases
nor separate Codex providers are needed to select the funding source.

This routing applies only to clients explicitly using CPA. Keep local Codex's
normal signed-in provider as the default, and select the existing optional
`cpa` profile when using this gateway. Do not change Codex's global default
provider or its login credentials as part of server-side routing setup.

For example, the following group uses the official Responses API:

```yaml
api-keys:
  codex:
    - name: openai-grant
      base-url: https://api.openai.com/v1
      priority: 100
      request-retry: 0
      models:
        - name: gpt-6.1-sol
        - name: gpt-5.6-sol
      keys:
        - api-key: REPLACE_IN_PRIVATE_CONFIG
          proxy-url: http://127.0.0.1:17891
          disable-codex-cloaking: true
```

Keep session affinity disabled when every eligible request should prefer the
API credential over an already bound subscription. Do not add `disabled` to a
native Codex group: it is not a supported group field. Validate configuration
with a separate loopback-only instance of the actual Android binary before
restarting production. On 2026-11-09, `v8.0.61-op7.1` passed an isolated
`insufficient_quota` test: the first request tried the API credential and
completed through the existing subscription; the next request skipped that
credential while the upstream's `Retry-After` cooldown was active.

The API key does not expose the remaining promotional credit balance. Failover
depends on the upstream returning an error such as insufficient quota; if the
OpenAI project permits paid usage after promotional credits are spent, CPA
cannot distinguish that paid usage from promotional usage.
