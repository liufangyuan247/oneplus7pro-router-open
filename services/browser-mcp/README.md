# Browser MCP

在 ARM64 Android 的 Termux 上用 Node.js、Playwright Core 和无头 Chromium 提供浏览器工具。支持标准 MCP stdio 和本地 Unix socket。独立运行只需本目录，默认工具为 `browser_observe`，也可按配置提供多组独立的浏览器工具。无需桌面、系统浏览器账号、调试端口或业务服务。

## 离线渲染

私有 socket 额外注册 `browser_render`。由受信客户端在 `tools/call` 的 `_meta` 提供资源，工具参数只描述交互。无需配置目标站点或为快照开放内网。使用虚拟源 `https://render.invalid`，只匹配资源表中的方法、相对路径（含查询）和请求头子集，未匹配请求直接拒绝。POST 只回放固定响应。会话绑定调用方、初始路径及完整资源表。

- `client/session-scope` 为客户端计算的 64 位十六进制作用域摘要。
- `client/resources` 为最多 256 条记录的数组，每条包含 `path`、`mime`、Base64 编码的 `data`，可选 `method`（GET 或 POST）和 `headers`（小写键）。整个 socket 请求上限 12 MiB。客户端应只提供可交给离线网页的内容。
- `arguments.path` 为初始页面路径。支持通用的视口、帧、步骤、检查、截图和短会话，另有 `ready`、`hide` 等待选择器和 `full_page`。结果中的 `loadedResources` 对应资源表中命中的下标。整页截图对固定大小的 iframe 尝试临时增高视口，嵌套独立滚动区应另行检查。

## 准备手机运行环境

把本目录的源码和锁文件复制到手机的空目录 `~/router-apps/browser-mcp`。需要 Node.js 22+、npm、Python、apt、dpkg-deb 和约 1.2 GiB 预备空间。可使用 `TERMUX_APT_MIRROR` 选择可信的 Termux 镜像根路径。

```sh
cd ~/router-apps/browser-mcp
bash prepare.sh
BROWSER_MCP_ORIGINS=https://example.com bash run.sh --stdio
```

准备脚本使用私有 apt 索引、包缓存和解包目录，不安装或升级全局软件。成功后保留 runtime、node_modules 和 state。最后一条命令等待 MCP 消息，输入结束即退出。客户端按需启动时无需手动常驻。

## 接入 stdio 客户端

桌面客户端可借助已配置密钥和主机指纹的 SSH 别名 `phone` 直接启动手机进程。不要分配终端，保持标准输出只包含 MCP 消息。请将示例来源换成实际信任的网站。

```json
{
  "mcpServers": {
    "browser": {
      "command": "ssh",
      "args": [
        "-T", "-o", "BatchMode=yes", "phone",
        "BROWSER_MCP_ORIGINS=https://example.com bash ~/router-apps/browser-mcp/run.sh --stdio"
      ]
    }
  }
}
```

Windows 客户端若精简了子进程环境，系统 OpenSSH 可能在初始化前退出。给上例的 browser 增加 `"env": {"PROGRAMDATA": "C:\\ProgramData"}`，值使用该电脑实际的 ProgramData 路径。

手机本地客户端使用 `bash` 作 command，args 为 run.sh 的绝对路径和 `--stdio`，在 env 中指定 `BROWSER_MCP_ORIGINS`。省略启动参数时默认使用 stdio。独立进程之间不共享浏览器会话。

## 网页观察

初始化后调用 `tools/list` 查看可用来源和参数。以下是 `tools/call` 的 params。

```json
{
  "name": "browser_observe",
  "arguments": {
    "url": "https://example.com/",
    "viewport": {"width": 390, "height": 844},
    "inspect": "p",
    "keep": true
  }
}
```

返回文本包含标题、正文片段、链接、控件、布局、计算样式、错误和请求拦截情况。默认附带当前视口的 PNG。调整视口不会模拟触屏。返回的 frames 列出子框架。设置 frame 为 iframe 的 CSS 选择器时，本次操作、正文和元素检查都在选定的框架内执行，截图仍覆盖整个视口。要接着观察同一个页面，用返回的 session 替代 url。也可同时传入 session 和新的 url，在同一浏览器会话中访问另一个已授权页面。

```json
{
  "name": "browser_observe",
  "arguments": {
    "session": "<上次返回的会话 ID>",
    "steps": [{"action": "wait", "selector": "p"}, {"action": "scroll", "y": 300}],
    "screenshot": false
  }
}
```

- 每次最多 8 步。click、hover、focus、wait 使用 CSS selector，fill、press、select 使用 selector 和 value，分别填写文本、按键、选择下拉值。check、uncheck 控制复选框。scroll 需要像素数 y 并可选 selector。不要填写敏感内容。
- 每个进程同时只服务一个浏览器会话。默认调用完成即关闭，keep 为 true 时保留 60 秒。续用时也需要 keep 才会再次保留。保护好会话 ID。可选的 `_meta["client/session-scope"]` 在续用时须保持一致。
- 占用时返回 BROWSER_BUSY，会话过期或不匹配时返回 SESSION_UNAVAILABLE。单次调用限时 35 秒，超时或步骤失败后释放浏览器。部分资源不可用时检查 failures、blockedRequests 和 errors。

## 按配置提供浏览器工具

将 `BROWSER_MCP_CONFIG` 设为手机上私有 JSON 文件的绝对路径，权限 0600。每个 profiles 条目生成一个 `browser_<名称>` 工具。名称使用小写英文字母开头，可加数字和下划线。启动时读取配置。修改后重启该服务，并重新核对客户端授权。不要将此变量与下方简易配置同时使用。

```json
{
  "profiles": {
    "public": {"mode": "observe", "publicWeb": true},
    "preview": {
      "mode": "observe",
      "sites": ["http://127.0.0.1:3000", "https://static.example.org"]
    },
    "interact": {
      "mode": "interact",
      "sites": [
        {
          "origin": "https://app.example.org:9443",
          "address": "192.168.1.20",
          "caFile": "/absolute/path/to/ca.crt",
          "forwardHeaders": ["x-csrf-token"]
        },
        "https://static.example.org"
      ],
      "methods": ["GET", "HEAD", "POST", "OPTIONS"],
      "locale": "zh-CN"
    }
  }
}
```

只需保留实际需要的条目。上例出现的地址和证书路径均为示例。

- `browser_public` 可匿名读取任意公网 HTTP 或 HTTPS 网站及其公网资源。解析并固定每次请求的 IPv4 地址，拒绝内网、回环和保留地址。publicWeb 独占一项只读配置，不与指定站点、登录态混用。
- `browser_preview` 仅访问指定来源。sites 中可用完整来源字符串，也可用含 origin 的对象。精确匹配协议、主机及端口，子资源也需放行。可显式指定局域网或本机 IPv4 地址。域名若解析到内网，须用 address 固定实际地址。HTTPS 始终验证证书和目标身份。可通过 caFile 指定该站点信任的公开 CA 证书。证书错误返回 TLS_CERTIFICATE_ERROR。HTTP 无加密保护，只用于明确允许的非敏感站点。
- `browser_interact` 可以改变远端数据。只给受信客户端使用。默认允许 GET、HEAD、POST 和 OPTIONS，需要时可在 methods 中明确加入 PUT、PATCH 或 DELETE。按来源转发浏览器的会话、认证、内容类型和跨域请求头，自定义 x- 请求头通过 forwardHeaders 声明。该模式下 pages 仅限制导航，页面脚本可以向已允许的来源调用指定方法。每个所列来源均须可信。
- 交互配置可添加 `"storageState": "/absolute/path/to/state.json"` 加载已有的 Playwright 登录态，文件权限 0600。浏览器启动时读取，运行时变更仅在当前会话有效。勿在工具参数里提交密码或令牌。工具声明标记交互工具为可能写入，不能通过仅允许只读工具的客户端使用。
- 不同工具不能复用会话。能连接到此进程的客户端可以发现它提供的全部工具。对不同信任级别的客户端，使用独立进程及单独的私有 socket。

## 只读规则与简易配置

不传配置时默认没有可访问的地址。仅需少数公网来源时，可设置 `BROWSER_MCP_ORIGINS`，用逗号分隔完整 HTTP 或 HTTPS 来源。默认 observe 模式仅转发匿名 GET，额外的只读请求需要在 sites 中明确登记。以下是单个站点的配置示例，也可用作旧版单站点配置。

`BROWSER_MCP_SITE` 指向管理员准备的私有 JSON 文件，使用绝对路径，权限 0600。此简易选项只允许一个 HTTPS 回环来源。同时设置 BROWSER_MCP_ORIGINS 时，公网来源归属独立的 browser_public 工具，本机站点归属 browser_observe。

```json
{
  "origin": "https://127.0.0.1:9443",
  "caFile": "/absolute/path/to/ca.crt",
  "pages": ["/dashboard?tab=overview"],
  "assets": ["/styles.css", "/static/"],
  "readPost": [
    {"path": "/query", "accept": "application/json", "json": {"view": "overview"}}
  ]
}
```

- 省略 pages 时放行该来源全部 GET。设置 pages 后，精确匹配可打开的路径和查询字符串。assets 只允许页面加载 GET 子资源，按路径匹配，忽略查询字符串。结尾斜线指定静态目录。仅配置无副作用的资源。
- 默认不放行 POST。readPost 仅限经审查的同源只读请求，路径精确匹配，不带查询字符串。上例同时匹配 Accept 和完整 JSON，转发的正文由配置重建。无正文的请求可改用 `{"path":"/query","headers":{"x-read-view":"overview"}}`，只转发匹配的指定请求头。
- 可选的 `forwardHeaders` 仅用于页面自身获取的必要自定义请求头，填写小写 x- 开头的名称。绝不在规则里放凭据。不会传递 Cookie、Authorization 或客户端指定的任意请求头。
- 回环地址可能具有本机管理权限。管理员必须确认所有放行的请求都只读，核对页面、截图和数据的可见范围。工具声明包含可访问页面和配置摘要。调整规则后需重启并重新核对客户端授权。

## 运行边界

Chromium 在离线模式下渲染，Node 转发已获准的请求。每个会话最多 100 次请求，单次交互请求正文最多 2 MiB，单个响应最多 5 MiB，累计最多 24 MiB。不支持 WebSocket、持续流、Service Worker、多窗口和文件传输。部分使用这些功能的网站可能无法完整加载。

Termux 下部分 Chromium 子进程缺少完整系统沙箱，共用系统账号不能提供强隔离。浏览陌生网站时请使用隔离的设备或系统账号。公网浏览、登录态和本机管理权限应分开部署。页面文字、网址、错误信息、截图和表单都可能含有敏感数据。

## 可选的常驻模式

`bash run.sh --socket` 通过 Unix socket 提供 Streamable HTTP，支持 POST /mcp，要求 Host 为 localhost，不接受 Origin 请求头。默认路径是本目录的 state/browser.sock。可用 `BROWSER_MCP_SOCKET` 设置绝对路径，要求父目录权限 0700。该模式需要 flock，不监听 TCP。

如需注册到已有的 runit 服务目录，首次运行以下命令。安装脚本把当时的来源、socket 和配置文件路径写入独立启动脚本，后续修改需更新该脚本并仅重启 browser-mcp。

```sh
cd ~/router-apps/browser-mcp
export BROWSER_MCP_ORIGINS=https://example.com
python install-service.py
sv status ~/router-stack/services/browser-mcp
```

## 一加路由器上的独立发布

已经由发布控制器接管的实例从 `/data/local/router-releases/browser-mcp/current/run` 启动。运行版本以 `router-release status browser-mcp` 和套接字 `initialize` 的结果为准。原安装目录保留配置、套接字和用于构建的依赖。更新时保留原目录，不再执行首次安装脚本。

1. 在 `~/.stage/service-release-import/browser-mcp/` 放入指定提交的 `server.mjs`、`browser.mjs`、`render.mjs`、`web.mjs`、`policy.mjs`、`package.json`、`package-lock.json`。清单 `manifest.json` 记录 `upstreamCommit` 和 `files` 中各文件的 SHA256。核对新旧配置和状态双向兼容后填写 `stateCompatibility` 为 `bidirectional`。依赖变动需要重新准备独立运行环境。
2. 执行 `su -c '/data/local/router-releases/bin/router-release check browser-mcp'`，通过 status 确认 VERIFIED。控制器在私有目录预检 Node、Chromium、握手和离线渲染。
3. 执行 `su -c '/data/local/router-releases/bin/router-release import browser-mcp'`，等待 SUCCEEDED。检查实际进程、SSH 新连接、管理后台、DNS、MCP 握手和工具目录。回退使用同一入口的 `rollback browser-mcp`。
4. 公网策略摘要需要与原授权匹配。调用方只向受信本机渲染器发送快照，每次发布后分别验证公网工具和快照渲染。
