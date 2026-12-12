# CAM TUI v0.1

开发分支：`cam-tui`。这是可运行的第一版，完整目标仍见 [TUI Spec](cam-tui-terminal-spec.md) 与 [本地 daemon Spec](cam-client-daemon-spec.md)。

待实现需求见 [CAM TUI TODO](cam-tui-todo.md)。

## 技术路线与当前实现

参考 Herdr 的 Rust/Tokio 后台与 Ratatui/Crossterm 交互分层，采用 Desktop 的四区布局：左上 New/Settings/Nodes，左下可筛选 agent 列表，右上 tab bar，右侧交互终端。

本仓库保留 Rust 1.71 基线，使用 Ratatui 0.24、Crossterm 0.27 和 VT100 解析器。Herdr 当前源码使用更新的 Ratatui 与 Ghostty；本版没有移植其源码或引入 Ghostty 构建链。后台仍用 tmux 托管已有工具，control mode 输出交给 TUI 解析，不嵌套显示 tmux attach 界面。

| 已实现 | 行为 |
| --- | --- |
| 本地 Rust `cam-clientd` | 每台机器/用户一份，多个 TUI 共用；退出 UI 不停止 daemon、Server 或 agent；普通状态同步默认 30 秒，修改操作立即刷新目标 Node，当前新启动的 agent 临时每 2 秒刷新，started/dead 或取消后结束 |
| Nodes | Host/Port/可选 Username/key 的 SSH 新增与重连；原生密码/口令认证、自动发现/配对；保留 Local / advanced |
| Agent 信息 | daemon 通过显式授权的 Server API 定期同步本 Node 的非敏感元数据，汇总过滤；离线标 stale，保持最后状态 |
| Agent 操作 | 创建、状态、capture、发送 prompt、stop/kill/rm、reboot；调用 Server-owned SDK，不运行 camc CLI 派发业务 |
| 终端 | 每个 agent 的 Agent/辅助 shell tabs；主 pane 固定、辅助页可新增/关闭；独立 VT/历史，颜色、UTF-8、输入、resize、选区和粘贴 |
| 多窗口 | 每 pane 一个输入 owner，其它视图只读；同 session 共享尺寸，主 pane writer 视图控制；释放或超时后交接 |
| 定时任务 | 间隔与指定 Unix 时间一次性任务；agent prompt、本机 argv 命令；持久记录、编辑、暂停/删除和运行历史 |
| Engineering loop | 固定 Node/agent 注册；目标端重查 idle，持久绑定调度 owner；忙碌/离线延后，成功触发保留 60 秒活动窗口 |
| Forwarding | daemon 内置既有 Rust relay，独立于 tab；沿用统一 message 与路由规则 |
| 健康 | IPC、调度 tick、状态同步、已认证连接/心跳；转发端到端未验证时明确显示 unknown |

TUI 的普通 prompt 与 engineering continuation 使用已有 `agent.send`，工具回答显示在交互终端。跨 agent 的 mailbox/request/reply 继续由既有 Router 与 camc SDK 管理；不能把终端内容当作消息回复协议。

## 构建与试用

```sh
CARGO_TARGET_DIR=/tmp/cam-tui-build cargo build --locked \
  --manifest-path components/cam-router/Cargo.toml --workspace --bins
```

先用两个真实的临时 shell 试界面：

```sh
python3 components/cam-router/scripts/demo-tui.py --bin-dir /tmp/cam-tui-build/debug
```

demo 使用临时 Home、Server、daemon 和 agent；`Ctrl+Q` 退出后全部回收，不读写用户原有 agent。生产 Server/Client daemon 已运行时，单实例规则可能拒绝 demo，需使用正常 Nodes 连接流程，不会停止已有服务。

正常使用：

```sh
/path/to/cam-tui
# 默认配置：$XDG_CONFIG_HOME/cam-client/<hostname>.json 或 ~/.config/cam-client/<hostname>.json
# 默认本机状态：/var/tmp/cam-client-<uid>，可在配置中指定其它私有本地目录
/path/to/cam-tui daemon status
/path/to/cam-tui daemon stop
```

本机 daemon 自动启动；默认配置按主机区分，避免共享 Home 的不同客户端共用身份。显式 `--config` 也应为每台客户端使用独立的 `client_id` 与凭据。Server 安装、版本检查与更新采用 [Server 生命周期 spec](cam-server-lifecycle-spec.md)。普通 SSH 新增/连接缺失或过旧的 Server 时自动同步配套 binary＋SDK；够新则直接配对连接。原有显式 grant 仍可使用。旧 forwarding-only grant 默认没有管理权限；不要把中继凭据升级为管理凭据。

**Settings / F3 → Appearance** 可选择 **Auto (A)**、**Light (L)** 或 **Dark (D)**，立即生效，默认 Auto。
Auto 直接使用当前终端的默认前景、背景和 ANSI 色板；无需探测、额外环境变量或启动等待。
已有手动 Light/Dark 选择保持生效；选择 Auto 可恢复跟随终端。
偏好以私有文件 `runtime_dir/ui-preferences.json` 保存，重开 TUI 后恢复；不修改共享 Client 配置，
也不需要重启 daemon 或 agent。Agents、终端默认底色和文字、菜单、Help 以及可选 Chats 使用同一主题。
工具明确输出的 ANSI/RGB 颜色保持原样；工具自身的主题仍由该工具管理。

**0.1.14 起：Settings → CAM keyboard shortcuts：On / Off**。
默认 On 保持兼容；Off 停止拦截 CAM 全局快捷键，终端中未被本地历史/选区处理的
按键交给工具。菜单、表单和 Chats 仍按焦点处理输入；管理操作保留鼠标入口。
Settings 同时提供 Help、Tool mouse passthrough 的鼠标入口。偏好与主题一起
保存在当前 Client runtime 的现有私有文件，互相不覆盖，不迁移已有偏好。
完整边界与验收见
[输入接管契约 §4.1](cam-tui-terminal-spec.md#41-全局快捷键开关与焦点规则)。
以下全局快捷键仅在开关 On 时触发；局部菜单、表单、历史和选区操作仍可使用。

Server Client grant 示例：

```json
{"client_id":"my-tui","token_file":"/private/my-tui.token","source_nodes":[],"management":true}
```

Client 配置示例：

```json
{
  "client_id": "my-tui",
  "runtime_dir": "/var/tmp/my-cam-client",
  "endpoints": [
    {"node_id":"actual-server-node-id","token_file":"/private/my-tui.token","socket":"/private/server/server.sock"}
  ]
}
```

远端 Node 将 socket 替换为长连接 command，例如 `['ssh','-T','host','/path/to/cam-server','connect','--socket','/private/server/server.sock']`（实际配置使用 JSON 双引号）。服务器进程和 token 仍各自独立配置。

## 操作

- 点击 agent 恢复其上次使用的终端；右上只显示该 agent 的 Terminal tabs。Terminal 0 固定主 pane `0.0`，`+` 新建 Terminal 1、2… 辅助 shell，辅助页 `×` 关闭 shell，`↻` 刷新 pane 列表并 flush 当前画面：detach 其它客户端，按当前 TUI 大小 resize，重新抓取画面；agent 保持运行。辅助 shell 在 Node 本机 workspace，不继承远端 LSF allocation。名称右侧 `…` 或右键提供 Settings、Stop、Remove，其余命令在 More actions。Settings 改名/tags 不重启工具。New 沿用 launcher、autorun 与隔离 home 策略；reboot 保留 ID、替换整个 session，旧辅助 shell 随之结束。
- Filters 与 Agents 是独立区域，滚轮在列表区域才滚动列表。agent 名称统一突出显示，长名称按终端宽度截断；下面一行弱化显示，左侧 `tool · status`，右侧 node 简称；状态点保留颜色。Node 有自定义简称时优先显示简称，否则将长主机名缩成 `site-a-046` 等短名。Nodes → Edit → Name (optional) 可保存简称，包括包含点号的名称；完整 Server ID 与路由不变。
- Agent 列表按最近访问降序排列：点击 agent 或切换到其 tab 会更新顺序，后台输出和状态刷新不会。访问记录按 Node＋完整 agent ID 保存在本机 Client 数据库，重开 TUI 或重启 daemon 后保留，最多保留 1000 条；未访问的 agent 按名称排列。筛选不改变访问记录，记录不回写 Server 的 agent 信息。
- New、发送 prompt 和任务表单点击 Node 选择机器。Nodes → + Add 只需 Host，Port 默认 22，Username/SSH key 可选；原生 OpenSSH 处理 host-key、密码或 key 口令，认证后自动发现/配对 Server，密码不进入 CAM 配置。缺失/旧版 Server 自动校验、安装并启动；够新且健康时不复制或重启。内部 Node ID 不需要用户填写。Local / advanced 保留旧 socket/raw 连接方式。
- New 的 Name 和 Workspace 都可选。Workspace 预填启动 TUI 的当前目录，清空也使用该目录；这是 TUI 的目录，不是 daemon 或远端登录 shell 的目录。Name 留空时使用最终 workspace 的目录名；若与当前 Client 已知 agent 重名，则使用 `目录名-2`、`目录名-3` 等首个空闲后缀，包含其它 Node 和 dead 记录。用户填写的名字保持原样。远端 Node 使用同一个绝对路径。
- Nodes 的 Connect / Disconnect 共用同一位置的按钮，按所选 Node 的连接状态切换：已连接显示 Disconnect，未连接显示 Connect；状态变化或切换 Node 时自动更新。保留 Node 配置，Disconnect 不停止远端 Server 或 agent。Connect 对 SSH Node 也会检查、补齐或更新缺失/旧版组件后连接。Sync Node 独立保留，同样检查软件，并立即刷新该 Node 的 agent 信息；已连接且无需更新时保留通道，未连接时会重新连接。普通状态同步仍按后台轮询进行。
- Nodes → **Export SSH** 将保存的 SSH 连接导出为 Desktop 兼容的 `cam-nodes.sshconfig`（OpenSSH 文本）。可选择输出路径，覆盖已有文件需确认；支持 Host 别名、HostName、可选 User、非默认 Port、IdentityFile 路径与 ProxyJump，按目标去重。本机 socket、非 SSH 以及无法转换的自定义 SSH 配置会跳过并显示数量。文件权限为 0600，不导出密码、私钥内容、CAM token 或远端启动命令，不修改 `~/.ssh/config` 或运行中的连接。
- New/run 请求交给 tmux 后即返回。qsub 在 pane 中自行等待 dispatch，排队期间保持 alive/running/initializing，不消耗 20 秒或 600 秒工具启动计时；auto 和自定义前缀都在目标端真正执行工具时才启动计时。stop/kill/rm 仍可取消等待。
- 启动欢迎页提供带颜色的操作引导；`F4` 或右上 Help 随时重开，PageUp/PageDown 浏览，Esc 关闭。包含历史、复制粘贴、退出、筛选与常用操作说明。
- `F1` New，`F2` Nodes，`F3` 全局 Settings。左侧 Node／Tool／Status 下拉菜单可组合筛选，支持鼠标或上下键＋Enter；搜索框可叠加筛选名称、ID、Node 简称或 `#tag`，Clear filters 清除全部条件。较矮窗口通过同名 Filters 按钮打开筛选面板。
- 每个菜单、表单和信息窗口保留右上角 `×` 关闭，并在底部左侧提供 `‹ Back (Esc)`，点击或 Esc 返回上一级；最外层返回主界面。Node 选择器返回时保留表单草稿，嵌套菜单也逐级返回。表单 Save 位于底部右侧，保存成功后关闭表单；校验失败保留输入、焦点和返回路径。
- 表单保持原来的两行布局：标签在上，值在下。文本输入行仅增加轻微底色，焦点稍亮；下拉项保留 `▾`，不加输入底色。不添加字段边框或占位文字。Tab / Shift+Tab 切换焦点，短窗口自动显示当前字段，最后一项 Enter 或点击 Save 提交。
- PageUp/PageDown、滚轮浏览历史；拖选后选区保留。End 或 History 提示返回实时画面。
- 左侧栏右上角 `<` 收起侧栏，终端自动占满宽度；顶部 `Sidebar >` 展开。
  `F6` 也可切换，保留筛选条件和当前终端，不重连或重启 agent。
  本次窗口内生效，重开 UI 默认展开；拖动调整宽度暂未实现。
- 全屏 TUI 显式启用配色与反显选区，即使父进程设置了 `NO_COLOR`，选区仍可见。
- Ctrl+C 有选区时复制，无选区时发送中断。松开鼠标保留 CAM 选区，不自动复制；在选区内右键也可复制。外层终端的右键菜单不认识 CAM 选区，其 Copy 可能仍为灰色。
- Linux 原生剪贴板使用 PATH 或 cam-tui 同目录中的 `wl-copy`/`wl-paste`、`xclip`/`xsel`；远端 Node 不需要这些依赖。原生剪贴板写入成功才显示 Copied；不可用时明确报错，默认不再发送可能显示成乱码的 OSC 52。
- 已确认外层终端支持时，可显式用 `CAM_TUI_CLIPBOARD=osc52 cam-tui` 允许终端剪贴板回退。该路径仅提示请求已发送，不能确认系统剪贴板已写入；不支持该协议的终端请使用原生剪贴板。
- 使用外层终端 Paste，或快捷键 On 且本地剪贴板可用时 Ctrl+V；不自动补 Enter。Off 时终端中的 Ctrl+V 传给工具。目标未启用 bracketed paste 时拒绝多行粘贴，避免直接执行多行 shell 内容。
- `F8` 显式切换工具鼠标透传；默认鼠标归 CAM。输入和 resize 由当前 writer 视图控制。
- Settings 管理任务/loop，选中后可 Edit；首版 schedule 输入正整数秒，或 `at UNIX_SECONDS`。编辑保留任务 ID、历史及暂停状态；正在执行时需等待结束再编辑。任务结果未知会保留 unknown，不自动重跑。
- 点击右下角 **Exit**，或快捷键 On 时按 `Ctrl+Q`，退出 UI 并释放输入权；正常模式 daemon、agent 和辅助 shell 继续工作。Exit 不依赖外层应用是否交付 Ctrl+Q。需要停止后台时执行 `cam-tui daemon stop`。

## 第一版边界

Nodes → **Sync Node**（Client 0.1.8 / Server 0.1.6）使用保存的连接，独立比较
Server、camc CLI、SDK 的版本并补齐缺失/旧版本，然后立即刷新所选 Node 的 agent
状态。Add Node 同样执行软件同步。保留较新版本，不重启 agent/tmux；单独 CLI
更新不重启 Server。随 Client 的 `cam-server.bundle` 同时包含 Server、camc 和 SDK。

- Agent 状态当前采用 Server 受授权快照轮询，尚不是增量事件订阅；legacy runtime/monitor 仍负责权威状态，没有迁移为 Rust 原生 monitor。
- 使用 tmux control mode，已覆盖本机 tmux 2.7；旧版缺少 bracketed-paste 状态格式时，attach 会进行有超时的只读 PTY 状态探测并回收 observer。探测失败时拒绝多行粘贴。尚无 Herdr 的原生 PTY/Ghostty、图像协议或完整现代终端协议覆盖。
- 终端 pane 管理需要 Server 0.1.2+ 和匹配 SDK，旧 Server 仍可打开 Agent 页。每个 pane 允许一个管理 Client 的 control attachment，同 daemon 多视图共享。tmux 2.7 的同 session 窗口共享尺寸；不同 Client 的同 pane 只读 attach 与主动抢占尚未实现。
- 新 attach 获取至多 2000 行 tmux 历史；daemon 输出缓存 1 MiB，冻结视图的待显示输出有上限。检测缺口/超限会明确要求重同步，不保证无限历史。
- 本机 X11/xclip 的真实剪贴板已单独验证；OSC 52 与其它外层终端/SSH 的剪贴板支持仍需分别验收，headless PTY 测试不能代替它们。
- 暂不支持每日/完整 cron 表达式、自动目标完成判定、自动重启 dead agent、跨 daemon 自动转移 loop owner。当前 legacy monitor 与非 Server 输入之间仍有原有竞态；不声称实现全局原子 idle gate。
- 转发健康检查目前依赖真实认证连接、心跳及路由状态；未增加生产端到端主动 probe。没有验证证据时显示 unknown。
- 本机命令保存退出结果，stdout/stderr 暂不提供完整日志浏览。任意远端 shell 不属于管理 API。
- TUI 后端 SDK 兼容仍需要 Python/tmux/tool；Rust UI/Router 静态构建不意味着已有 camc 后端也已重写为 Rust。

## 验证

```sh
cargo test --locked --manifest-path components/cam-router/Cargo.toml --workspace
cargo build --locked --manifest-path components/cam-router/Cargo.toml \
  --workspace --bins --examples --features cam-tui/test-harness
CAM_ROUTER_BIN_DIR=/path/to/bins \
CAM_CLIENT_TEST_DAEMON_BIN=/path/to/bins/examples/router_test_client python3 -m unittest discover \
  -s components/cam-router/tests -v
PYTHONPATH=src python3 -m pytest tests/test_cam_server_management.py tests/test_cam_server_protocol.py -q
```

UI 验收测试另需安装 `components/cam-router/tests/requirements.txt` 中的开发依赖。原生剪贴板用例还需显式设置真实 `DISPLAY`，必要时用 `CAM_TUI_E2E_CLIPBOARD_BIN_DIR` 指定本机 helper 目录；缺失时该用例会跳过，不等于通过。

真实进程测试使用隔离 Home、生产协议、独立 Server/daemon、tmux 和实际 PTY；不会操作现有用户 agent。跨物理机器、完整 Claude/Codex/Herdr 对照交互与系统剪贴板验收需单独记录，不能由这些测试代替。
