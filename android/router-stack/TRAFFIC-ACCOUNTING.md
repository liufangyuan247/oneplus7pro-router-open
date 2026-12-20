# 被动设备流量统计

`traffic-sampler.sh` 管理专属计数规则，`traffic-collector.c` 编译的小型常驻程序
每 5 秒通过只读 `getsockopt(IPT_SO_GET_ENTRIES)` 读取 IPv4 内核计数器，原子发布到
`~/router-data/admin/traffic-counters`，管理后端据此计算速率。原生程序检测到新
DHCP / ARP 地址、计数跳转丢失或接口变化时交回脚本补充规则，平稳状态每
5 分钟复核一次规则。持续采样不创建子进程。采样器不读取视频内容，不调用
Mihomo 连接列表，不依赖 conntrack 连接存活时间或 `nf_conntrack_acct`。

统计口径：

- 设备上传：LAN 进入 raw PREROUTING 的源 IP 字节，早于 TPROXY。
- 设备下载：发往 LAN 的 mangle POSTROUTING 目的 IP 字节。
- 路由本机：WAN 进入 INPUT / 离开 OUTPUT 的字节，包含用户空间代理的外层连接。
- WAN / LAN 总量继续使用接口计数器；本机连接与设备统计存在重叠，不可相加。

所有专属链仅以 RETURN 返回原处理流程，不修改放行、丢弃、标记、路由或 NAT。
设备按 IP 分别计数，桥接 AP 自身的 IP 不会汇总保留独立 IP 的下游设备；
NAT 型下游路由器仍只能看到其外部 IP 的汇总。这里统计 IP 层字节，包含头部和
重传，不能与应用有效负载或以太网接口字节要求完全相等。

当前只覆盖经过 LAN 接口的 IPv4。AP 内部二层互传和 IPv6 不包含在设备统计中。
累计值从各内核规则建立或重置时开始，重启管理页后端不会丢失。
计数器重置或 epoch 改变会重建速率基线，采样超过 20 秒未更新时显示不可用。

## 安装

将这些文件放到受控 staging 的 `android/router-stack/`：

- `traffic-sampler.sh`
- `26-router-traffic.sh`
- `install-traffic-sampler.sh`
- `traffic-collector.c`

先以 Termux 用户在 staging 目录编译：

```sh
clang -O2 -Wall -Wextra -Werror -fstack-protector-strong -D_FORTIFY_SOURCE=2 \
  -fPIE -pie traffic-collector.c -o traffic-collector
```

以 root 运行 `ROUTER_STAGE=/你的/staging sh .../install-traffic-sampler.sh`。
安装不会重启网络。首次在线启用只需运行一次
`sh /data/adb/service.d/26-router-traffic.sh`；重启后由 Magisk 启动。
独占锁避免重复的守护或采样进程。网络需要已有 `armed` 状态和
`admin/active-interfaces`，后者由网络管理器提供物理 WAN、LAN、实际 WAN 三个接口。

开机守护与采样脚本只使用 Android 原生工具，并清除继承的 `LD_PRELOAD` /
`LD_LIBRARY_PATH`；不依赖 Termux 的 nohup、flock 或共享运行库。Android toybox
的 flock 只接受描述符，通过标准输入 FD 0 持有锁，避免 mksh 关闭高编号描述符。
采样器失败后守护每 10 秒重试；最后错误保存在 `runtime/traffic-error.log`，
退出时间和状态在 `runtime/traffic-watchdog-status`，均为覆盖写入的有界文件。
这能在 Termux 工具暂不可启动、用户数据尚未解锁或接口尚未恢复时继续等待恢复。
内核计数链在重启后丢失时会重新建立，累计值从新规则开始，停采期间流量无法补回。

代码装在 root 私有目录，发布数据只有 Termux 用户可读。设备地址与实际
采样结果不应提交到公共仓库。需要检查原生读取结果时，可以使用
`traffic-collector probe WAN接口 LAN接口 TermuxUID:TermuxGID --probe`，只输出
当前设备上下行累计值，不覆盖管理页的数据文件。

## 停用

移除专属 Magisk 启动脚本后，按完整命令行确认并停止该采样器及其守护进程。
不需要重启网络管理器或下载服务。残留的 RETURN 计数规则不会改变转发结果；
需要删除时，只移除 `OP7_TRAFFIC_*` 在 raw PREROUTING、mangle
POSTROUTING / INPUT / OUTPUT 的专属跳转，再清空并删除这些专属链。
不要清空任何内置链或 `OP7_FORWARD` / `OP7_TPROXY`。
