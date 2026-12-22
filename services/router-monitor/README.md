# 常驻路由状态监测器

2026-12-22 的进程及子进程计时显示，`router-network` 的 CPU 大部分消耗在
已经退出的短命命令中，普通进程列表容易漏算。每五秒的 Shell 检查反复启动
`ip`、`iptables`、`pidof`、`tr` 等程序；仅延长部分修复间隔不能消除这些开销。

这里用一个静态 ARM64 Rust 进程接管稳定状态的只读检查。原网络管理器
继续持有管理锁，并作为唯一修复入口，保留 PPPoE、DHCP、DNS、代理模式、
防火墙错误处理和自动恢复。监测器通过 mksh coprocess 与它通信，不新建
业务服务、不修改共享 Termux 运行库，也不处理业务流量。

## 稳定状态不派生进程

- RTNETLINK 监听网卡、地址、路由、策略规则及队列变化；inotify 监听配置变更。
- 在进程内读取 sysfs、固定 pidfile、`/proc/PID/stat`、UID 和 executable。
  使用 PID＋启动时间＋程序身份，拒绝僵尸和 PID 复用，避免 `/proc/cmdline`
  在进程退出时卡住的问题。Mihomo 使用真实 root core 的 pidfile。
- 通过 netlink dump 读取受管地址、路由和规则，通过 legacy xtables 的
  **GET_INFO / GET_ENTRIES** 读取受管链。不调用修改防火墙的 setsockopt 选项，也不
  执行 `ip`、`iptables` 或任何其他程序。
- 不把流量计数、路由缓存时间、无关 Android 路由表或 `OP7_SECURITY`
  当作需要修复的配置。KMS 及 TCP 1688 不在监测器的管理范围内。
- 事件合并后最多每秒读取一次；每五秒保留一次完整只读检查。正常状态
  相同就不唤醒 Shell。每五分钟执行原有完整安全巡检，kernel PPPoE
  首次试运行阶段继续保留五秒检查，以维持原来的证明和回退时限。

进入等待前独立检查 LAN/光猫地址、table 100 路由、双栈默认路由、策略
入口、存活进程及防火墙 hook。不能把“刚好读到的坏状态”当成健康基线。
发现变化会直接请求完整修复，不必积累六次旧轮询。

进程设置 no-new-privs，并通过 seccomp **禁止 clone/fork/vfork、clone3、
execve 和 execveat**，同时禁止 unshare/setns。未来代码意外加入派生进程也会被内核拒绝；这是
运行时约束，不只是一项编码约定。程序保持单线程。

## 故障与回退

协议为 `READY 1` → `ARM` → `ARMED 1`，随后发送心跳或 `EVENT <固定原因>`。
心跳间隔两秒，父管理器最多等待七秒。二进制缺失、协议错误、读状态失败、
进程退出或停止响应时，管理器执行完整修复检查并恢复原安全轮询，60 秒
后再试监测器。不会为重启监测器而重启 PPPoE 或其他服务。

父进程退出或协议管道关闭时监测器自行退出。父管理器清理时只操作已核实
身份的自有监测子进程。`runtime/native-monitor.json` 每 30 秒记录 PID、
检查/事件/通知次数及 armed 状态；它不保存密码、订阅或请求内容。

部署使用 root 所有的独立版本目录：

```text
/data/adb/router-network/native/releases/<sha256前32位>/router-monitor
/data/adb/router-network/native/current -> releases/<版本>
```

先验证来源和完整 SHA256、静态 ELF、手机上真实环境的 `probe`、旁路测试
及离线状态故障用例。再通过现有网络管理器的安全候选、确认和
回退流程切换。原管理脚本、版本摘要及本机 Android 恢复脚本须离线保留。
普通应用发布控制器和 CPA 救援入口不随此变更更新。

## 构建与验证

```sh
cargo test --locked
rustup target add aarch64-unknown-linux-musl
# 使用工具链中的 rust-lld；无需手机上的编译器、NDK 或新共享库。
CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=rust-lld \
  cargo build --locked --release --target aarch64-unknown-linux-musl
```

Windows 交叉编译时可将上述 linker 指向
`$(rustc --print sysroot)/lib/rustlib/x86_64-pc-windows-msvc/bin/rust-lld.exe`。
产物是静态 Linux ARM64 ELF，运行依赖仅为 Android 内核和系统路径。

手机上只读预检：

```sh
router-monitor self-test-fork-denial
router-monitor probe
```

`test_monitor_android.py` 覆盖稳定状态无修复/无子进程/CPU 预算、PID 身份、
配置变化、管道退出，以及监测器被杀死或停止响应后的 Shell 降级。
生产手机禁止创建测试网络命名空间、虚拟网卡或破坏规则。命名空间仍共享
厂商内核和设备通知，不等同于独立测试机。地址/路由/规则缺失等场景通过
内存中的离线状态样本验证；真实故障注入仅可在专用测试机运行，测试入口
拒绝在 Android 手机上执行。额外保留已有 polling、reconcile 和回退测试。

验收必须核对真实 SSH 新连接、DNS、管理后台、CPA HTTP/HTTPS、PPP/DHCP
及其他服务 PID，逐行确认原防火墙规则未改。性能对比包含管理器自身及
已退出子进程的累计 CPU，不能只比较当时存活的进程名。USB 中断与实际
转发仍会随流量消耗 CPU，不承诺固定的整机温度或固定总占用。
