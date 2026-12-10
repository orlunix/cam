# CAM Server 版本、安装与更新

CAM TUI 0.1.6 / CAM Server 0.1.3 起采用本流程。Server 是每个 Linux
主机、每个用户的单实例服务；Client 连接多个 Server。新增 Node 不要求用户
预先安装 Server、填写内部 ID、拼 transport 命令或复制 token。

测试结果及已知回归限制见 [验收记录](testing/cam-server-setup-update-20261021.md)。

当前实现与 LSF/TCP 接入的统一入口见 [CAM Server Spec](cam-server-spec.md)。
正式 Python 发布包仍使用下文的 Python bootstrap、`sdk/` 和 Python 3.6+
后端；不能根据 Server 版本较新就判断已迁移到 Rust camc。历史 Rust 原生
候选的差异见文末，由包的 `camc_engine` 显式选择，不隐式替换正式后端。

Server 0.1.5 / Client 0.1.7 新增 [configured 节点默认互通](cam-default-peering-spec.md)：
认证后的 sitea/siteb/shared/sitea3/dc 系列 Node 自动同步双向通信授权，保留显式限制。

## 稳定性与恢复目标（2026-11-28）

这是后续 Server 收敛必须满足的管理契约，不代表全部已经实现或发布。
主机侧核心常驻角色为 CAM Server、Cron、独立 SDK Advisor；Advisor 可接受
用户交互，由 Cron 定时唤醒。Advisor 不承担路由或 Server 的唯一保活责任。
当前 Advisor 一次性只读原型还不具备独立会话和交互能力。

### 单一受管理 Server

- Unix socket、TCP/mTLS 入口应在**同一个 Server 进程**内使用同一份 Node
  身份、授权、配置与路由。TCP 不另设 daemon。开发版已实现集成入口与
  旧桥接迁移；生产部署仍可能使用独立 Python 桥接，不能把源码当作部署证明。
- start/status/stop/restart/update 沿用已有入口。camc 和各 Client 复用同一
  管理契约，不再维护各自的启动规则；重复 start/sync 不创建新 Server。
- 后台运行，不创建 tmux pane/window，不依赖终端尺寸或 TUI 窗口存活。
  Server 的线程/并发数有界，不按连接无限创建线程或进程。
- 辅助执行 worker 如需隔离，由 Server 管理、反映健康和负责回收；不能
  隐藏成无人管理的常驻服务。旧 clientd/monitor 的进一步整合另行迁移，
  此处不声称整个系统当前只剩三个 OS 进程。

### Resume 的含义

这里 resume 指**管理服务及连接恢复**，不是重启 agent 或恢复模型对话：

1. 保留 Node ID、alias、证书/授权、TCP 端口和数据库位置。新进程获得新
   epoch，旧连接/旧响应不能冒充当前连接。端口绑定失败须报告具体入口，
   不能偷偷换端口，让既有 LSF/Client profile 全部失效。
2. Client 按原身份重连并重新通告路径。Server 不把旧内存路由当作仍在线，
   不声称无中断或“自动恢复”已经送达过的未知请求。
3. 未过期且确认尚未执行的请求可按原 ID 继续；执行中断或结果不确定的
   操作标 unknown，可查原 ID，禁止新 ID 重放 reboot/run/send 等副作用。
4. tmux、tool 和 agent 上下文不随 Server 重启而销毁。服务恢复验收需核对
   原 agent 资源仍在，不能用“Server status 能返回”替代业务通信验收。

### 容易诊断、修复与管理

- status 目标为汇总实例身份、实际进程/SDK 版本、各入口、worker 和队列
  健康、最近启动/失败原因；区分 ready、degraded、failed。启用的 TCP 入口
  失效不能只因 Unix socket 可用就显示全功能 ready。当前 status 字段仍
  分散在 camc 管理输出与 Server inspect；统一汇总尚待实现。
- 显式 stop 与意外退出须区分并持久记录目标状态。保活任务尊重用户停用；
  意外退出才按有限退避恢复，禁止多个 Client/Cron/Advisor 争抢重启。
  当前尚未实现这一套 desired-state 保活策略，不默认安装自动重启任务。
- stop 先停止接收新请求，再在有界时间内处理在途请求、保存可恢复状态并
  释放入口/锁；不能以无限等待追求优雅退出，也不能删除业务数据库“修复”。
- 更新先验证新版本，再切换；失败保留原错误并回滚到可用旧服务。回滚后的
  **再次更新/重启必须仍可用**，不能要求用户手工删除 PID、socket 或数据库。
- 回滚 executable 按代次保存于 `previous-<host>/generation-*/cam-server`。
  不能覆盖或 unlink 当前回滚进程正在使用的路径；不能放松 UID/启动时间/
  executable 身份检查来绕过此问题。备份清理不得碰仍在执行或被恢复入口
  引用的代次；本轮不新增自动清理任务。
- 日志需有界、错误含可定位阶段；不记录 token、密钥或完整环境。失败退出
  码和状态说明下一步，禁止把回滚成功伪装成升级成功。

### TCP 合并发布门槛

必须覆盖：重复 start/sync；显式 stop 后不被拉起；SIGTERM/崩溃后重连；
端口冲突与 SDK worker 失败；同 ID 队列恢复及 unknown 不重放；坏配置；
连续三次更新失败/回滚后再次成功；旧 TCP profile 与新 Server 互通；
LSF 回连；多 Client 任一路断开；Server 重启后原 agent/tmux/monitor 不变。

旧 TCP 桥接迁移时先核对其 UID、进程代次和监听端口，再交接给集成 Server。
同端口不能双重监听，交接失败须恢复旧入口；只更新文件不能算迁移完成。
涉及 Desktop 连接层的变化须包含打包 Electron runtime 验收。未完成发布包、
跨账号和对应客户端验证之前，只能标记源码/隔离测试完成。

开发版通过 `cam-server version --json` 的 `native_tcp: 1` 能力字段选择
集成入口。`server start --tcp`（含 `--tcp-port`）显式启用/迁移；普通
start/sync 保留已有桥接，避免只更新某一端便隐式改变管理方式。迁移完成后，
main config 的 `tcp_config` 记录选择，后续普通 start/sync 保留集成入口。
关闭入口仍保留端口和证书，重新开启不会改变既有连接 profile。

旧 CLI 的 mTLS/JSON Lines 数据协议保持兼容；旧安装器不理解集成进程的
运行回执，因此迁移前须更新 camc 和执行 Node 同步的 Client 管理组件。
这不等于所有旧管理器已经兼容。正式版本必须递增，不能把开发版当前沿用的
0.1.18 版本号用于覆盖已发布的同名版本。

集成入口复用 Server 的请求分发和连接上限；未认证 TLS 握手另设最多 8 个
并发、5 秒期限，不占用 Unix 管理连接名额。TCP 只接受现有 `camc` hello，
不能用 TLS 客户端证书注册 forwarding/terminal Client。Client 的现有
Unix/SSH 认证和路由通道保持不变。
连接任务记录（包含已完成而待回收的记录）也必须有总上限；不能只限制任务
内部的 semaphore，却让 Unix/TCP 持续接受产生无界 JoinSet。退出时先关闭
监听入口和后台任务，再释放单实例锁。

开发版管理输出增加 `health: ready|degraded|failed|stopped`：受管理进程仍在
但 Unix 不可达为 failed，无可响应实例也无受管理进程为 stopped；Unix
可达但 SDK 子进程退出或已启用 TCP 不可用为 degraded；
`status` 在非 ready 时返回 3。`inspect.backend` 检查 SDK 子进程是否仍
存活，而不是仅检查曾经创建过对象；这尚不保证存活的 worker 没有卡死。
若配置匹配、UID/代次/实际 executable 校验通过的受管理 Server 仍在，但
socket 丢失，start/restart 可停止旧进程并修复入口，不尝试并行启动第二份。
socket 仍存在但 status 不可达时，普通 start/sync 不猜测进程已坏，不因连接
容量暂满而杀掉健康实例；保留原进程，要求稍后重试或显式 restart。
SDK 已退出时 start 修复服务，保留 Node、证书和端口；不自动重放在途操作。
这只触发按原 backend 配置重启，不触发重新安装或切换 SDK engine。组件
缺失或版本过旧才允许升级；原 SDK 持续崩溃应明确失败，不能换成 bundle
中较旧的 SDK 来掩盖问题。满足版本要求时，无 bundle 也应可修复。
完整失败原因汇总、worker 无响应诊断及 desired-state 保活仍是后续工作。

启用/迁移须预检 server 和 client 凭据；真正的 mTLS/Node 就绪校验必须在
ensure 的回滚事务内、发布入口前执行，不能以 Unix hello 或事务外 probe
代替。首次 init 后也保存回滚基线：失败保留 Node 身份，去掉尚未提交的
tcp_config，下一次普通 start 能恢复，不能留下只靠手工清配置才能修复的状态。

## camc / TUI 共用管理契约（2026-11-28）

正式 Python 发行中，`camc server`、TUI 的 Add/Sync Node 和
`cam-server setup/update` 均使用 `src/camc_pkg/server_setup.py`。Rust 程序
通过 `SETUP_SCRIPT` 在构建时嵌入该文件；TUI 的正式 Python 路径同时嵌入
托管 TCP 模块，避免依赖远端 PYTHONPATH。不是各自维护一份 Python 安装器。
显式嵌入的 TCP 源码优先于继承 PYTHONPATH 中的同名包，避免新安装器误用
旧模块。TCP enable/disable/port 的所有写操作必须在共享 setup 锁内完成；
释放锁后的状态读取不得再次根据旧快照写入传输配置。

两种入口必须遵守：

- 共用 Home 下的安装锁、版本目录、每主机 service card、配置和 socket。
  健康且满足版本要求时保留 PID、Node ID、配对 token 和原有配置。
- Server、实际运行的 Server、CLI、SDK 独立比较；不能用 Server 自带的
  原生 SDK 版本代替配置中 Python SDK 的版本，也不能按 Python 字段读取
  原生 backend。检测优先级与实际启动一致：显式 executable 优先，其次
  Python 配置，最后才使用 router 默认 SDK；backend 不健康不改变此规则。
- 较新版本保留；已有版本无法确认则明确报错，不当作缺失安装。
  安装器不得给跨账号保护的入口修改属主或权限。
- start/sync 幂等；显式 restart 可重启服务，保留身份和 agent 资源。
- 失败回滚包括配置、CLI alias、Server 启动入口和 current 链接，不能只
  恢复运行进程，却留下指向失败版本的入口。
- 正式 TUI 同步复用 camc 已启用的托管 TCP listener、端口和连接文件。

原生安装候选继续保留独立实现及明确的 engine 选择，需遵守上述版本和身份
契约；此次对齐没有把正式 Python 后端迁移到 Rust，也没有统一原生候选的
完整 TCP 生命周期。详见 [验证记录](testing/cam-server-management-alignment-20261128.md)。

## Add / Connect / Sync Node

1. 用户提供 SSH Host，Port 默认 22，Username 和 key 可选。原生 OpenSSH
   负责 known_hosts、密码和 key 口令；CAM 不保存这些登录秘密。
2. 认证后分别检查远端 `cam-server version`、运行进程版本、camc CLI 版本和
   SDK 版本。Client 发布包提供各组件版本；不是联网查询最新版本。
   SSH bootstrap 是单行 Python 调用，兼容 bash、sh、tcsh/csh 登录 shell；
   release 数据走 SSH stdin，不经过 shell 展开。
3. 各组件版本达到 Client 要求，且服务/SDK 可用：直接 owner pair 和
   connect。分别保留较新的 Server、camc 和 SDK，不降级。
4. 任一组件缺失或过旧：从 Client 配套 release 提取需要的组件；SDK 版本
   独立比较，不能因 Server 版本相同而遗漏更新。单独更新 CLI 不重启 Server。
   核对 CPU、版本、长度、SHA-256，并验证 camc 版本及 SDK 可导入。
   不支持的架构、错误校验和、危险归档路径、并发 setup 或身份不符均明确失败。
5. 新 Node 初始化一次；已有 Node 保留 ID、alias、runtime、grants、peers
   和其它设置。服务未启动时启动；需升级的进程只在 UID、config 路径和
   `/proc` 启动时间匹配时终止。不能确认进程身份则拒绝重启。
6. 等待 socket、Node 身份和 SDK ready，然后 pair 和保存 Client endpoint。
   发布新 binary 入口前必须完成验证。失败保留旧 release，恢复已有配置；
   若已停止旧服务，尝试用备份 executable 恢复服务，原始失败仍返回用户。

Add、Edit 保存、显式 Connect 和 Nodes 中的 **Sync Node** 共用此流程。
Sync Node 成功后还立即拉取该 Node 的 `agents.snapshot` 到本地 cache，
不等待默认 30 秒周期；不会将远端错误状态自动 heal。保留 SSH 配置和短名称。
本机 socket Node 在本机执行同一部署流程；旧式直接 SSH transport 保留原
SSH options，无法解析的自定义 transport 明确报错并要求 Edit。后台 tunnel 重连只重连，不
因短暂掉线反复部署。token 仅通过认证后的 SSH 流传回，并写入 Client 私有
credential 文件；UI、错误和发布包不包含 token、密码或 key 口令。

## 版本与管理命令

```sh
cam-server version
cam-server --version
cam-server version --json
cam-server status                         # 默认 hostname 配置
cam-server status --config /private/server.json
cam-server setup --bundle /release/cam-server.bundle
cam-server update --bundle /new-release/cam-server.bundle
```

`version --json` 返回软件 `version`、Linux `target` 和 `protocol`。
运行中的 `status` 返回独立的 `server_version`；帧的 `version: 1` 仍是协议版本。
setup/update 使用与 Client 相同的校验、安装和启动流程，幂等且不降级。
省略 `--bundle` 时读取 executable 同目录的 bundle；更新到其它版本需提供
新的 release 文件。不会擅自访问公网下载，也不修改 cron/systemd。

与 camc 一样使用版本目录和原子入口切换，而不是覆盖正在执行的文件：

```text
~/.cam/server/releases/<target>/v<version>-<sha256-prefix>/
  cam-server
  camc
  cam-server.bundle
  cam-server.bundle.json
  sdk/
~/.cam/server/current-<hostname> -> release
~/.local/bin/cam-server -> release/cam-server
~/.cam/camc -> release/camc
~/.local/bin/camc -> ~/.cam/camc
~/bin/camc -> ~/.cam/camc
~/.cam/server/service-<hostname>.json
~/.cam/server/logs/<hostname>.log
```

私有目录 0700，配置、凭据、SDK 文件和日志 0600，executable 0700。
原配置升级前保存在同路径 `.before-update`；需要重启时额外保留
`~/.cam/server/previous-<hostname>/generation-*/cam-server`。旧 release 不自动清除。
共享 Home 的服务配置、current 和日志按 hostname 区分；当前通用 binary
入口仍应由同 CPU 架构的机器使用。

构建脚本 `components/cam-router/scripts/build-linux.sh` 产出四个静态 Rust
程序、`cam-server.bundle`、`cam-server.bundle.json` 和 `SHA256SUMS`。
部署 TUI 时 bundle 与 manifest 必须跟 `cam-clientd` 放在同目录，不能只复制
UI executable。SDK 源自相同 checkout，包含 adapter configs 和内置 skills，
独立 camc 来自已构建的 `dist/camc`，版本必须与 SDK 一致。manifest 包含
`camc_version`、`sdk_version`、`camc_sha256`；不打包用户 Home、配置、agents.json 或凭据。

Client 0.1.8 / Server 0.1.6 起提供此版本比较和独立 camc 同步。
`cam-tui rpc node.sync '{"node_id":"NODE_ID"}'` 触发选定 Node 的软件和状态同步。
无 `node_id` 的 `node.sync {}` 保持原有 configured peer/route 同步语义，不自动更新整个 fleet。

## 边界

- 静态 binary 不依赖系统 glibc；管理 SDK 仍需远端 Python 3.6+、tmux 和工具。
  Client 只能同步其发布包所含架构；不做跨架构编译或在线下载。
- 更新 Server 不重启 agent、monitor 或 tmux，也不改 agent registry。Server
  连接会暂时中断；正在执行的管理操作可能返回 unknown，应查询原 request ID，
  不能把请求自动再执行一次。
- 一台机器的同一用户仅运行一个生产 Server。已有其它 config 的服务由原有
  单实例锁拒绝，不会绕过该锁启动第二个 Server。
- 不声称系统重启后自启动，也不新增 update 定时任务。安装/启动失败须检查
  明确错误码和私有 Server 日志；不会退回另一个 Node 或偷偷更换身份。

## Rust 原生部署候选（Server 0.1.7）

Client 的本机部署直接调用原生库；SSH 部署先用单行 POSIX shell 检查
`native_setup: 1` 能力，再调用同一个 `_setup` 入口。尚无原生入口时，
bootstrap 在私有临时目录收取 bundle，核对长度、包和 Server 的 SHA-256，
只将 `cam-server` 成员流式写入新文件，再交由原生安装器验证全部归档。
该 bootstrap 兼容 csh/tcsh 登录 shell；首次 SSH 部署仍需要常见 POSIX
工具、tar 和 sha256sum。直接执行原生 `setup/update` 不需要这些外部工具。

候选包只含静态 `cam-server` 和静态 `camc`，不打包 Python SDK；配置中的
`backend.executable` 指向 release 的 `camc`，其原生 worker 提供相同协议。
Server、SDK、CLI 继续独立比较版本。较新组件不降级；只更新 CLI 不重启
Server。同版本的旧 Python CLI 会根据 `camc_engine: rust` 迁到原生入口。
manifest 新增 `server_sha256` 和 `camc_engine`，保留原有版本及校验字段。
`version --json` 新增 `native_setup: 1` 和 `sdk_version`，协议仍为 1。

配置备份保留原始字节；发布失败会恢复原 CLI、Server 入口、current 链接
和已有配置。替换前仍验证进程 UID、启动时间、可执行文件及 config 路径。
该候选不安装 hook，不修改 cron/systemd，也不主动重启 agent。

原生部署的验收和剩余限制见
[Rust 安装更新验收](testing/camc-rust-stage22-20261030.md)。

## 0.1.8 Router 发现与 Python 后端兼容

新增 owner-only discover 控制帧与可读的 ambiguous 候选，详见
[camc 集成规范](camc-server-integration.md)。
本次 Python 发布继续携带 Python camc/SDK，不安装 Rust camc。
既有 backend.python + backend.module_path 配置仍启动 Python worker；
显式 backend.executable 继续用于指定后端。仅升级 Router 不得隐式替换后端。
046/064 的部署沿用 Python setup 的校验、身份匹配、单实例、版本目录、原子入口
和回滚流程；服务重连不重启 agent、monitor 或 tmux。
