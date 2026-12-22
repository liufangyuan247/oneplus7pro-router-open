# 独立服务发布与恢复

2026-12-18 的事故中，服务升级通过 `dpkg` 改动了整个 Termux 的 OpenSSL/ICU；回退又受到 `Pre-Depends`、`Replaces` 和文件归属影响，最终连启动检查、SSH 工具及充电脚本都受到了影响。本组件将应用发布和共享底座维护分开：先准备独立版本，再验证和切换，恢复逻辑留在 Android 系统一侧。

## 支持范围与运行边界

控制器只接受以下 14 个固定服务名。列入范围表示代码支持，不表示每项都已经完成实机迁移；实际结果以发布状态、真实进程和就绪接口验收为准。

| 类型 | 服务 |
| --- | --- |
| 首批应用 | `rclone`、`qbittorrent`、`openlist`、`mihomo`、`cpa`、`cpa-usage-keeper` |
| 扩展二进制服务 | `aria2`、`caddy`、`adguardhome`、`router-admin`、`samba` |
| 带应用运行时的服务 | `pairdrop`、`searxng`、`browser-mcp` |

KMS 完全排除在安装、启停、恢复、探测和清理清单之外。`sshd`、`runsv`、`healthd` 等基础运行组件保持固定，不随应用发布更新。Tailscale 的配对程序升级和 StudioOS 的版本目录升级继续使用各自流程。

普通升级只下载、校验和解包 APT 包，不运行包安装、卸载或维护脚本。GitHub 资产必须有官方 SHA256；缺少摘要时拒绝发布。准备进程使用私有挂载空间，将 Termux PREFIX 设为只读，降为 Termux UID、清空 capabilities、设置 no-new-privs，并遮蔽常见 root 入口；宿主挂载空间保持原样。

APT 候选先在任务目录刷新签名索引，解析及下载始终使用同一套私有索引；列表、缓存和日志都不写入共享 PREFIX。索引或包下载失败时，使用官方 Termux 源重新准备完整依赖集合，不混用失败镜像已经解包的内容。沿用受信任的 APT 公钥，不允许未认证或不安全源，并禁用全局更新钩子。两次均失败时，网页显示具体索引、依赖解析或依赖包下载阶段，现有版本保持运行。

root 控制器验证文件清单、摘要和 ELF 依赖闭包，将版本封存在 `/data/local/router-releases/<service>/releases/<id>/`。服务入口为该服务的 `current/run`，运行库及应用代码随版本封存，账号、配置、会话和业务数据继续使用原持久目录。普通发布不覆盖共享 `$PREFIX/bin`、`$PREFIX/lib` 或软件包数据库。

Node/Python 服务还需要封存解释器、应用资源和原生模块依赖。Samba 的编译路径包含绝对模块目录和 RPC helper 路径，专用原生 launcher 在该进程的私有只读挂载空间内重定向这些路径；仅设置 `LD_LIBRARY_PATH` 不足以完成隔离。验收同时核对真实进程及实际库映射，包括 `dlopen("libz.so")` 一类未版本化别名，不能只检查 `DT_NEEDED`。

这套机制防止正常发布误伤共享底座，不是针对具有不受限 root 权限管理员的安全边界，也不把候选程序与所有用户数据完全隔离。

## 状态兼容性必须绑定实际发布内容

有状态服务的程序或运行时发生变化时，控制器通过 `state_approvals.py` 检查独立状态往返验证报告。报告必须同时绑定两端的：

- 产品版本和主程序 SHA256；
- `runtimeFiles`：除主程序外，封存清单内其余所有文件的路径与摘要；
- `runtimeSha256`：上述文件表的规范化摘要。

报告须证明在私有挂载、私有网络、私有根文件系统中以非 root 运行候选，不暴露宿主 procfs，并按 **原版 → 候选 → 原版** 的顺序真实打开私有状态副本。每一步均须通过就绪检查，且受保护的数据对象没有改变。验证器及适配器未能安全验证的服务或版本对保留门禁；相同主程序摘要却使用不同版本标签，不能充当跨版本证据。

root 使用固定接口安装成功报告：

```sh
su -c '/data/local/router-releases/bin/router-release approve-state openlist REPORT_ID'
```

将 `REPORT_ID` 替换为验证器生成的 32 位十六进制工作目录 ID。输入只能是 root 保护的 `~/.stage/state-compatibility/<REPORT_ID>/report.private.json`；控制器验证报告后，将其保存到该服务的 `compatibility-reports/<报告摘要>.json`，再登记到 `state-compatibility.json` 的 `validatedPairs`。切换时重新核对报告及当前、候选的完整指纹。

`compatiblePairs` 版本名列表仅用于展示，手填它不能批准发布。导入清单中的 `stateCompatibility: "bidirectional"` 声明同样不能替代实际报告。更换程序、依赖或 wrapper 后，旧报告不会自动适用于新文件；同版本且仅补充内容与已封存库摘要一致的库别名，按控制器的别名修复规则处理。

`validate-state-compatibility.py` 为已有适配的服务创建私有状态快照并执行往返。候选必须来自允许的私有备份或已封存发布目录，报告不直接批准生产切换。它的日志和状态副本可能包含账号数据，只能留在私有工作目录或被忽略的私有运维目录。

## 发布、首次迁移与中断恢复

同一时间只允许一个发布事务。下载、解包、版本和临时实例预检完成前保留现有服务。切换前先持久化恢复记录，再单独停止目标服务、原子更换 `current` 指针、启动并核对实际程序文件及服务接口；失败时恢复旧版并再次验证。

首次迁移还要在改写 launcher 前保存其内容、权限、摘要和原程序摘要。迁移工作进程继承已持有的事务锁，原启动脚本和恢复日志在断电或工作进程退出后仍可使用。`adopt` 成功只表示当前版本已封存，不表示 launcher 已迁移或进程已切换。

健康检查发现未完成发布记录时，让发布控制器负责启停，避免争抢。网页只提交异步任务，关闭页面或 HTTP 超时不会终止任务。Magisk keeper 每 30 秒检查未完成工作，Android 原生恢复器通过 runit 控制 FIFO 恢复服务，无需 Termux `sv` 或 Python。恢复分轮核对版本摘要、真实 `/proc` 程序文件、运行时映射和专属就绪接口，失败记录持续保留并阻止新的普通发布。

恢复版本指针或发送启动指令时，任务仍为 `RECOVERING`；只有实际进程和接口通过验证，才写入 `RECOVERED`、`ok:true` 并归档恢复记录。旧版遗留的“指针已恢复但未验收”结果也需补验。

首次迁移失败时，恢复器可以验证并恢复原 launcher、原程序及其接口。此时记录 `ROLLED_BACK`、`serviceReady:true`、`migrationRolledBack:true`，并写入 `migration-state.json` 的 `isolated:false`。服务恢复可用不等于隔离完成；后台显示需重新迁移，普通升级和回退均被阻止，重新迁移并验收成功后才解除该状态。无法验证的单个服务会被隔离，不阻止其他服务启动。

共享底座缺失库另由 Android 工具和 root 私有离线副本修复。充电控制与其看门狗也只依赖 Android 工具，不依赖正在维护的 Termux 运行库。

## 本机 CPA 救援

在手机 Termux 中执行：

```sh
su -c /data/adb/router-stack/recover-cpa.sh
```

此恢复入口不需要 Agent、Python 或软件包管理器。它先检查离线底座，再由静态恢复器选择已校验的上一发布（首次迁移使用封存基线），单独恢复 CPA，并核对真实进程和 HTTP 就绪。正在进行的发布持有锁时拒绝抢占；云端账号、额度或上游网络故障不属于版本救援范围。

只检查救援副本、不重启 CPA：

```sh
su -c '/data/local/router-releases/bin/router-release-sandbox --check-rescue-cpa'
```

## 操作入口

```sh
# 准备并检查候选；不切换正在运行的版本
su -c '/data/local/router-releases/bin/router-release check rclone'

# 异步升级、查看进度、回退至 previous
su -c '/data/local/router-releases/bin/router-release upgrade rclone'
su -c '/data/local/router-releases/bin/router-release status rclone'
su -c '/data/local/router-releases/bin/router-release rollback rclone'

# 已封存当前版本后，单独完成 launcher 迁移和实际验收
su -c '/data/local/router-releases/bin/router-release migrate aria2'

# 准备检查及必要的兼容性审批通过后，发布同一个已封存候选
su -c '/data/local/router-releases/bin/router-release promote qbittorrent CANDIDATE_ID'
```

`promote` 的候选必须为该服务已封存的 32 位十六进制发布 ID。它复用同一份已检查文件，仍须通过完整摘要、状态兼容、任务互斥和就绪验证；不能用来绕过门禁，也不会重新下载另一份未经验证的候选。

进入隔离名单不等于已开放通用一键升级；后台只对明确配置安全更新源的服务开放对应操作。定制构建和解释器应用保留专用发布限制。Rclone 有未完成任务、传输或校验时拒绝启停，aria2 也有任务忙碌保护；不会为升级取消任务。发布流程不调用上游订阅刷新，也不改变 Mihomo 中手动选中的节点。

定制 CPA、Keeper、Router Admin 的 `binary` 和 `manifest.json` 放入私有 `~/.stage/service-release-import/<service>/`。清单须有 `sha256`、`customVersion`、40 位 `upstreamCommit` 和 `stateCompatibility: "bidirectional"`，再通过 `router-release import <service>` 准备候选；发生需验证的状态变更时，仍须先完成对应完整运行时指纹的报告审批。Router Admin 候选也遵守这一门禁，不能因其是管理页面而绕过验证。禁止用旧安装脚本覆盖已托管服务。

## 保守清理

手动清理默认是 dry-run，必须显式 `--apply` 才删除。通过固定 broker 使用：

```sh
su -c '/data/local/router-releases/bin/router-release cleanup --dry-run'
su -c '/data/local/router-releases/bin/router-release cleanup --apply'
```

默认额外保留最近 3 个未引用发布，未引用发布至少 30 天、已识别准备 job 至少 14 天才有资格清理；每轮最多 8 项、2 GiB。当前版本、上一版、基线、其他有效版本指针、未完成日志中的 `old`／`new`／`selected`、活动任务、实际进程及所有活动挂载命名空间的引用均被保留。存在未完成恢复的服务及其 job 不清理。

清理与发布共用事务锁，先核对引用和 inode，再隔离到带受保护 sidecar 的清理区，最后使用防软链接攻击的删除方式。无法完整盘点活动命名空间时整轮不删除；异常元数据、未知目录、越界路径或不明隔离区内容均保留。清理只覆盖固定服务的发布目录与已识别 job，不扫描业务数据、控制器备份、迁移备份、私有 `.stage`、事故证据或离线救援包。

无需新增常驻进程：现有 keeper 每小时检查一次是否到期，调用 `cleanup --scheduled`；该入口显式执行受保守策略约束的清理，清理器根据持久结果控制默认 24 小时间隔。结果保存在 `cleanup-status.json`，私有事件日志为 `cleanup.private.jsonl`；策略由 root 保护的 `cleanup-policy.json` 在代码限定的保守范围内配置。

## 安装与验收边界

`install-controller.py` 从固定私有暂存目录 `~/.stage/release-manager-controller/` 读取精确清单，在 root 所有的 `controller-releases/<id>/` 中完整复制并复核摘要后，再原子切换单一 `controller-current` 指针。固定入口只选择一次完整版本，Python 模块、worker、原生准备器和普通辅助程序随后使用同一物理目录，保留 `controller-previous`。首次转换先封存旧组件并持久化安装日志；中断后重跑同一安装器从 root 副本继续，不再读取候选的原始暂存文件。未列入清单的 Browser MCP 辅助程序保持原样。控制器更新不启停业务服务。

`install-integration.py` 安装开机和健康检查钩子，只替换 keeper shell、重启两个健康监控进程，不重启 runsvdir 或整个服务栈。`retire-legacy.py` 在受保护控制器内生成两个固定任务提交助手，避免残留旧暂存升级器被重新安装；它只处理已知旧安装入口，不遍历历史事故目录。已托管环境拒绝重跑原整栈安装器及旧后台部署脚本。

首次迁移先通过 root 内部 `adopt <service>` 封存当前版本，再经固定 `migrate` 入口逐个迁移；每项实际程序、库映射与接口验收通过后才处理下一项，不在迁移时顺便升级上游版本。迁移状态和批准报告是具体设备、具体文件的证据，不能仅凭支持名单、版本号或备份目录存在宣告全部完成。

损坏文件、断电阶段、冷启动状态和 FIFO 演练在隔离临时目录中构造，不删除生产库、不切断手机供电、不为测试中断 KMS。真实整机断电后的恢复尚不能用这些隔离测试代替。最初发热、低电量关机缺少关机前供电电流和温度证据，不能据本次软件恢复改造宣称其硬件根因已确定。
