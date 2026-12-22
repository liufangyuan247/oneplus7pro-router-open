# 服务 HTTPS 浏览器入口

复用 Caddy 和管理后台已有的本地 CA，给网页服务增加独立 HTTPS 端口。
现有 HTTP、OpenAI 兼容 API、订阅链接和服务监听端口继续保留。关闭 HTTP
须在用户完成客户端切换并明确确认后另行处理。

| 服务 | 新 HTTPS 端口 | 保留的 HTTP 端口 |
| --- | ---: | ---: |
| CPA 管理页 `/management.html` | 18317 | 8317 |
| CPA Usage Keeper | 18320 | 8320 |
| OpenList | 15244 | 5244 |
| qBittorrent | 18080 | 8080 |
| 设备传输站 | 13000 | 3000 |
| AdGuard Home | 13001 | 3001 |
| SearXNG | 18888 | 8888 |
| Rclone 网页 `/#/dashboard` | 15573 | 5573 |
| AriaNg / aria2 RPC | 16880 | 6880 |

管理后台 9443、StudioOS 8443 沿用原有 HTTPS。Mihomo 网页通过管理后台
`/mihomo-dashboard/` 打开。SSH、Samba、Tailscale 和 MCP 不生成网页地址。

## 配置与信任

`web-services.json` 统一定义入口。`render_config.render()` 根据现有私有
Caddyfile、证书主机列表和 CA 目录生成候选配置；输出含原认证信息，必须
放在忽略的私有目录。`web_config()` 生成非敏感的
`~/router-data/admin/service-web.json`，后台启动时读取。

后台保留 `webUrl` 和实际协议端口，另加 `secureWebUrl`。新前端优先打开
后者，缓存的旧前端仍可使用 HTTP。配置缺失时保持原有入口，配置非法时
记录拒绝原因，不阻止后台启动。

每台设备需要信任同一个路由器 CA。只导出 `router-ca.crt` 公共证书，
私钥 `router-ca.key` 必须留在手机上。Caddy 使用此 CA 自动签发和续期；
不自动安装客户端信任、不监听额外的 HTTP 重定向端口。新增域名或 IP
时须重新生成配置并验证对应 SAN，不能关闭证书验证。

HTTPS 和 HTTP 是不同浏览器源，需要在新地址重新登录。Bitwarden 可将
新 HTTPS 地址加入原密码条目；现有密码不变。传输站的本机身份保存在
浏览器源中，切换源可能显示为新设备，旧 HTTP 身份和数据仍保留。

OpenList 的“发送到 aria2”在 HTTPS 页面上应使用同机的
`https://ROUTER_HOST:16880/jsonrpc`，RPC 密钥保持原值。

## 部署与校验

1. 快照当前 Caddyfile、CA 身份、监听端口、服务 PID 和防火墙规则。
   核对每个上游的实际绑定地址；非 loopback 服务通过 `upstream_hosts`
   提供已验证的本机 IP，例如只绑定 LAN 的 SearXNG。
2. 用生产 Caddy 的隔离入口和真实服务 UID 校验候选配置，校验用 XDG
   目录独立于生产。原子替换配置后向已核实的 Caddy PID 发送 SIGUSR1
   热加载；失败恢复原配置并重新验证。
3. 防火墙仅向现有 Tailscale 允许链添加九个 HTTPS 端口的独立规则，
   同时保存到持久脚本。不得运行全链重建；逐行确认原规则完全保留，
   不改动任何 KMS 或 TCP 1688 访问规则。
4. 后台程序仅通过受保护发布器导入、状态往返审批和发布。前端目录
   原子替换，保留旧内容寻址 JS 文件，避免已打开页面无法加载旧 chunk。
5. 从远端验证可信 TLS、页面、未登录 API 拒绝、同源请求和 WebSocket。
   对比原 HTTP、DNS、普通 SSH 新连接和其他服务实际进程。

qBittorrent 必须先通过官方 API 启用反向代理支持，并且仅信任 loopback
代理；否则它的 localhost 免密规则会错误放行 HTTPS 远程用户。代理向其
发送上游 Host，保留外部 Forwarded-Host/Proto，兼容端口检查和 CSRF。
不得关闭认证、Host 检查或 CSRF。须实测伪造 X-Forwarded-For 无法免密。

AriaNg 与 Rclone 复制现有受保护路由体，不能经 loopback 回连旧代理端口，
以免误触发旧路由的本机免密。OpenList 的 RPC CORS 只增加已知 HTTPS
源，保留 HTTP 源和 aria2 密钥校验。反向代理保留流式响应并支持 WebSocket。

```sh
python -m unittest discover -s services/https -v
```
