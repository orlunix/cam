# 每主机 SDK 健康巡检 Agent

2026-12-01：统一基座、客户端接入、CAMC 操作接口和 Mobile 语音预留以
[Advisor 统一 spec](advisor-spec.md) 为准。本文保留健康巡检及历史原型细节；
后文 Python 路径、harness 原型和扩展目录不代表当前 Node 发行包能力。

监护的共同原则是让尚未完成、未被用户暂停/取消的目标持续推进：识别阻挡、
最小恢复、验证原任务继续。阶段与能力边界见统一 spec §3.8；具体检查项和
当前默认值统一参见 [监护参考](../components/advisor/skills/advisor/references/supervision.md)。
下文保留历史设计，不表示当前 Node preview 已具有自动恢复或进展纠偏能力。

日期：2026-11-28；2026-11-30 更新。状态：只读巡检和独立 SDK 事件循环已实现；
双向保活通过隔离进程测试，尚未部署启用。

## Node 独立项目首版（2026-11-30，覆盖下文旧 Python 部署描述）

独立项目位于 `components/advisor`，0.2.0-preview 的 CLI、loop 和 SDK worker
均使用随包 Node，不依赖用户的 Python/Node/npm，也不依赖 Desktop/CAMC。
参考 Desktop assistant 的 headless SDK、JSONL 子进程和 JS bundling 路线，
不修改 Desktop。原 Python 控制器完整保留于 `legacy-python/`，用于回归和
对照，不进入 Node 发行包。下文 Python 模块路径和部署方式属于历史原型。

真实 Pi Agent Core/AI SDK 1.7.0、1.6.0、0.73.1 分别锁版本、锁依赖、构建
不可变引擎。`adv engine use VERSION`、`adv engine rollback` 原子选择SDK，
不重置检查点/预算、不重发未知结果、不影响在途轮次。新旧 API 布局显式
适配；升级必须通过真实发行包内 Node/SDK/回滚测试，不能只改版本号。

初始平台标准为 Linux x86_64，kernel >=4.18、glibc >=2.28、系统提供
GLIBCXX_3.4.25 或更新符号；Rocky 8.9 是当前实际验收环境。Node 随包、
构建时检查 ELF 所需符号版本。ARM64/musl/非 Linux 尚未完成验收。

CAMC adapter 是可选监护目标，Cron 互保单独显式启用；仅该互保适配器
需要 CAMC 自己支持的 Python 3.6。现有 Cron 调用外部 Node entry，不引入
第二套 scheduler 或第三个永久 watchdog。Node CAM 采集尚未达到旧 Python
collector 的全部 TCP/tmux/progress 覆盖，未知项不得报告为已验证健康。
完整用法、限制和升级流程以 [Advisor README](../components/advisor/README.md)
及 [设计](../components/advisor/DESIGN.md) 为准。尚未安装/部署/启用生产服务。

## 独立组件边界（2026-11-30 最新确认）

Advisor 已从 `camc_pkg` 和 CAM Server bundle 拆到
[`components/advisor`](../components/advisor/README.md)，入口为独立 `adv`。
它可以在没有 CAMC 的环境启动、查询、睡眠、唤醒和停止；默认 `adapter: none`
为空监护范围，明确报告 `no_targets`，不导入 CAMC，也不自动发模型请求。
配置、报告、扩展归属 `~/.advisor`；安装/更新 CAMC 不分发或更新 Advisor。

本文后续 CAM 健康检查和双向保活均指**显式 CAMC adapter 模式**：配置
`adapter: camc`、`camc.sdk_root`；另加 `camc.cron_watchdog: true` 才注册互保。
Cron 只保存外部 Advisor entry/Python/config 并调用，不需要携带 Advisor SDK。
默认独立模式不启动或注册 Cron。未来 CAMC 的 advisor 模式只委托外部 adv；
这次拆分不新增 camc 子命令，也不改变普通 agent 模板。

拆依赖不等于无 OS 依赖：当前服务仍使用 Linux 的 `/proc`、fcntl、Unix
socket/peer UID 和进程组；模型 worker 仍需兼容的 Node/SDK。跨 OS 的目标边界
和未实现部分见 [Advisor design](../components/advisor/DESIGN.md)。

## 定义

每个管理 Node、每个用户配置一份 SDK 健康巡检 Agent，负责本机 CAM Server、
各 agent monitor 和所有本机管理的 agent。这里的本机按 tmux owner Node
归属判断；工具实际在 LSF 执行也不能漏掉或重新登记为 LSF Node 的 agent。

这是通过 SDK 调用低成本模型的专门后台 Agent，运行流程由代码固定，Prompt
检查规则可编辑。它不同于已有的普通 Advisor 模板，不要求 tmux 对话窗口，
也不依赖用户持续打开 TUI。模型和 API profile 可配置，允许使用用户有权
访问的免费服务；不能假定某个模型免费，也不自动切换到收费模型。

2026-11-30 最终确认：采用独立 SDK loop，不使用普通 tmux agent 加 Cron
提示词作为本服务的运行机制。主机/用户核心角色仍是 CAM Server、Cron、
独立 Advisor。Advisor 和 Cron 相互保活；Advisor 自己有期限唤醒，即使
Cron 退出也能工作。模型分析在受限子任务中执行，不参与保活决策。
独立身份和增量 checkpoint 已存在；当前交互为本机 wake/status 管理 IPC，
尚未提供自由对话、跨 Server 转发或消息订阅，不得宣称这些能力已完成。

## 固定流程与模型职责

```text
固定周期，单轮互斥
  → 采集本机确定性证据
  → 核对固定规则，更新健康快照
  → 有新增异常/疑似卡住时，SDK 模型按可编辑 Prompt 分析
  → 校验结构化结果，保存报告和增量检查点
  → 根据已配置策略通知，下一轮继续
```

“确定性”指调度、采集范围、工具权限、期限、预算和结果校验由代码控制。
模型只做证据分析及建议；模型输出本身不保证确定性，不能直接作为修改 agent
权威状态、重启进程或执行 shell 的指令。

全部 agent 每轮都进行低开销的客观检查；模型读取有界摘要和新增异常。
无变化时不重读全部历史或重复调用模型。周期、模型复核周期和异常规则均
可配置；尚未确定发布默认值。

## 检查范围

| 对象 | 客观检查及异常 |
| --- | --- |
| CAM Server | UID/进程代次、Unix socket 协议响应、SDK worker 可用性、待处理请求年龄及容量、近期错误；历史完成记录不算活动队列 |
| 托管 TCP 入口 | 启用时检查监听进程、可用连接上下文和协议状态；未启用不报错 |
| monitor | 与 agent/launch ID 对应的进程身份、心跳或最近推进证据；只有 PID 存在不能判定正常 |
| agent | 已保存状态与 tool 进程、tmux pane、退出回执是否一致；初始化超时、意外退出、重复错误、疑似无进展 |
| 巡检自身 | 最近开始/完成时间、轮次是否超时、SDK/模型错误、预算耗尽及漏跑；不能只报告“已启用” |

alive/dead、idle/running、initializing/started 与巡检的健康结论分开。
用户主动 stopped/killed 不当作意外故障；idle 或长时间没有输出也不能单独
证明卡死。连接中断显示 unknown/stale，不把远端执行的 agent 判为 dead。

禁止为了巡检执行 LSF 查询或提交命令。LSF 工具状态优先使用 launcher 已有
回执、进程和已建立连接的证据；不足时报告 unknown，不猜测。

## 可编辑配置

- 启用状态、巡检周期、启动超时和异常阈值。
- SDK/model/API profile、单轮 token/时间/工具调用上限、周期预算。
- Prompt 文件和补充规则文件；修改后下一轮加载，记录本轮使用的版本。
- 默认范围为本机全部 agent，可配置排除项和维护窗口。
- 报告及通知策略、异常去重与恢复通知。

凭据引用现有用户配置，不复制到 Prompt、快照或日志。Prompt 可配置不等于
可以扩大工具权限；SDK 只开放已实现的只读、受限诊断工具，不提供任意 shell。
不沿用 Desktop Assistant 的全部操作工具集。

## 运行与稳定性

Server 的路由和状态查询不等待模型。SDK 运行在隔离的后台 worker 中，限制
并发、线程和资源；模型连接失败只让巡检 degraded，不影响消息转发或 agent。

巡检须能在 Server 不可响应时通过本机进程/socket/保存的运行信息诊断，不能
把全部检查都依赖于被检查 Server 的 RPC。其启动与监管方式须确保 Server
退出后仍能留下异常证据，不能声称同生共死的子进程可以持续监测 Server 退出。
巡检自身失活需要外层的轻量、无模型心跳检查发现，不能依赖自己报告死亡。

沿用现有 Cron 的固定系统任务做另一端保活，保证每 Node 每用户单实例、轮次不重叠、漏跑合并
处理、异常有界退避。未启用巡检或 SDK runtime 不可用时，原有 CAM 功能可用，
并明确显示巡检未启用/不可用。

初版只读诊断、记录和按授权通知，不自动 reboot/kill/heal，不修改 agents.json。
后续自动恢复必须单独定义确定性的授权动作，不能由 Prompt 隐式打开。

## 验收方向

注入 Server 退出/卡住、SDK worker 失败、monitor 缺失或不推进、tool 意外退出、
启动超时、registry 与现场不一致；确认能发现、保留证据并区分影响范围。
同时覆盖正常 idle、主动停止、长任务、LSF 远端执行、模型超时/预算不足、
两个巡检实例争抢、重启后增量恢复，以及停用巡检不影响原有 agent 和路由。

SDK 接入可参考仓库现有 cam-assist，但具体 SDK 版本和 Linux runtime 要单独
验证；不能仅复制旧 Desktop bundle 就宣布通用可用。该功能没有完成前，
不得把现有 Advisor 模板或 Client 轮询宣传成上述 per-Server SDK 巡检。

## 第一版落地边界

实现位于 `components/advisor/src/advisor/core.py`、`adapters/camc.py` 和
`sdk.mjs`；入口为 `components/advisor/adv --once --config FILE`。不增加 camc 顶层命令，也不
更改 Server/TUI 的启动流程。配置、可编辑 Prompt 和部署说明见
[`components/advisor/`](../components/advisor/README.md)。

一次性入口仍保留用于诊断；正常运行由独立 Advisor loop 调用有界子任务，
不再注册一个周期投递 Advisor 的普通 Cron job。默认五分钟检查一次，
未变化异常至多每小时复核；默认每日最多 24 次模型调用、每次一个 API 请求，
30 秒期限、1024 输出 token，失败退避 15 分钟。预算在发起请求前持久化。
默认停用且不选择模型；用户显式配置模型和凭据引用后才会启用 SDK 分析。
Pi Agent-core/AI SDK 使用 1.6.x/1.7.x 安装布局，不启动交互式 Pi，开放零个工具。
不加载用户会话、文件、插件或扩展。三种原生 API 协议分别适配；不切换模型。

每轮完整检查所选本机 agent，模型仅接收异常相关的有界结构化证据，最多
50 个 finding，优先新增/变化项；超出部分标出 omitted，完整 facts 留在
snapshot 中。stdout 仅为简短执行状态；报告包含异常、恢复、模型结果与
checkpoint。所有报告为私有文件，不维护无限历史消息队列。

当前 Server inspect 不提供 oldest-pending age，故明确显示 unknown；SDK
worker 目前只验证进程身份/代次，尚不验证 worker RPC 活性。monitor 用
已有 DEBUG 日志 mtime 作推进的疑似信号，缺少时标 unknown；不以无输出来
认定 agent 卡死。还没有实现终端错误循环分析、外发通知或 agent/Server 自动恢复。
`--check` 仍可无模型地检查巡检失活；本版不安装 Cron/Advisor 以外的第三个 watchdog。
Python 3.6 stdlib 负责全部客观检查；可选 SDK 分析仍需要兼容的 Node/Pi runtime，
不能将其宣称为无需 Node 的通用 Linux 二进制。

## 独立事件循环与双向保活（2026-11-30）

实现为 `components/advisor/src/advisor/service.py`，通过独立 `adv` 的
`start / status / check / stop` 管理。不新增 camc 顶层命令、tmux
窗口或第三个 watchdog。默认不启用、不注册任务、不调用模型。

```text
Advisor：select(private Unix socket, signal self-pipe, timer)
  ├─ 心跳期限到 → 检查 Cron；确认异常才恢复
  ├─ 巡检期限到 / 收到 wake → 发起一个有界采集 + SDK 子任务
  └─ 完成 / 超时 → 保存结果，继续等待

Cron：写入自身心跳 → 可选 Advisor ensure → 原有 cron tick
```

- `start` 持久写入运行意图；只有 CAMC adapter 显式开启 Cron 互保才写入
  私有、节点本地 enrollment。没有
  enrollment 时 Cron 不导入 Advisor、不启动相关子进程。系统任务不占用
  用户 job 的失败次数，也不会因为某个用户 job 被禁用而被回收。
- Advisor 默认 10 秒更新心跳并检查 Cron；Cron 保持原来的约一分钟周期。
  心跳过期阈值 180 秒，再经过至少 10 秒二次确认才替换无响应的活进程。
  未升级的旧 Cron 无握手字段时显示需要重启，不隐式杀掉旧调度器。
- 两端恢复均核对所属用户、进程身份/代次，使用唯一启动锁。Advisor 另有
  生命周期实例锁。每方向持久化指数退避和五分钟五次启动上限；窗口清空后
  可以继续恢复，防止异常配置产生无限启动风暴。
- 事件循环保持响应，采集与模型位于受期限约束的子进程组；慢 API 不阻塞
  心跳、Cron 恢复和 wake/status。停止/替换时清理已核实的工作进程组。
- wake 返回 accepted 只表示已接收，不表示分析完成。忙时以一个 pending
  位合并重复唤醒，不维护无界消息历史或任务队列；未知结果不重新发送业务消息。
- Prompt 每轮重新读，配置在心跳时重载。无新异常不调用模型；持久预算和
  增量检查点沿用一次性 worker 的规则。无效配置可诊断，不阻塞保活。
- `--stop` 先保存 stopped 意图；对端不能将其拉起。Advisor 的
  `enabled:false` 和 Cron 配置的 `enabled:false` 都必须尊重。
  单独发 SIGTERM/SIGKILL 是异常退出，不代表持久停用。
- 两端同时退出需要显式 start 或外层登录/服务启动兜底；不声称两个失活
  进程可以自救。节点本地 `/tmp` 记录在重启/清理后需要重新 enrollment。

模型凭据只读取环境引用；两端恢复所需的凭据应在两端启动环境中可用。
不会为自动恢复而把密钥保存进配置、控制文件或日志。缺少密钥使模型分析
degraded，保活和确定性巡检仍能运行。富交互会话与远程管理 IPC 单独验收。

## 单一 CLI、可配置 harness 与独立扩展（2026-11-30）

不要求聊天 UI。Advisor 的一个 CLI 提供 status、report、check、prompt、
config、harness、skills、plugins、start、stop。一个 `/advisor` skill 映射
到这套入口，不拆成多个 skill。实现与说明位于
`components/advisor/skills/advisor/`，随独立 Advisor 包分发，不进入 CAMC
SDK、Server bundle 或 `camc_pkg/skills/`。CAMC 正常
`run` 和 `skills install` 不安装 Advisor 专属 skills。

只读查询不启动服务、不调用模型、不修改文件。report 显示原始观察时间；
check 触发唤醒，等待一个请求之后开始的报告，不能只收到 accepted 就宣称
巡检完成。等待超时显示 unknown，不自动重提；停止的服务不会被 check 启动。

运行 harness 和健康控制循环分离。`harness.type` 选择 pi（默认）、claude、
codex 或 custom；Node/SDK 路径、可选 SDK entry 和 CLI executable 均显式
配置。没有安装对应 SDK 时失败并报告，不下载依赖、不换模型或登录方式。
默认 Pi 使用实际 Agent-core/AI SDK；Claude/Codex 可选 adapter 已有接口
测试，但本机缺少这两种 Agent SDK，尚未做真实 SDK/CLI 端到端验收。
不同 SDK 的内部请求策略不同，不能把 Pi 的“一次 provider request”保证
扩展到未验证的 native harness；通用预算按 review attempt 记账。

Advisor 的 Prompt、skills、plugins 和运行 HOME 与 CAMC/tool 的目录隔离：

```text
~/.cam/advisor/<hostname>/
  skills/<name>/SKILL.md
  plugins/<name>/plugin.json
```

`extensions.root` 可配置为绝对路径；`extensions.skills/plugins` 为明确的
选择列表，默认均为空。没有 HOME/project/CAMC/marketplace 自动扫描。
所有选择必须位于 Advisor 自己的根目录，缺少项目或 symlink 越界时不去
其他目录补找。原有普通 agent Advisor 模板不作为 SDK Advisor 的扩展来源。

Skills 作为复核规则附加到 Prompt。统一插件协议 `advisor-plugin/1` 可声明
prompt_files，以及显式 `.mjs` 模块导出 `instructions(evidence)`，每个模块
最多返回 4096 字节附加规则。模块只在有期限的分析 worker 中运行，不在
保活循环中执行。模块代码是用户信任的扩展；隔离目录/进程不是恶意代码的
OS 安全沙箱。模块拿不到通过 evidence 参数传递的 API key。

Custom harness 的显式 entry 必须在 Advisor 扩展目录内，导出 review(input)
并返回统一结果；结果仍受 finding ID 校验、输入输出上限和期限约束。各家
SDK 原生插件格式不自动互转，也不读取各工具已有插件。未来通过 adapter
扩展，不修改保活协议。修改选中规则、插件内容或 harness 会改变复核指纹。

接口参考：[Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/typescript)、
[Codex SDK](https://developers.openai.com/codex/sdk/)，及其
[构造参数](https://github.com/openai/codex/blob/main/sdk/typescript/src/codexOptions.ts)、
[线程参数](https://github.com/openai/codex/blob/main/sdk/typescript/src/threadOptions.ts)。
