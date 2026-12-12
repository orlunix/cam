# CAMC 跨机列表延迟优化设计

日期：2026-11-28，验证更新于 2026-11-30 UTC。状态：实现已包含在个人部署的
CAMC 1.2.243 / TUI 0.1.20 中；真实生产列表测试通过，Git 改动尚待分批合入。
生产目录仍报告一个不可达节点和一个旧客户端，不能视为全拓扑完整通过。

## 问题和测量

当前 `list --all` 约 4 秒：本机约 80 ms，发现远端目录约 440 ms，
补齐远端元数据约 3.5 秒。20 个 `agent.status` 请求以 4 并发执行，
每次约 600–700 ms。这些时间包含转发、远端处理和网络，尚未单独分离。
实测这些请求全部成功，不能解释为网络超时。

证据在 `experiments/camc-list-all-profile-20261127/`。这是已安装版本的
测量，不是下面方案实现后的性能结果。

## 目标与边界

- 新版本完整链路：一次 discover 返回列表字段，产生零次逐 agent 状态请求。
- 不改变本机默认 list、跨机授权、路由、消息投递、启动或 reboot 行为。
- 列表显示最近一次成功同步的快照；单个 status 保留现有实时查询语义。
- 不增加守护进程、定时轮询、落盘缓存或后台重试，不提高同步频率。
- 旧组件继续可用；不能为了降低耗时隐瞒字段缺失或节点失联。

## 数据流与改动

```text
既有 Node 同步 → Client 已有缓存
                       ↓
camc → 本机 Server → 各授权 Client 并行读取缓存
                       ↓
              合并目录和列表摘要
                       ↓
                  camc 格式化
```

1. `cam-tui/src/daemon.rs::publish_agents` 当前把完整缓存裁剪为五个字段。
   保留列表需要的安全摘要，通过 `cam-server/src/relay.rs` 的内存结构传递。
   不在列表请求期间调用 SDK、tmux 或远端业务操作。
2. Relay 的 `agent_matches` 在已有身份、ready、TTL 检查后返回摘要。
   Server 的 `directory` 保留授权 Node 范围校验、字段白名单及长度限制。
3. `src/camc_pkg/fleet_listing.py` 优先使用完整目录摘要，不调用 `_remote_agent`
   内的逐项 `agent.status`。本机结果仍先输出，远端仍按现有规则筛选、排序。

摘要包含：`tool`、`state`、`phase`、`hostname`、`tags`，以及已有的
`name`、`status`、Node/agent 身份。均来自管理 Node 的已同步数据。
新增逐行 `summary` 对象，包含 `version: 1`、`observed_at` 和上述摘要字段；
支持的可选字段允许明确为空，
不能把“字段未知”猜成 idle/alive。`observed_at` 表示本次快照成功同步时间，
与业务活动时间分开；当前 Client 会覆盖缓存的 `updated_at`，不能把它当成
agent 最近活动时间。CLI 既有 `updated_at` 的语义不在此次优化中重新定义。

只传白名单字段；不传 env、prompt、工具参数、凭据或整个 agent 记录。
`hostname` 是 tmux owner，不能用工具执行节点替代；选路继续使用 Node ID。

## 一致性、失联与兼容

- `summary.version` 只说明该行摘要格式完整，不等于整张目录完整。
  原有 `complete`、unreachable/legacy Client 提示保留。
- 多条 Client 路径同一 `(node_id, agent_id)` 只显示一行。选择未过期、
  最近成功同步且时间有效的摘要；并列使用确定的次序，不能混拼出不存在的状态。
  不以重复目录行证明额外可达性，不放宽 Node 授权。
- 更新版 camc + 旧 Server/Client：缺少完整摘要时，保留目前共享 registry
  匹配和有界状态补查路径。混合旧版本仍可能慢，不能承诺同样性能。
- 旧 camc + 新 Server：保留原有字段和协议，新增字段可被忽略。
- 新 Client + 旧 Server：旧 Server 会裁掉扩展字段，新 camc 自然走兼容路径。
- Relay 现有 `Agent` 配置采用 `deny_unknown_fields`。摘要只扩展新版本内存
  类型和响应；不把新字段写进旧配置/旧 agents_file，避免旧程序启动失败。
- 完整摘要校验不通过则不视为快路径；缺字段与格式错误均有测试。
  整个远端不可用时，保留本机结果并明确报告 partial，不触发自动重启。

## 验收

1. 20、100、500 个完整摘要：每次 list 只有一次 discover，零次 agent.status。
2. 单个 status 仍走原有查询；列表 tag/status 过滤、字段和排序保持正确。
3. 缓存快照的更新、过期、未知状态及多个 Client 重复/冲突记录。
4. 新旧 camc/Server/Client 混合；旧严格配置解析；共享 HOME 主机不匹配。
5. 断线、慢 Client、部分目录、错误摘要、越权 Node、env/prompt 泄露回归。
6. 本机 list、JSON stdout、stderr 提示和 Python 3.6 兼容不退化。
7. 包装制品上复测，与原测量相同拓扑报告中位数、P95、发现/格式化耗时及 RPC 数。
   本机路径单独对比，不能只报全局平均。

当前健康拓扑的预期目标为约 0.5–1 秒，需制品和真实跨机验证后才能确认。
慢 Client 仍受已有目录查询期限影响；减少逐 agent 请求并不消除失联等待。

验证结果与生产基线、受控延迟测试、真实跨机隔离测试的区别见
[验证记录](testing/camc-list-all-latency-20261128.md)。这些测试不等于生产拓扑
已经升级；完整加速需要 CAMC、目录 Server 和至少一条提供完整摘要的 Client 路径。

2026-11-30 UTC 在 SITE-A046 对已安装制品的十次真实调用中，`list --all`
中位数 579.9 ms，返回 73 行；单独插桩确认一次 discover、零次 agent.status。
方法、目录不完整告警及限制见
[生产测试记录](testing/camc-list-all-production-20261130.md)。

## 推进顺序

先增加可选摘要及兼容测试，再让新版 CAMC 消费摘要，最后同步更新持有缓存的
Client。旧路径可保留用于混合部署，无需一次更新所有平台。
Desktop/Mobile 可随后提供同样摘要；其旧实现继续工作，但相关行不保证加速。
本次不同时优化 SDK 子进程、消息数据库或目录超时，以便单独验证收益与回归。
