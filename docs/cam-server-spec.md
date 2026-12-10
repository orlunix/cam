# CAM Server Spec

更新：2026-11-28。范围：当前 CAM Server 的职责、连接、路由、LSF 接入、
生命周期、兼容和故障处理。本文是 Server 当前行为与验收要求的入口；
协议帧和 Client forwarding 的细节继续由文末链接定义。

## 1. 实现基线与边界

已发布的 regular CAM TUI 0.1.17 包含 Server 0.1.14、Python camc/SDK
1.2.228。这是发布包基线，不表示所有 Node 的运行进程已经更新。

2026-11-20 的独立 Server 修复版本为 0.1.15，保留该基线的 Python
camc/SDK 1.2.228。下文统一连接解析的 Python 改动随后随独立的 camc/SDK
1.2.229 发布；不能用 Server 的版本代替 CLI 的版本。

随后 0.1.16 修复历史误占活动容量，0.1.17 修复热路径历史扫描；配套 Client
修复 SSH 初始握手期限。0.1.18 / camc SDK 1.2.230 修复错误回复关联和单条
坏消息阻断整轮投递。版本是否已部署以逐机运行哈希和验收记录为准，不能仅由
本文或工作树版本推断。已发生错误的强制回归见 §12.1。

2026-11-28 开发版将 TCP/mTLS listener 并入 Rust Server，显式启用时可从
旧 Python 桥接迁移，保留证书、端口和 Node 身份；尚未发布或替换生产服务。
管理器、失败回滚和兼容性边界见 [生命周期规范](cam-server-lifecycle-spec.md)。

1.2.231 进一步修复同节点 agent 连续回复时的身份对调：回复使用经过校验的
调用 agent 身份，不能由节点上下文最近一次 incoming/outgoing 猜测角色。
这是 CLI/SDK 修复；配套原生 Server 仍为同一份 0.1.18 二进制。

- Server、TUI 和 Client daemon 使用 Rust；Server 发布为匹配 CPU 的
  Linux musl 静态程序，不依赖目标机器的系统 glibc。
- 当前正式 agent 后端仍使用 Python camc SDK，需要 Python 3.6+、tmux
  和对应工具。Server 静态链接不代表工具本身也没有运行环境要求。
- TUI 包携带 Server、camc 和 SDK，用户不必预先逐项安装。TUI 尚未完全
  脱离 camc 的业务实现；Rust camc 迁移候选不能隐式替换正式 Python 后端。
- 本文要求兼容已有本机 camc。文档更新不引入新服务、命令或自动部署任务。

## 2. 角色和职责

| 组件 | 职责 | 生命周期与状态归属 |
| --- | --- | --- |
| CAM Server | 本机 API、认证授权、路由、持久消息和结果、受授权的终端入口 | 每台机器、每个用户一个生产实例 |
| CAM Client：TUI / Desktop / Mobile | 用户交互、Node 连接、缓存和 forwarding | 可以多个 Client 同时连接同一组 Server |
| cam-clientd | TUI 的后台连接、同步、调度和 forwarding | 属于 Client；不是第二个 Server 或 agent monitor |
| camc CLI | 本机 standalone 操作，以及向 Server 提交受支持的远端请求 | 不要求 TUI 窗口存在 |
| camc SDK worker | 在目标 Node 执行现有 agent 管理函数 | Server 管理的私有 stdio 子进程；不监听端口 |
| tmux / tool / monitor | 持有会话、执行工具、记录当前 agent 状态 | 独立于 Server 与 Client 的连接生命周期 |

Server 通过 SDK 调用现有业务函数，不拼接或执行 `camc <业务命令>` 来派发
请求。业务函数自身的 launch worker、monitor 和工具子进程沿用既有实现。
Server 不 SSH 到另一台机器执行业务；跨 Node 投递经 Client forwarding。
现有 Desktop/Mobile 的 legacy SSH/camc 路径可以并存，不能声称所有平台均已
完全迁移到 Server API。

长期逐项迁移 registry、runtime 和管理能力到 Server/共享库。迁移前不新增
第二份权威 agent registry，也不因新接口存在就删除 camc 的恢复路径。

## 3. 身份与位置

| 名称 | 含义 |
| --- | --- |
| Node ID | 管理 Node 的持久内部身份；重启、更新和改显示名称均保留 |
| Node 名称 / alias | 用户输入和显示的短名称；映射到唯一 Node ID |
| tmux owner host | 注册并持有 agent tmux 的机器，也是该 agent 的管理入口 |
| tool execution host | 工具实际执行的机器；使用 launcher 时可能是另一台 LSF 主机 |
| agent ID | owner Node 内的 agent 身份；跨 Node 使用 `Node:agent_id` |
| launch ID | 一次启动的代次，用于拒绝旧进程或旧身份上下文 |
| Client ID / session ID | 已授权 Client 与本次连接代次，用于路由及终端所有权 |

不能根据工具 shell 的 `hostname` 或缺少 `TMUX`，将远端工具重新登记为本机
agent。共享 HOME 也不表示不同机器可以共用一个 Unix socket 或运行数据库。

## 4. 连接模型

### 4.1 三种使用场景

三种场景共用 Server 身份、业务协议、权限、消息 ID 和结果处理，不各自实现
一套 agent 通信。下面按部署位置分类；实际选择依据是明确的入口配置和
可达性，不根据 IP 前缀、广播、DNS 扫描或猜测网络掩码自动选路。

| 场景 | 路径 | 条件 |
| --- | --- | --- |
| 完全本机，不同 agent | 本机 camc → Unix socket → 本机 Server → 目标 agent | 同机同用户；不需要 forwarding Client |
| 同一局域网，不同机器/Server | 机器 A 的 camc → TCP/mTLS → 入口 Server B → B 上的 agent | A 能直达 B 的保存端口，且有 B 的有效客户端证书和固定 Node ID |
| 不同局域网，Server 之间不能直连 | camc → 入口 Server A → 授权 Client forwarding → Server B → 目标 agent | 至少一个 Client 能分别连接 A、B；不要求 A 能主动连接 B |

第二种也适用于可直达的其它网络，LSF tool 回连 tmux owner 是其典型用例。
第三种的 Client 可以是 TUI 的后台 clientd、Desktop 或 Mobile；它使用已有
的连接转发，不要求 TUI 窗口打开，也不要求把 Server 的私有端口开放到公网。
SSH 是 Client 接入远端 Server 的一种底层传输，不另算第四种业务通信方式。

TCP 服务使用带双向 TLS 的 CAM JSON Lines 协议，**不是 HTTP 或广播**。
`0.0.0.0` 只表示 Server 监听本机所有 IPv4 网卡；客户端使用具体主机名和
端口，仍须认证、校验 Server Node ID，并受已有操作授权约束。

### 4.2 统一入口与组合

```text
本机 camc ── Unix socket ────────────┐
                                    v
LSF tool 内的 camc ── mTLS/TCP ──> Server A ──> 本机 SDK ──> tmux/tool
                                    │
                           授权 Client C1 或 C2
                                    │
                                    v
                                 Server B ──> 本机 SDK ──> tmux/tool

TUI 窗口 ── 本地 IPC ── cam-clientd ── 连接各 Node 的 Server
```

入口连接和目标路由是两步，可以组合为
`LSF camc → TCP/mTLS → Server A → Client forwarding → Server B`。
camc 负责选定、认证入口 Server；Server 负责解析目标和选择 forwarding
路径。不新增 Server 主动拨号到其它 Server 的独立路由框架。

- Server 的本机入口是 owner-only Unix stream socket。
- Client 可以通过本机 socket 或 SSH stdio transport 连接 Server；认证后
  只通告自己直连、已就绪、获准转发的 Node。
- 一个 Server 可以有多个 Client 路径。关闭一个窗口不能删除其它 Client 的
  路径；关闭 TUI 不应停止独立 Client daemon、Server 或 agent。
- 跨 Node 需要至少一个同时连接两端并获准 forwarding 的 Client。仅启动
  两个 Server 不会自动建立 Server 间连接。Client daemon 可无界面运行。
- 首版不做递归中继：`Server A → Client → Server B`；B 不再作为中间 Router
  把同一业务消息继续转给第三个 Server。

终端 attach/control 与业务消息有独立逻辑帧，不以终端输出作为 forwarding
通道。具体 pane、尺寸、鼠标和复制行为见 TUI terminal spec。

### 4.3 camc 内统一解析连接上下文

所有 Python camc Server 调用通过 `resolve_server_endpoint` 选择同一个入口；
旧的 `cam_server_socket` 名字保留为兼容入口。解析只读取本地私有元数据，
不启动服务、不运行 SSH/LSF 子进程、不扫描网络。

顺序如下：

1. 显式 `CAMC_SERVER_CONNECTION`：使用指定的私有 Server profile。
2. 显式 `CAM_SERVER_SOCKET`：使用指定的本机 socket。
3. 有效的 agent/owner/launch 或 owner mailbox 身份：校验当前 registry，
   恢复对应 owner profile；不能把工作机器误当成 tmux owner。
4. 当前机器保存的本机 endpoint；没有时保留 standalone 本机行为。

profile 包含入口 Node ID、owner host、socket、TCP 端口和凭据文件引用；
agent ID/launch ID 用于发送者及启动代次校验。launcher 提供已有的 profile
引用和身份标识，连接选择、恢复及错误处理在 camc 内完成，agent 不手选传输。

选择 profile 后先判定 owner 是否本机：

- owner 是本机：优先 Unix socket；仅在缺失/拒绝连接时可切到同一 owner 的 TCP。
- owner 是其它机器：直接使用该 owner 的 TCP/mTLS；绝不尝试执行机器上
  恰好同路径的 Unix socket。共享 HOME 不改变这个规则。
- 认证/Node ID 错误明确失败；请求提交后不得换传输、换 Server 或旧 bridge
  重做操作，避免重复发送或重复 run/reboot。

camc `node add/list/sync` 和 cam-tui Nodes 使用同一份
`~/.config/cam-client/<hostname>.json`、同一个 clientd 和相同 Node ID。
TUI 负责交互，clientd 负责维持连接和 forwarding；camc 负责 CLI 的入口
上下文与参数。TUI 的 Client 授权和 camc 的 mTLS 证书按角色分开保管，
不把不同角色的凭据合并或复制成第二套 Node 表。

这里的 Bridge 专指 Server–Client–Server forwarding。历史 `camb` 文件
mailbox/monitor 兼容入口不是第三种方式的新实现，也不是失败后的自动重发路径。
旧 mailbox 的命令分派顺序保持兼容：只有显式或恢复得到的
`CAMC_SERVER_CONNECTION` 才让相应 send/reply/wait 走现代 Server 路径；
单独设置 `CAM_SERVER_SOCKET` 不改变旧 mailbox 适配器的既有优先级。
完全没有身份标识的旧工具会话需要一次明确绑定或通过新版 launcher 恢复；
不能仅凭 `LSB_JOBID`、当前 hostname 或共享目录猜测它属于哪个 agent。

## 5. 启动与 Node 管理

Server 可以由 camc、TUI 的 Add/Sync Node 或独立安装器启动，均应复用同一
服务和配置。TUI 的部署逻辑不要求先 shell 调用 `camc server`。

```sh
camc server                       # 默认 start；健康实例直接复用
camc server status --json
camc server start --bundle /release/cam-server.bundle
camc server update --bundle /release/cam-server.bundle
camc server restart
camc server stop

camc node add HOST --name SHORT    # 添加、准备服务并连接
camc node sync SHORT              # 同步指定 Node 的软件及 agent 元数据
camc node list
```

首次部署需要匹配 CPU 的 bundle 和 manifest。`camc node` 需要配套的
Client daemon，但不需要 TUI 窗口。Host 是连接配置；Port、Username、SSH key
使用保存的值或正常 OpenSSH 默认值。密码、key 口令和主机信任由 OpenSSH
处理，不能关闭主机密钥验证或在 CAM 配置中保存登录秘密。

Add/Sync 检查软件、准备服务、建立连接并刷新缓存；后台断线重连只恢复连接，
不因每次掉线反复安装。普通 `camc run/list/version` 不自动启动 Server。
服务不依附 agent pane，不创建服务用 tmux 窗口，不安装 cron/systemd 自启动。

## 6. LSF 工具到 owner Server

### 6.1 Launcher 提供的上下文

对 qsub、battach、SSH 等远端工具启动，launcher 保留 owner 身份，并在工具
环境中注入 `CAMC_SERVER_CONNECTION=<私有连接文件>`。agent 的只读身份使用
`CAMC_AGENT_ID`、`CAMC_AGENT_ADDRESS` 和 `CAMC_AGENT_LAUNCH_ID`。
连接信息指向 tmux owner，不能改成工具落点主机。

本机 direct、已验证的 self allocation 和 auto 的本机 fallback 不继承远端
连接变量；已有本机行为保持。launcher 是否远端执行与 LSF job 是否存在是
不同判断，不能只凭 `LSB_JOBID` 选择管理 Server。

### 6.2 透明连接选择

```text
远端工具执行普通 camc 命令
  → 读取 launcher 的 owner 连接配置
  → owner 是本机：优先 Unix socket，校验 Node 身份
  → owner 在另一台机器：直接使用该 owner 的 mTLS/TCP
  → 本机 owner socket 缺失或拒绝连接：可使用同一 owner 的 mTLS/TCP
  → owner Server 执行本机操作，或经 Client 路由到目标 Node
```

Unix socket 文件放进共享目录不能使 AF_UNIX 跨机器通信。实际跨机器使用
TCP/TLS；不需要从 LSF SSH 回 owner，也不依赖 LSF 的 lsrun/RES 服务。

TCP listener 由 `camc server` 管理，默认绑定 `0.0.0.0` 的保存高位端口：

```sh
camc server start --tcp
camc server start --tcp --tcp-port 34567
camc server start --no-tcp         # 保留 Unix Server
```

配置在 `~/.cam/server/tcp-<owner-hostname>/`，包含 host、port、Node ID、
socket 和 TLS 文件路径。文件路径不等于嵌入密钥；目录 0700、文件 0600。
Server 和 client 证书双向验证，Server 证书还须匹配 hostname。TCP 入口仅
接受 camc hello；不因此开放任意 Client、任意 shell 或不受授权的 terminal API。

当前部署需要同用户共享 HOME 可读取这些私有文件，且网络放通指定端口。
无共享文件时须显式配置凭据；只有 hostname/port 不足以连接。

### 6.3 旧 session 与失败边界

camc 1.2.228 可从已有 agent ID/address/launch ID 或 owner mailbox 身份恢复
连接配置，必须与当前同用户 registry 匹配。已有 launch ID 必须匹配；旧的
ID/address-only 上下文只恢复传输，不生成假的 launch ID。恢复只影响当前
camc 子进程，不改写运行中工具的环境。

没有有效 CAM 身份的普通 terminal 不扫描或猜测 owner。错误 Node、过期身份、
不安全配置和 TLS 错误明确失败。只允许在提交前因 Unix socket 缺失/拒绝连接
切到 TCP；提交后不再切换传输重做业务。

## 7. 定位、发现和路由

1. 正常本机 camc 优先使用本机目标。显式 `Node:ID/name` 固定目标 Node；
   本机同名 agent 不能截获它。
2. 启用远端 launcher 上下文后，“本机管理范围”是已认证的 owner Node。
   owner-local 名称和不带 `--node` 的 run 交 owner 处理。
3. 提交前将名称解析为唯一 Node/agent ID。歧义返回候选，不广播执行。
   Client 的 `(node,name,id,status)` 表仅是缓存；目标 Server 校验实际身份。
4. `camc list` 默认仅本机，LSF 上为 owner；`list --all` 才发现授权远端。
   discovery/resolve 是只读控制帧，不增加一个可广播的业务 `agent.list`。
5. Client 发送带 session、递增 seq 和 TTL 的完整可达快照。旧连接或旧 seq
   不能覆盖新连接；断开或租约过期的路径立即失效。
6. Server 从未过期、就绪且获准到目标的 Client 中选路。当前按 Client ID
   稳定排序，重试时优先其它路径；不是按平台、延迟或 agent 状态选路。
7. Client 检查帧、来源、目标和授权，转发原始业务信封，不改 ID、正文、参数
   或目标。连接可并发承载多个请求，不独占到业务回复。

请求、回复、投递回执和操作结果都是独立寻址消息。回复的逻辑目标回到来源
Node/agent；物理 Client 或连接可以不同。Client 不维护业务会话的回程数据库；
Server 持久保存关联和结果。Client 自身的管理 RPC 可以有短期等待表。

## 8. 操作、响应与状态

跨 Node 业务白名单：

| CLI | 操作 | 目标 |
| --- | --- | --- |
| msg send | message.send | 具体 agent |
| send / capture / key / status | agent.send / agent.capture / agent.key / agent.status | 具体 agent |
| run --node | agent.run | 指定 Node，来源预分配一次新 agent ID |
| stop / kill / reboot / rm | agent.stop / agent.kill / agent.reboot / agent.remove | 具体 agent |

不提供通用远端 CLI/shell 执行、通配符或广播业务。dead agent 仍可作为
status、reboot、rm 等操作的目标，不能因缓存状态 dead 而隐藏它。

业务帧使用 UTF-8 JSON Lines、协议 version 1，单帧最多 4 MiB。
`message_id` 是不透明关联键；请求重试保持原 ID 和内容。展示短 ID 是 CLI
策略，不能截断 wire ID 或 SQLite 主键。历史短/长 ID 均需兼容。

结果含 `reply_to`、独立结果 ID 和 `stdout/stderr/exit_code/status`；调用方
校验来源 Node/agent 和关联后原样返回输出及退出码。`status` 为
`ok/error/unknown`，`pending` 可用于中间结果。投递成功不是 agent 的业务回复；
`msg wait` 查询已有结果，不重新发原任务。

稳定 thread ID 必须关联到业务 `message.send`，不能被 `operation.result`
或 `operation.delivery` 覆盖。用户没有 agent 身份时，同一 agent 对其连续
回复均关联原业务消息，不能产生“对操作结果的结果”。旧版已写坏的 thread
alias 只允许沿私有上下文中 `kind=reply` 的 `reply_to` 恢复原业务消息，
最多 16 层并检测环；仅在原业务上下文仍保存时恢复。旧版已覆盖原记录、缺失、
回执、无效或跨 Node 上下文明确失败，不伪造关联或发布消息。
单条结果仍保留自己的上下文，不能靠丢弃结果记录修复 alias。

一个 Node 可以同时持有同一线程的两个 agent。调用者有有效的 launch/tmux
身份时，回复的 source 必须是该 agent，target 为线程中的对方；节点上下文
最近一次方向可能属于另一个 agent，不能改变发送者。连续追加回复仍关联对方
的上一条请求，不能把自己上一条回复误作待答请求。只有自己发出、尚无对方回复
的业务消息时，跟进作为同 thread 的新消息发送，wire 不伪造 `reply_to`；
CLI `REPLIED_TO` 此时表示逻辑上跟进的消息。明确的过期 launch 身份或不属于
当前 agent 的线程应失败且零发布，不能悄悄退化为另一个发送者。

受授权 Client 的 `agents.snapshot`、`terminal.*`、`agent.operation`、
`loop.deliver`、`node.*` 等管理 API 通过能力协商开放，不能默认发给旧 Server。
snapshot 复用当前后端状态，Client 缓存不是权威；状态/monitor 迁移另行验收。

## 9. 持久性、容量与失败处理

- Server 在确认接受前写 SQLite WAL。消息按 `(source,id,direction)` 保存；
  执行适配层按来源 Node/ID/内容摘要去重。重复消息复用结果，同 ID 改内容
  拒绝为 `MESSAGE_CONFLICT`。
- 期限到达后未开始的工作不再执行；不能把 deadline 当成强杀已开始的副作用。
  执行期间崩溃恢复为 unknown，不能盲目重新执行。
- 队列槽和接收字节预算都只统计 `queued/sent/executing`。
  `done/received/expired/rejected` 历史及结果查询缓存不占活动队列预算；去重记录、
  完整消息和结果仍保留至消息期限后七天，按原有维护流程清理。
- 活动查询和到期检查必须使用索引，不随保留历史反复扫描大 payload。
  历史清理以单调时钟节流，最多每 60 秒执行一次；待处理消息的到期检查
  仍在每轮执行，不能因降低历史清理频率而执行已过期的请求。
- 默认：10,000 个活动消息槽、64 MiB 活动 payload 预算、16 MiB 连接缓冲、
  每连接 32 个发送帧、32 个连接、最多 8 个并发执行操作。完成已接收工作的
  回执/结果有有界额外预算；不能无限扩容。
- 没有路径或慢连接导致排队/背压，Server 在期限内以同 ID 重试可用路径。
  `route_ttl_seconds` 是路由租约期限，不是消息期限。
  Client 连接本地 Unix socket 的握手期限为 5 秒；命令 transport（包括 SSH）
  的握手期限为 30 秒，包含远端认证和登录 shell 启动。健康连接立即继续，
  失败仍有界重连；此期限不改变消息的 deadline 或已连接通道的心跳规则。
- `QUEUE_FULL` 明确表示本次未接收；CLI 不自动改走 legacy 再发。
  超时、断线和未知结果不能解释成未执行。需要重试时先查原 ID；不得静默
  生成新 ID 重做 run、send、reboot 等副作用。
- 本机目标的回复在 publish 确认接受前先校验关联；来源 Node/agent 必须与
  原请求目标匹配，不能为“让消息通过”而放松关联验证。
- 处理已经持久化的本机出站消息时逐条隔离错误。永久协议错误标为
  `rejected/LOCAL_MESSAGE_REJECTED` 并保留审计，继续处理其它消息；不能让
  一条旧版坏回复令整轮 pump 返回，从而堵住无关 agent 的请求直到超时。
  `QUEUE_FULL`、暂时存储或接收失败仍按原 ID 进入有限重试，不能误标永久拒绝。
  rejected 记录不占活动预算，按同一历史期限回收，不永久堆积。
- 历史按期限独立回收，不能通过删除去重状态或无声丢弃未送达消息来恢复。
  活动队列始终有条数和字节背压；64 MiB 不表示 SQLite 文件的大小上限，
  七天内历史的磁盘需求取决于流量。状态分别报告 `active_messages`、
  `active_bytes/max_bytes`、`retained_bytes` 和 `history_retention_seconds`，
  避免把历史占用误报为待处理队列已满。

历史数量超过 10,000 或历史 payload 超过 64 MiB，活动队列未满时，新请求
仍必须能够接受；历史结果查询、同 ID 去重和冲突检查必须保留。
该规则须用实际发布二进制验收，避免源码已修但发布包重新带入旧逻辑。
另用大量保留历史和少量新消息验收有界逻辑读取量，防止空队列仍因反复
扫描历史而拖延投递回执、心跳和路由刷新。

## 10. 服务生命周期与更新

start 幂等复用健康实例；stop/restart/update 必须校验 UID、配置、可执行身份
和进程 start time。同一主机/用户的第二个生产实例明确拒绝，不能换 config
绕过单实例锁。停止 Server 会断开管理连接，不停止 tmux、tool 或 monitor。
受管理 TCP listener 随 Server 生命周期退出，start/update 修复失效 listener。

2026-11-28 用户确认的下一步目标是将 Unix/TCP/mTLS 接入收敛到同一个
CAM Server 进程，由同一管理入口启动、停止、恢复。当前独立 Python TCP
桥接尚未合并。主机侧核心角色为 Server、Cron 和独立可交互 SDK Advisor；
不为每一种传输增加新 daemon。完整恢复与验收契约见
[稳定性与恢复目标](cam-server-lifecycle-spec.md#稳定性与恢复目标2026-11-28)。

更新须：

1. 分别比较发布包、磁盘入口、实际运行 Server、camc CLI 和 SDK 的版本。
   不能只看 symlink，或用协议 version 1 代替软件版本。
2. 校验 CPU、长度、SHA-256、归档路径和版本；保留相同/更新组件。不认识的
   已有版本应报错，不能当作缺失。旧 Client 的独立安装器须单独验证这一规则。
3. 在私有版本目录准备并验证，再原子切换入口，不覆盖正在运行的文件。
   共享 HOME 中的安装写入需共用 Home 级锁；运行数据仍按主机隔离。
4. 保留 Node ID、alias、peers/grants、配置和数据库。SDK 更新可要求重启
   Server，单独更新 CLI 不应要求重启。只更新文件不代表运行进程已更新。
5. 需重启时保留旧 executable/配置；失败执行回滚并明确报告失败。
   不修改已有 agent 或自动重启其工具，不能声称连接无中断。
6. 涉及队列故障恢复时，先做一致 SQLite 备份，并核验原消息身份、tmux 和
   monitor 进程保持。重启同一个有缺陷的计数实现不能作为容量修复。

包的 `camc_engine` 明确选择正式 Python 或已验收的原生后端，不能仅凭 Server
版本决定迁移。发布 TUI 不等于立即更新所有在线 Server；Add/Sync 或显式
Server update 才对目标部署。没有周期性重装任务。

## 11. 数据、安全与可观测性

```text
~/.config/cam-server/<hostname>.json         # Node、backend、授权与本机 runtime
~/.cam/server/releases/<target>/v<version>-<digest>/
~/.cam/server/current-<hostname>
~/.cam/server/service-<hostname>.json
~/.cam/server/endpoint-<hostname>.json        # 本机发现信息
~/.cam/server/tcp-<hostname>/                # 私有 TLS 配置和凭据
~/.cam/server/logs/<hostname>.log
<节点本地 runtime>/server.sock
<节点本地 runtime>/router.db
<节点本地 runtime>/operations.db
```

普通本机 socket 发现也可由 `CAM_SERVER_SOCKET` 明确配置。路径由实际用户、
hostname 和配置推导，不能硬编码发布者账号、个人 Node 或固定 LSF 落点。
用户配置、数据库和密钥不得放入 release bundle。个人目录/文件保持私有；
面向其它用户的共享 release 显式设置目录/程序 0755、普通公共数据 0644，
并以非发布账号测试实际访问。

`camc server status --json` 返回服务、运行版本、PID、socket 和 TCP/TLS 状态。
`cam-server status --config FILE` 或 `--socket PATH` 返回 Node、epoch、Client、
路由和按状态汇总的 storage；两者不是同一份输出。status 不创建服务。
目前原生 status 不包含完整 byte/oldest/per-target 指标，需要受控只读 SQLite
聚合诊断，不能承诺 UI 已能显示这些数据。

默认日志只记连接、错误、ID 和耗时等必要元数据，不记录正文、完整环境或
凭据。TLS 证书当前一年有效，状态暴露过期时间，自动轮换尚未实现。监听
`0.0.0.0` 不改变认证要求，也不能绕过工具权限或网络访问策略。

## 12. 验收与实现限制

| 场景 | 必须验证的结果 |
| --- | --- |
| 本机不同 agent，共用 Unix 入口 | 无 forwarding Client 时仍可运行、读取各自终端，返回结果对应正确 agent |
| 可直达的不同机器/Server | 通过指定入口的 mTLS/TCP 执行，校验 Node；执行机上的同路径 socket/文件不能截获连接 |
| 不同局域网，经 Client forwarding | 两个 Server 不配置彼此地址；Client 分别连接两端，目标输出、错误和退出码按原关联返回 |
| TCP 入口与 forwarding 组合 | camc 经 TCP 到 A，再由 Client 到 B；不要求 camc 直连 B，也不增加 Server 间主动连接 |
| 普通本机 camc、无 Server | 原有本机流程仍可用，不误启动远端 |
| start / Add / Sync / update | 单实例、幂等、独立版本比较、真实运行版本、失败回滚 |
| 两 Node、两个 Client | 并发双向投递，掉一条路径后其它路径可用，结果保持关联 |
| 歧义、无路由、过期权限 | 失败明确，不广播或换目标执行 |
| 重复、冲突、崩溃和超时 | 去重结果保存、冲突拒绝、未知副作用不盲目重做 |
| 历史超过槽上限、活动为零 | 新请求成功；历史与去重结果仍在 |
| 真正活动队列满、期限到达、字节满 | 正确拒绝/过期；不执行过期未启动任务 |
| qsub / battach / SSH 远端 launcher | 身份和 owner 连接一致，在工具实际环境中验证通信 |
| direct / self / local fallback | 清除远端上下文，保留本机行为 |
| LSF 无 owner Unix socket | 真实 mTLS/TCP 回连 owner，并完成跨 Node 请求/响应 |
| 不同 Linux / 用户 / 私有 HOME | 匹配 CPU，Python 3.6，凭据隔离，共享包非发布者可用 |
| 更新前后会话 | Node/数据库保留，原 tmux、tool、monitor 不被重启 |

2026-11-17 的针对性验证：三项容量回归通过；064 从 0.1.12 更新到 0.1.14，
保留 10,004 条原消息身份。复用 g46-016 的已有 LSF allocation，实际验证
TLS 到 064，以及经 064 到 046 的请求/响应。探测使用不存在的随机 agent ID，
不向生产 agent 发消息；不等同于此次重新验收三种 launcher 的完整启动流程。

2026-11-20 的统一连接验收：Python 回归 200 passed、1 skipped；实际
Python 3.6.8 的解析/兼容测试 16 passed；静态 Server 的真实进程集成测试
9 passed，覆盖上述三种拓扑及 TCP + forwarding 的组合。拓扑集成使用
隔离 HOME、真实 Server/Client 和可回收的 tmux `/bin/cat` agent；不把
单机隔离进程测试等同于不同物理局域网的网络穿透测试。记录见
[统一连接验收](testing/cam-server-unified-connections-20261120.md)。

当前限制还包括：静态程序必须匹配 CPU；缺少共享凭据须另行配置；没有承诺
机器重启后自启动；Rust camc 完全替换、状态权威迁移和各平台全量集成单独验收。

2026-11-22 实机补验发现 064 普通 `agent.run` 的独立启动问题：bootstrap
可能停在输入行，确认一次 Enter 后仍可停在 environment preparation，未在
限定时间内到达工具 ready。此问题没有被 1.2.231 回复修复解决。反复通信
实机验收使用已验证 ready 的可回收终端 fixture 隔离启动问题；不得把该结果
写成普通 run/reboot 或 LLM 任务完成的完整端到端验收。

### 12.1 已发生错误的强制回归

下表是发布门槛。容量、延迟、回复、容错必须分别验证；其中一个通过不能推断
其余项通过。测试文件缩写：`router` =
`components/cam-router/tests/test_router_e2e.py`；`protocol` =
`tests/test_cam_server_protocol.py`；Rust 单元测试位于 Server crate。

| 已发生的错误 / 验证缺口及防回归项 | 不得回退的约束 | 自动回归 |
| --- | --- | --- |
| 把完成历史计入 10,000 槽，所有 agent 收到 QUEUE_FULL | 活动预算只含未完成工作；历史与结果仍可查询、去重 | router `test_completed_history_retains_results_and_dedup_without_filling_queue` |
| 只修条数，历史 payload 仍耗尽 64 MiB | 条数、字节都按活动状态统计；不能靠扩容或删历史解除 | router `test_expired_history_does_not_consume_active_byte_limit`、`test_completed_payloads_and_results_survive_full_history_and_restart` |
| 每轮清历史、反复扫 payload，空队列仍拖延回执 | 索引约束活动查找，GC 最多每 60 秒；热路径逻辑读取量有上限 | router `test_large_retained_history_does_not_rescan_on_each_delivery`；Rust `history_cleanup_is_periodic_but_pending_expiry_is_immediate` |
| SSH 认证及登录耗时 8–10 秒，却只允许 5 秒 hello | command transport 初始握手 30 秒；Unix 5 秒；断线恢复后仍能收发 | router `test_slow_ssh_startup_does_not_prevent_forwarding` |
| 用户收到第一次回复后，thread alias 指向操作结果 | 多次回复仍指向原业务消息；回执不得覆盖 alias | protocol `test_repeated_reply_to_user_keeps_the_business_message_context`、`test_receipts_cannot_replace_a_business_thread_context` |
| 升级只防新错，旧 alias 仍导致相同错误 | 有界恢复旧版合法 reply 链；坏链失败且零发布 | protocol `test_reply_recovers_an_old_thread_alias_pointing_to_a_result`、`test_invalid_reply_context_fails_without_publishing` |
| 一条坏回复让整轮投递提前返回，无关请求全过期 | 隔离已存坏消息、保留拒绝原因；正常请求继续；新坏回复入库前拒绝 | router `test_retained_invalid_result_cannot_block_unrelated_local_requests` |
| 防回归：跳过坏消息时误把暂时背压也丢掉 | 背压保留原 ID、可恢复；不伪造 delivered | router `test_local_receiver_backpressure_remains_retryable` |
| 防回归：新增 rejected 后忘记回收，形成另一种永久历史 | rejected 不占活动容量，审计在期限内保留、期限后回收 | Rust `rejected_messages_keep_a_bounded_audit_without_using_active_capacity` |
| 只测单轮 agent-to-agent，没有测无 agent 身份的用户连续回复 | 真实 tmux 中同一请求至少三次回复，之后仍可 capture；跨 agent 回复仍独立寻址 | router `test_repeated_agent_replies_to_user_do_not_reply_to_receipts`、`test_real_agent_to_agent_mailbox_replies_are_new_messages` |
| 同 Node 的两个 agent 共用线程上下文，一方第二次回复变成对方发信 | 按经过验证的当前 agent 定向；连续回复保留对方请求关联；不得借用其它或过期身份 | protocol `test_same_node_repeated_replies_keep_the_calling_agent_and_original_request`、`test_agent_followup_does_not_reply_to_its_own_request_or_another_agent`；router `test_same_node_twenty_rounds_keep_sender_target_and_reply_correlation` |
| 把 timeout 当作未执行，再发新 ID | timeout 是未知结果；先查原 ID，不自动重做副作用 | protocol `test_timeout_is_unknown_persisted_and_does_not_replay`；router `test_crash_during_execution_reports_unknown_without_replay` |
| 防回归：放松校验后把别人的结果当 stdout | 关联 ID 和来源身份都必须匹配 | protocol `test_unrelated_result_cannot_become_stdout`；router `test_auth_source_scope_expiry_and_unsupported_operations` |
| 多 Client 重连或旧快照覆盖新路径 | 连接代次隔离、去重、断一条可换另一条；不改业务信封 | router `test_target_dedup_across_two_authenticated_paths_and_conflict`、`test_route_ttl_stale_snapshot_and_replacement_generation`、`test_reconnecting_client_route_snapshots_leave_server_responsive` |
| 心跳/路由刷新取消半条消息的读取，已消费字节丢失而断线 | 每条连接保留未完成帧；反复取消不丢字节、不串帧，累计长度仍受限 | Rust `interrupted_frame_read_keeps_the_original_bytes`、`interrupted_reads_keep_frame_boundaries_and_the_cumulative_limit`、`fragmented_results_survive_route_refreshes_without_reconnecting` |
| 防回归：历史清理节流时忘记及时过期待执行任务 | 每轮仍检查待执行期限，过期任务绝不启动 | router `test_full_queue_rejects_admission_and_expired_work_never_executes`；Rust `history_cleanup_is_periodic_but_pending_expiry_is_immediate` |
| 把共享文件路径当跨机 Unix socket | 按 owner 选择 Unix/TCP；TCP 可继续经 Client forwarding | router `test_local_agents_share_one_unix_entry_without_forwarder`、`test_direct_lan_entry_uses_tls_and_returns_target_server_output`、`test_tcp_entry_and_client_forwarding_compose_without_server_direct_link` |
| 忽略个人 camc 的跨账号只读保护，更新中途回滚 | 不同属主入口不能改权限或强行替换；由属主发布后再更新服务 | `test_server_setup_standalone.py::test_foreign_owned_camc_is_not_replaced_or_made_writable` |
| 服务已回滚到保存 inode，准备下一次备份时改变了运行 executable 身份 | identity 变化时不发送信号；必要时先经管理命令校验并停止旧服务，再更新 | `test_server_setup_standalone.py::test_managed_stop_rejects_changed_executable_without_signalling`、`test_managed_stop_verifies_identity_before_signalling_and_waits_for_exit` |

### 12.2 验证与发布纪律

1. 先保存可复现失败，再修实现。新增回归应能令旧实现失败；记录旧版和新版
   的结果。不能用扩大 timeout、队列或删数据库替代根因修复。
2. 集成测试运行真实发布候选 Server、CLI 和该 bundle 的 SDK；支持通过
   `CAM_ROUTER_BIN_DIR`、`CAM_ROUTER_CAMC_BIN`、`CAM_ROUTER_SDK_ROOT`、
   `CAMC_TEST_BINARY` 指定。只测工作树模块不等于发布包已通过。
3. 正常路径、旧坏数据恢复、真正背压、双向多轮回复、重启去重和未知结果均
   须通过。测试使用隔离 HOME 和可回收的 tmux agent；不得停止生产单实例
   以“方便测试”，测试入口不得进入正式服务命令。
   同线程反复通信至少 20 轮，每轮一方连续两条回复、另一方回话；核验实际
   source/target、reply_to、唯一消息 ID、每消息一条 ledger turn 和 pane 内容。
   同 Node 两 agent、跨 Node、无 agent 身份的用户必须分别覆盖，不能互相替代。
4. `AGENT_NOT_FOUND` 探测只证明连接、路由、后端及结果返回；不能据此声称
   终端注入、多轮回复或 LLM 业务已经通过。隔离的同机进程测试也不能冒充
   不同物理网络、用户或三种 launcher 的实机测试。报告明确各自的证据边界。
5. 更新前在线备份；更新后核对真实进程哈希、Node ID、TCP 端口、未过期
   消息身份及原 tmux/monitor 进程。保留默认超时做实机探测，不重发原生产任务。
6. UI 从自身目录选择 daemon 时，更新独立 symlink 不算完成。需核对 UI
   实际伴随的 daemon、Server bundle、SDK/CLI 版本，防止重开 UI 又带回旧版。
   共享包必须通过非发布账号的实际执行测试，不能只测 owner 的 version。

曾存在的更新器恢复缺口：若上一次失败已回滚到 `previous-<host>/cam-server`，
再次备份至同一路径会改变运行 executable 的链接并触发
`server_identity_changed`。2026-11-28 源码改为每轮独立的 generation 备份目录，
保留全部进程身份检查；原有已发布版本仍可能需要先经管理 stop，再 update。
源码和发布/部署验收必须分别记录，不能因文档更新就假定运行服务已经修好。

### 12.3 简化方向：待实现，不能视为当前行为

后续可把所有环境统一为“本机可用 socket → 明确配置的 owner/入口 Server
→ 现有 TCP 或 Client tunnel 路由”，不另做一套 LSF 消息系统。不可达时，
outbox 只保留带固定 ID、目标、期限的未完成消息；恢复后同 ID 投递，确认后
删除正文，过期清理并留下简短失败状态；去重及结果查询使用有界短元数据。

这还不是当前落地实现：当前仍保留完整消息与结果至期限后七天。缩减历史前
必须重新定义查询期限、去重窗口、未知结果及升级兼容，不能直接删除现有记录。
传输不可用也不能切换到另一目标或以新 ID 自动重发。

## 13. 相关规范与证据

- [Client / Server 架构](cam-client-server-spec.md)
- [Client forwarding 协议](cam-client-forwarding-spec.md)
- [Server 安装更新](cam-server-lifecycle-spec.md)
- [独立 Python 3.6 管理入口](cam-server-standalone.md)
- [camc 协议与 SDK 接入](camc-server-integration.md)
- [LSF managed TCP/TLS](cam-server-tcp.md)
- [Client daemon](cam-client-daemon-spec.md)、[TUI terminal](cam-tui-terminal-spec.md)
- [0.1.17 发布记录](testing/cam-tui-release-0.1.17-20261116.md)
- [2026-11-13 LSF/TCP 验证](testing/cam-server-tcp-20261113.md)
- [2026-11-17 队列恢复](testing/cam-server-queue-recovery-20261117.md)
- [2026-11-20 Server 修复与逐机验证](testing/cam-server-fleet-repair-20261120.md)
- [2026-11-20 统一连接验收](testing/cam-server-unified-connections-20261120.md)
- [camc 1.2.229 发布与部署范围](testing/camc-release-1.2.229-20261120.md)
- [历史预算修复](testing/cam-server-history-budget-20261121.md)
- [回执延迟与 SSH 握手修复](testing/cam-server-receipt-latency-20261121.md)
- [坏回复阻塞与强制回归记录](testing/cam-server-reply-isolation-20261122.md)
- [同线程反复通信与 1.2.231](testing/cam-server-repeated-messaging-20261122.md)
