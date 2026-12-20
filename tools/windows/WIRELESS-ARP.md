# 无线 ARP 应答异常的单项处理

Broadcom 无线网卡在部分中继环境下可能出现 ARP 应答异常：终端保持关联，但其他设备反复查询其 MAC 得不到应答，邻居缓存失效后通信中断。只有在故障日志支持这一机制时，才单独测试关闭 ARP Offload；不能仅凭普通丢包推断所有无线问题都应使用这一配置。

先只读查看：

```powershell
.\wireless-arp-offload.ps1 -AdapterName WLAN -Action Status
```

管理员 PowerShell 中执行单项变更；该网卡会短暂重连。原值保存在当前用户的 LocalAppData 下，不含密码。失败时尝试恢复操作前的原值；`-WhatIf` 可预览：

```powershell
.\wireless-arp-offload.ps1 -AdapterName WLAN -Action Disable
.\wireless-arp-offload.ps1 -AdapterName WLAN -Action Restore
```

只操作选定网卡的 `*PMARPOffload`，不调整其他省电项、WMM、DHCP、ARP 缓存、防火墙或路由器服务。网卡驱动升级后可以重新查看该项；无需新增周期任务或常驻进程。

验证至少覆盖数轮原故障周期：分别启动原生 `ping.exe` 进程测试网关和目标，核对目标端的 ARP 查询/应答及真实业务操作。共享进程中直接并行调用同步 ICMP API 的探测，在部分环境可能与原生 ping 和终端日志不一致，不能单独作为故障复发或修复成功的判据。一次重连后的短时正常也不足以证明长期稳定。
