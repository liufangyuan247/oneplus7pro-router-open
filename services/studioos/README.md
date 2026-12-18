# StudioOS on Android + Termux

Runs the StudioOS project/finance API and both prebuilt web applications on a
OnePlus 7 Pro. The host remains the Termux application UID. A dedicated Debian
13 ARM64 PRoot guest supplies glibc and Python 3.13 for upstream binary wheels.
It does not run systemd, Docker, a database server, or a frontend build server.
PRoot is compatibility infrastructure, **not plugin security isolation**.

The PC remains a separately paired Runner for authorized local project files,
Git and builds. Do not copy its Runner credential or Windows project roots to
the phone. API identities, permission grants, plugin revisions and source Git
repositories travel with the databases and runtime files.

## Files

- Application: `~/router-apps/studioos/`.
- Source: `releases/<timestamp>-<base-commit>/`; `current` selects the release.
- Runtime: `data/` contains both databases, originals, chat attachments, exports,
  plugin records and company bare Git repositories. It is outside releases.
- Secrets: `config/runtime.env`, mode 0600. Preserve encryption and Runner pepper
  keys when migrating existing databases.
- Guest sees the application at `/srv/studioos` through one explicit bind.
- Guest: `$PREFIX/var/lib/proot-distro/containers/studioos/rootfs/`.
- Service: `~/router-stack/services/studioos/`; logs rotate at 1 MiB, 3 files.
- Graceful stop: runit `control/t` verifies the guest API PID, owner and start
  time, then sends SIGTERM to Python. PRoot alone does not forward it reliably.
- Backups: `~/router-data/backups/studioos/`.

## Preparation

Build both StudioOS frontends on the PC. The private router repository has
`tools/deploy/package-studioos.py` for packaging source/build hashes and, with
`--state`, a coherent offline data snapshot and phone configuration. Source
bundles exclude test directories, local environments and development caches.
Private runtime bundles must stay outside public Git.

Install `proot` and `proot-distro` as the Termux user without upgrading the host's
other packages. Install Debian with the alias `studioos`. Copy this directory's
files into `~/router-apps/studioos/`. Run `prepare-debian.sh` **inside that guest**,
then `prepare-runtime.sh` with the app bound at `/srv/studioos`. Both scripts
check the guest identity before doing work. The build proxy defaults to the
existing loopback proxy on port 17890 and can be set with `STUDIOOS_BUILD_PROXY`.
The API runtime does not globally inherit that build proxy.

`requirements.lock.txt` pins the verified Python runtime. Python dependencies
install from binary wheels only. Pandoc and LibreOffice run on demand for Word;
libarchive supplies `bsdtar` for RAR/7z. No converter daemon stays running.

Stage `release.tar.gz` and its `release.json` under `~/.stage/studioos-install/`.
Run `stage-release.py ~/.stage/studioos-install` with host Python: it validates
the exact file catalog and every hash before selecting the first release. It
stages subsequent releases without replacing the active one. Use
`select-release.py RELEASE_ID` only with the service stopped. The manifest identifies
the base Git commit **and every deployed file hash**, including uncommitted work.

## Data migration and first activation

1. Check that model turns and Runner operations are idle. Stop the source API
   and Runner before the final snapshot so the two databases and Git agree.
2. Keep the original Windows `.env`, Runner config and full snapshot for rollback.
3. Transfer `state.tar.gz`, `state-manifest.json`, and `runtime.env` over SSH.
4. Extract state into the application directory **only for first installation**.
   Do not extract an old snapshot over a running or existing deployment.
5. Run `relocate-state.py APP/data state-manifest.json` with host Python. It
   verifies all transferred files and database integrity, verifies original
   bytes against their content hashes, and changes only blob storage paths.
   Historical messages, tool outputs, plugin manifests and PC paths are retained.
6. Install `runtime.env` at `APP/config/runtime.env`, mode 0600. The application
   has one worker: current assistant state is partly process-local.
7. Run `install-service.py`. It checks both APIs and the service guard, and leaves
   the service stopped if activation fails. No other router service is restarted.
8. Point the existing PC Runner at the new server, preserving its identity,
   credential and roots. Enable StudioOS's `.runtime/remote-server.json` so its
   Windows launcher does not start the old API or migrate the old databases.

The hardened router deployment binds the application to `127.0.0.1:18000`
behind Router Admin's authenticated HTTPS gateway on 8443. The existing 8000
entry redirects remote browsers, while loopback access remains the phone's
recovery route. Company selection is not authentication. See
[management security](../../admin/backend/MANAGEMENT-SECURITY.md) for the
gateway, certificate trust and separately authenticated Runner routes.

## Operations

```sh
sv status ~/router-stack/services/studioos
sv up ~/router-stack/services/studioos
sv down ~/router-stack/services/studioos
tail -n 80 ~/router-stack/services/studioos/log/main/current
```

`backup-studioos.sh` makes an offline backup of **both databases, all runtime
files, secrets and active source**. Choose a maintenance window with no active
model turn or Runner operation. It stops this service only, then restores its
previous running state. Save a copy of the archive and SHA256 off the phone.
An on-phone backup does not protect against losing the phone/storage.

To restore on a clean installation: prepare the same guest/runtime, verify the
archive SHA256, inspect its members, extract into an empty app directory, and
start the service only after confirming config/paths. Never restore over live
data. The web application's finance-only backup remains narrower than this
deployment backup.

## Upgrades and rollback

Plugin editing/publishing uses the existing database/Git runtime mechanisms and
does not require replacing the source release. Since v0.4.0, versioned server
plugins run in QuickJS through scoped ports; this does not provide durable AI
job recovery after process death.

For routine core updates, use the native updater described in [AUTO_UPDATE.md](AUTO_UPDATE.md).
A stable `studioos-v*` GitHub Release is detected automatically; the updater waits
for idle, backs up both databases, switches source and checks both APIs. It rolls
back on failure. Keep old releases and backups. Never switch back to the stale PC
database after users have written new data on the phone.

Browser exit does not stop generation, but API/Android process death can still
interrupt it; the project assistant marks interrupted turns for retry. A future
durable job mechanism is required before promising restart-safe continuation.
The existing local-directory discovery feature still assumes API/Runner on one
host; known authorized sources continue through the remote Runner, while new
directory discovery needs a remote discovery mechanism or `authorize-root`.

## Automatic releases

See [AUTO_UPDATE.md](AUTO_UPDATE.md) for the native updater and GitHub Release channel. The source project also provides `deploy/termux/Publish-StudioOS.ps1`. When running the mirrored script here, pass `-Workspace` explicitly. No business data or credentials belong in source releases.


## 私有插件源码同步

独立原生服务 `studioos-plugin-sync` 每分钟同步插件私有仓库，远程只维护 `main`，各插件位于 `plugins/<key>/` 目录；远程修改导入源码草稿，不自动发布或授权。运行时 skill 正文已保存在版本化插件源码，核心仅保留初始化／迁移种子。安装脚本、密钥配置、状态查询及冲突处理见 [AUTO_UPDATE.md](AUTO_UPDATE.md)。私钥仅在手机 config 目录，不纳入本项目。


## 上线后的项目维护

日常核心发版由 OPCStudioOS 仓库的 tag/Release 与手机更新器完成；无需每版在本项目重新部署或修改路由配置。插件在独立私有仓库的 main 中管理，沿用应用内审阅、发布及授权。

本项目负责保留 Termux/Debian 运行环境、启动与备份脚本、原生更新器和同步器的部署资料。基础设施脚本或运行依赖变化时再同步维护；原生辅助脚本不随核心源码包自动替换。密钥与 GitHub 令牌只保留在手机私有 config 目录，凭据到期时更新；含凭据和业务数据的备份只放私有存储。

## 可选的 MCP 接入

从核心 v0.4.24 起，项目助手和财税助手可以共享只读 MCP 客户端。在手机 `~/router-apps/studioos/config/runtime.env` 中设置 `STUDIO_MCP_CONFIG="/srv/studioos/config/mcp.json"`。保留双引号，插件同步进程按 JSON 字符串解析环境变量。登记文件权限为 0600，按核心仓库 docs/EXTERNAL_TOOLS.md 分别授权助手修订、项目和工具摘要。更换助手修订或浏览器配置后需要重新核对授权。

手机安装 [Browser MCP](../browser-mcp/README.md) 并启用上述登记文件后，启动脚本将其默认私有套接字单独挂载为 `/run/browser-mcp.sock`。与浏览器同时自启动时至多等待 8 秒。如果启动时浏览器一直不可用，Studio OS 仍能启动。在这种情况下，需于浏览器就绪后在空闲时重启 Studio OS 以建立挂载。已建立挂载后，修改 mcp.json 的工具授权无需重启。不要把实际登记文件、站点凭据或登录态加入源码。

## v0.4.0 runtime dependency

The guest environment requires `quickjs-ng==0.18.0.1` (Linux/aarch64 wheel).
Install it inside the dedicated guest, run `pip check` and a QuickJS execution
check, then atomically update the host `requirements.lock.txt` before the core
updater applies this release. There are 52 pinned runtime dependencies. Keep
the previous dependency lock for recovery; normal releases do not run pip.
The default assistant service source is materialized once into versioned plugin
records, retaining identities, custom skills and unrevoked grant scopes.
