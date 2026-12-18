# 私有状态往返验证

`validate-state-compatibility.py` 生成限定于具体程序摘要、私有运行库和状态快照的验证报告，不直接写升级批准。它支持 OpenList、qBittorrent、CPA 和 Usage Keeper。

验证顺序为当前程序打开副本、候选打开同一副本、当前程序重新打开副本。每步核对实际进程、普通 UID、零 capabilities、no-new-privs、私有网络/挂载空间/根目录和真实状态打开情况，再检查受保护数据、配置与认证信息。

## 隔离边界

- Android 系统目录只读绑定；工作数据、临时目录、HOME 均在 root 私有随机目录中。生产 HOME、USB 盘和服务套接字不挂入。
- 独立网络只启用 loopback，不能访问生产 CPA、云盘、DNS 代理或外部模型服务。
- 内核支持 PID namespace 时使用独立 procfs。当前手机内核没有此功能，因此只暴露候选自身的只读 proc 目录，并核实其中 root 指向私有 chroot；不暴露其他 PID。关闭继承的非标准文件描述符，并用 seccomp 阻止向宿主其他进程发送非零信号、ptrace 和跨进程内存操作。
- `--self-test-isolation` 只尝试向验证器自己创建的普通用户 sleep 进程发信号，确认被拒绝且宿主测试进程仍存活，不探测或中断真实业务服务。
- 候选和子进程结束后移除自己的私有根目录；报告和日志保留为 root 私有文件。它不是面向恶意管理员的安全边界。

## 状态保护

SQLite 使用只读连接和显式 WAL 读事务，通过 backup API 获取一致副本。完整性检查和原有列的类型化指纹验证数据保留，避免将物理页顺序、索引重建或新增列误判为丢数据。Usage Keeper 有稳定唯一主键的表使用官方 SQLite `sha3_query`，明确选择原始列并按原始主键以 BINARY 排序，完整扫描所有行。没有主键或主键允许重复 NULL 的小表沿用类型化行多集合；保留总行数和加密摘要。原指纹字段名 `sha256` 为报告内部历史名称，实际算法以同一对象的 `method` 为准。

原生工具源自公开仓库中的 `vendor/sqlite/shathree.c`，源码摘要写死在构建器及验证器中。`build-state-hash.py` 仅使用现有 clang 在普通 Termux UID 的私有 staging 目录编译并验证 4096 行微型样本，不安装软件包、共享库或服务。审核后由 root 独立安装到固定 `/data/local/router-releases/tools/state-hash/`，包含 `shathree.so` 与 `attestation.json`；验证器要求发布根及其下目录 root 所有且组/其他人不可写、整条路径无符号链接，并验证 attestation 绑定的官方源码 SHA 与实际二进制 SHA。系统祖先固定检查 `/` 与 `/data/local` 的 root 身份，以及 Android `/data` 的 `system:system` 身份和禁止其他人写；不修改系统目录权限。没有任意 extension 路径参数、运行时下载或宿主工具兜底。每次加载后关闭 extension loading；工具仅加载进离线验证器，生产 Keeper 不加载。私有报告的 `tooling.sqliteStateHash` 保存源码、二进制摘要、方法与固定路径。

OpenList 保护账号、挂载、任务、用户设置值及其他持久表。`version` 属于程序版本信息，设置项的内建可见性 flag 单独记录；要求回到原程序后 flag 还原。连接失败状态和更新时间在无外网副本中会自然变化，因此不用于数据丢失判定。

CPA 复制稳定的认证 JSON，并对 bbolt `kv.db` 使用双元数据页、校验和、事务号稳定检查取得 COW 副本；对逻辑 bucket 内容及序列做指纹，避免把物理页重排误当成认证变化。解析真实的嵌套版或旧版配置，保留密钥和模型路由，改动仅限私有目录/端口和禁用外部插件、日志、面板自动更新。

Usage Keeper 保护历史 usage 数据、价格/价格规则、身份、API key、会话及配额数据。错误日志和可重建的聚合缓存不参与业务数据不变比较。仍须完整验证持久事件数据，超出预算会阻断，不能用抽样代替后直接批准。

qBittorrent 的实际任务只复制元数据并在副本中暂停、禁用自动管理，保存路径指向私有 payload；检查 info hash、pieces、优先级、累计传输计数等字段。当前实际 profile 没有任务，验证器使用一个 4 字节私有合成 torrent 覆盖 resume 往返，整个网络仍隔离；报告明确记录真实任务数和合成用例。

## 报告绑定

报告包含 `source` / `candidate` 的 `version`、主程序 `sha256`、`runtimeFiles`、`runtimeSha256`，以及三步结果、配置/数据指纹、实际隔离证据与限制。

`runtimeFiles` 是发布清单中除主程序外的文件摘要映射；规范 JSON 使用 UTF-8、键排序、无额外空白，得到 `runtimeSha256`。候选位于受保护的 `releases/<id>/bin/` 时复制并验证整个候选运行环境；历史单个程序文件使用当前运行环境，并标记 `borrowed-current-runtime`。这种报告仅能用于具有同一运行库集合的候选，不能批准换了依赖的新包。

控制器应将审核后的证据存入 root 所有的受保护发布目录，校验实际候选的主程序和全部运行库摘要，拒绝未来未知版本、同版本不同内容、过期或不完整的报告。验证器不调用收费模型接口，不证明供应商账号/外部网络/所有业务特性都可用；生产切换仍需现有发布器的实际就绪验证。

## 运行

代码放在手机私有 `~/.stage/state-compatibility-tools/`，CPA 适配器另外需要此目录下的私有 PyYAML 模块；不安装全局依赖。清除调用方的 Termux loader 变量后执行：

```sh
su -c '/system/bin/env -u LD_PRELOAD -u LD_LIBRARY_PATH /data/data/com.termux/files/usr/bin/python /data/data/com.termux/files/home/.stage/state-compatibility-tools/validate-state-compatibility.py --self-test-isolation'
```

再提供固定服务名、已有私有备份或受保护发布中的候选程序，以及真实版本。例如：

```sh
su -c '/system/bin/env -u LD_PRELOAD -u LD_LIBRARY_PATH /data/data/com.termux/files/usr/bin/python /data/data/com.termux/files/home/.stage/state-compatibility-tools/validate-state-compatibility.py openlist --candidate /data/local/router-releases/openlist/releases/0123456789abcdef0123456789abcdef/bin/openlist --version v4.2.10'
```

默认 nice 15、小核、单 Go 执行槽、最低 best-effort I/O，候选 RSS 上限 384 MiB，总预算 480 秒。超过预算或任何检查失败均为 `BLOCKED`，不会停业务服务或自动批准。仅在专门维护窗口可显式提高预算，最大 1800 秒；大库验证不应反复抢占生产资源。
