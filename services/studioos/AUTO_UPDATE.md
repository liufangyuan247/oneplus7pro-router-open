# 手机发版与自动更新

应用插件发布即时生效。核心程序发版由独立的 Termux 原生 updater 管理，不在应用或 AI 的权限范围内；助手不能绕过插件边界发布核心程序。

## GitHub 自动发布渠道

将经过构建验证的提交推送为 `studioos-v*` 标签，例如 `studioos-v0.2.0`。GitHub Actions 校验应用插件源码构建，打包 API、可信界面宿主、受控编译器与 policy-packs，发布 `release.tar.gz`、`release.json`、`update.json`。打包器不包含运行数据、聊天、凭据、插件数据库、私有配置或测试。标签与 Release 是显式的发版动作，普通代码推送不部署。

手机每 5 分钟查询仓库最新正式 Release，每分钟检查本地投递目录。只接受 tag 前缀 `studioos-v`，不接收草稿和预发布；按 built_at 防止自动降级。所有内容从 GitHub HTTPS API 获取，私有仓库使用手机上的 `~/router-apps/studioos/config/github-release-token`，文件权限必须为 0600。使用仅对本仓库授予 Contents: Read 的 fine-grained token；令牌不应进入仓库、对话或日志。无令牌或授权不足时本地投递更新仍有效，GitHub 渠道会报告 CHANNEL_AUTH_REQUIRED。私有仓库已授权但尚无正式 Release 时报告 NO_RELEASE_AVAILABLE；已有发布但缺少更新资产时报告 RELEASE_INCOMPLETE；已安装同版或更新版本时报告 UP_TO_DATE。Git 标签本身不等于正式 Release。

本地目录先读取小型描述文件，与已安装版本比较。已安装或更旧的投递包跳过压缩包读取；符合更新条件的候选仍须完成下述所有校验，校验后再次确认版本。这样可保留旧包供维护，避免空闲时每分钟重复解压、校验整包。旧包的跳过不影响 GitHub 渠道检查。

配置文件为 `~/router-apps/studioos/updates/config.json`：

```json
{"enabled":true,"github_repository":"liufangyuan247/OPCStudioOS","github_poll_seconds":300}
```

`updates/status.json` 记录最近状态，`last-success.json` 记录已安装版本，`failed.json` 阻止反复安装失败版本。定位并解决失败后，由维护者移走 failed.json 才允许重试同一版本。停用自动更新将 enabled 设置为 false；更新器服务为 `studioos-updater`。

## 从开发机投递

```powershell
.\deploy\termux\Publish-StudioOS.ps1
```

脚本构建并打包当前工作区，将三个公开源程序资产投递到手机，最后原子发布描述文件。手机自行等待空闲、校验并切换，无需手动停止、解压、切换链接或重启。`-SkipBuild` 只供已完成构建的维护流程使用。交付包保存在开发机临时目录，供审阅与追溯；清单记录 base_commit、working_tree 与各文件 SHA256。

## 安全更新事务

1. 校验描述、源码清单、每个文件与压缩包 SHA256；拒绝路径穿越、重复项、链接、设备文件或运行数据；只接受指定源目录。
2. 对照已安装 Python 依赖锁。依赖变化报告 RUNTIME_UPDATE_REQUIRED，交给维护者更新运行环境，不冒险自动 pip 升级。
3. 将源码放入新 releases 目录并复核。检查两个助手和 Runner 是否运行中，忙则延后。
4. 与备份程序共用维护锁，暂时拒绝新的修改请求，再次检查空闲。已有后台对话不会因浏览器退出而中止，更新器不会主动停止忙碌对话。
5. 通过现有 runit 控制安全停止服务，备份两个 SQLite 数据库，原子切换 current，启动并检查两个健康接口。
6. 失败时停止新版本、恢复此次空闲点的数据库快照、切回旧源码并检查健康。更新窗口拒绝用户写入，避免回滚丢失新业务。附件与插件文件保持在持久目录；失败启动可能留下不再引用的插件 Git 对象，不覆盖用户原件。

阶段日志 in-progress.json 支持 updater 进程或设备重启后的完成／回滚恢复。自动更新仅接受 additive schema 声明；破坏性数据库迁移必须单独维护。自动回滚不是完整灾备，完整数据与原件备份仍使用既有 backup-studioos.sh。

首次安装需要复制 auto-update.py、install-updater.py 到应用目录，再运行原生 Termux Python 的 install-updater.py；依赖已有的 stage-release.py、select-release.py、安全 runit 控制以及 requirements.lock.txt。更新器本身不从应用 Release 自动覆盖，属于少量受维护的部署基础设施。

已接入隔离发布的更新器使用 `/data/local/router-releases/studioos-updater/current/run`，封存自己的 Python、标准库及动态依赖。其私有配置和业务数据仍在原应用目录。普通更新通过 `router-release check-import studioos-updater` 准备并验证候选，再通过 `import` 或 `promote` 切换；旧安装器拒绝覆盖。操作只切换更新器，不停止 StudioOS 主服务。切换前确认更新器在休眠且无维护事务；原生恢复器保留版本和启动器的回退路径。


## 私有插件源码同步

`studioos-plugin-sync` 是独立 Termux 原生服务，与核心更新器分离，每分钟同步一次。源码分发不需要重启主服务。专用 SSH Deploy Key 只授权插件仓库写入，不授权核心仓库；私钥仅保存在手机 `config/plugin-repository-ed25519`（0600），GitHub 主机公钥由维护者从已有可信记录写入 `config/plugin-known-hosts`。禁止把这些文件打包、提交或暴露给助手。

安装时复制 `plugin-sync.py`、`plugin-bridge.py`、`install-plugin-sync.py` 到 `~/router-apps/studioos/`，然后使用原生 Python 运行：

```sh
python ~/router-apps/studioos/install-plugin-sync.py git@github.com:OWNER/PRIVATE-PLUGINS.git COMPANY_UUID
```

固定配置在 `config/plugin-sync.json`，含 enabled、repository、company_id；只有维护者可修改。同步使用独立 `data/plugin-sync/<company>/repository.git`，不会修改应用源码仓库的配置或分支。`data/plugin-sync/<company>/status.json` 保存状态；公司隔离 API `/api/workbench/development/sync-status` 及助手 `inspect_plugin_source(list_changes=true)` 可查看状态与待审草稿，不显示密钥或配置。

- 远程只推送 `main`，在 `plugins/<key>/` 目录汇总各插件文件与 `plugins.lock.json`。数据库实际记录的不可变源码 commit 作为 main 的祖先保留，应用内独立版本记录与本地插件分支继续保留。锁文件记录 head/active 映射与摘要，不含授权、聊天和业务数据。skill 正文可能有业务偏好，因此仓库应保持私有。
- 助手在应用里提交源码后，异步同步无需网络成功才完成本地保存。网络失败自动重试，不强推、不 mirror、不远程删除。
- 在远程 `main` 修改 `plugins/<key>/` 后，后台校验文件协议及身份边界，导入未执行的源码草稿。通过助手或审阅页查看、提交并发布；运行权限另行授予。新增插件遵守同一机制。Git push 不是部署指令。
- 本地和远程同时修改、远程删除会暂停同步；main 的并发更新由 Git 快进约束保护，报告 REVIEW_REQUIRED 或 RETRY_PENDING。维护者需对比合并；只在 `main` 编辑插件目录，不手工编辑生成的锁文件。保留远程根目录的普通说明文件。
- 同步进程共用 `.maintenance-lock`，避免与备份或更新同时维护；网络阶段不持有业务数据库事务。Git 禁用 hooks、全局配置、签名和交互，不执行插件 JS，不改变发布或授权。桥接程序仅在隔离客体中调用既有受限源码机制。

检查：`sv status ~/router-stack/services/studioos-plugin-sync`。停用可将 enabled 设为 false；单次维护可运行 `python ~/router-apps/studioos/plugin-sync.py --once`（先停用常驻服务，避免重复实例）。核心私有 Release 的读取令牌仍需单独配置，插件 Deploy Key 不能替代。

## v0.4.6 应用界面源码迁移

默认产品界面由版本化 studio-ui 插件提供，核心发布可信宿主和通用构建工具链。Android/Termux 在 proot Linux ARM64 中使用 Node.js 20+、Git、锁定的 esbuild/oxide 组件。首次升级前同步本目录 auto-update.py 与 plugin-sync.py；更新器按候选 release 的源码、policy-packs 和工具链预热缓存，旧服务继续运行，成功后才停机备份切换。首次进入新界面须在可信宿主授予 application-runtime。后续 UI 插件独立发布并在刷新后生效，不需要重启核心。
