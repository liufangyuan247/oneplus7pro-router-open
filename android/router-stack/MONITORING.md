# 监控与恢复边界

监控分成进程监管、应用就绪、基础设施保活三层，不能把“进程存在”当成接口正常，也不能把探针运行库失效当成所有应用故障。

- runit 保留应用进程退出后的原有拉起逻辑；不重启整个服务栈。
- `healthd.sh` 使用 Android shell，每分钟检查本地接口；先检查 curl 能否执行。用户停止、暂停和发布维护状态优先，失败计数和五分钟重启冷却均受控。HTTP 401/403 可以代表受保护界面存活，500 不算健康；aria2 的 HTTP 200 还需有效 RPC 结果。
- 下载、同步和共享服务在无法核实任务安全时只记录异常，不由探针强制重启；进程退出仍由 runit 监管。
- `27-router-monitor.sh` 使用 Android 原生工具与受保护的静态发布检查器，每两分钟对固定的 14 个隔离服务做只读就绪检查，检查实际进程、私有运行时及对应接口。其他服务继续保留原自带监管；此清单不意味着所有外围设备都已做端到端检测。
- 应用就绪检查在独立、互斥且有总时限的工作进程中执行，单个接口超时不会阻塞基础设施心跳和恢复循环；该工作进程不继承守护的锁。
- 原生监控与主 keeper 相互保活：keeper 每 30 秒确保监控存在，监控检查 keeper 心跳。失联恢复只定位并重启匹配的监控 shell，不终止其业务子进程。长期运行的子服务不继承 keeper 的锁描述符。
- 流量守护纳入上层检查，采样超过 20 秒未更新会记录告警。healthd、Usage Keeper 看门狗超过三分钟没有心跳时，只重启相应监控本身；恢复有启动宽限和重试冷却，不改变业务服务。
- 公共运行库每五分钟使用既有离线恢复器审计。只允许恢复缺失且通过摘要校验的固定基线文件，不覆盖现存运行库，不使用软件包管理器；发布事务持锁时延后修复。计划中的底座维护可创建 root 私有的 `/data/adb/router-stack/runtime-maintenance` 暂停此自动修复。

`healthd`、Keeper 专属守护均使用 Android shell，避免解释器本身受 Termux ABI 变化影响；尚需调用公共探针时先验证可执行性，失败时阻止业务重启。Mihomo 保留原有数据平面检查，附加工具故障不会直接作为内核故障。

网络 supervisor 的工具路径和超时器也固定为 Android 原生版本，避免在 Termux 缺库时失去检查和回退能力。此项只替换启动脚本，不在部署时重启拨号、网络 manager 或修改防火墙规则。

持久观测位于 `router-data/admin/monitoring/`，每份记录有采样时间。认证接口 `/api/monitoring` 对核心状态和应用状态分别判定 90 秒、300 秒时效；过期结果明确返回 `available:false`。监控事件进入后台已有“系统事件”，也可读取 `/api/system-logs?source=monitor`。原生日志保留两份、每份约 128 KiB，仅状态变化时记录，避免正常巡检刷屏。

测试使用私有假服务验证停止/维护、错误 HTTP/RPC 和坏探针行为。实机恢复演练只操作监控进程，不停止 CPA、下载、同步或共享服务，也不通过删除生产运行库制造故障。整机断电、存储损坏及所有可能的内核挂死不在这些演练的证明范围。

KMS/vlmcsd 不在检查、恢复或服务操作清单中，不探测其协议或修改 TCP 1688 规则。

生产文件对应关系：`20-oneplus-router.device-current.sh`、`27-router-monitor.sh` 分别部署到 Magisk `service.d/20-oneplus-router.sh`、`service.d/27-router-monitor.sh`；`healthd.sh` 部署到 `router-stack/bin/healthd`，其 runit 入口使用 `/system/bin/sh`；`keeper-watchdog.sh` 对应 `services/cpa-usage-keeper-watchdog/run`。Magisk 脚本为 root 私有，runit 脚本保留 Termux UID 和 0700 权限。更新前先备份、验证摘要和 Android shell 语法，再原子替换；只重启相应监控进程，不能重启整个服务栈。已有隔离发布的设备禁止重跑旧 `install-termux.sh`。
