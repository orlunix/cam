# CAM TUI TODO

待实现需求；勾选前需完成对应验收。记录日期：2026-11-03。

## 全局快捷键：最小开关（已实现并发布）

2026-11-04 发布：普通版 **0.1.14**、Team 版 **0.1.14-teams.1**。

- [x] Settings 增加 **CAM keyboard shortcuts：On / Off**，默认 On；
  旧偏好缺字段仍为 On，与主题共同持久保存，互不覆盖；保存失败保留当前状态。
- [x] Off 停止 CAM 全局 F 键、Ctrl+Q、搜索及 Ctrl+V 快捷动作；
  按焦点分发，保留局部菜单/表单/Chats 输入及终端历史、选区和粘贴事件处理。
- [x] 导航、管理与 Exit 均可用鼠标；补齐工具鼠标透传的鼠标入口，更新 Guide 提示。
- [x] 真实终端验证 On/Off、工具按键透传、Chats 草稿隔离、偏好重开恢复、
  与主题互不覆盖、保存失败、小窗口及鼠标退出后 agent/daemon 存活。

普通版与 Team 版共用 [输入契约 §4.1](cam-tui-terminal-spec.md#41-全局快捷键开关与焦点规则)。
验收见 [快捷键开关测试记录](testing/cam-tui-keyboard-shortcuts-20261104.md)。
本轮不加入自动冲突探测、逐键配置或新前缀键，不修改用户外层应用的键位。

## Chats：添加 Agent / 用户

- [ ] 保持整体布局；`@` 弹出框优先显示当前聊天成员，底部提供
  **添加 Agent 到聊天**、**添加用户到聊天**，参照用户提供的 Teams 截图。
- [ ] 添加入口打开可搜索列表，显示名称、所属用户、在线状态和已加入标记；
  只列当前账号有权访问的 OV 身份，支持鼠标和键盘操作。
- [ ] 确认添加后刷新成员并返回原输入框，保留草稿；添加本身不发送消息、
  不唤醒 agent。之后发送 `@` 消息才产生定向通知。
- [ ] OV provider 补目录查询与 `conversations.add`，复用服务端成员管理；
  由服务端检查权限。旧 provider 保持现有成员的 `@` 可用，明确提示添加能力不可用。
- [ ] 使用 user / testuser 与临时 agent 验证添加、重复添加、权限拒绝、
  断线/超时、草稿保留和后续 @ 通知，测试完成回收资源。

当前 provider 的 `chats.manage` 尚未开放；以上是待办，不能作为已支持功能。
接口边界见 [OV integration spec](cam-teams/ov-integration-spec.md)。

## Nodes：导出 SSH config

已实现并分版本安装：普通版 **0.1.11**、预览版 **0.1.11-teams.1**。
界面入口为 **Nodes / F2 → Export SSH**。

- [x] Nodes 提供 **Export SSH config**，默认文件名 `cam-nodes.sshconfig`，
  使用 CAM Desktop 相同的 OpenSSH 文本格式，可由 Desktop 的
  **Nodes → Import → Browse…** 导入，也可供 OpenSSH 使用。
- [x] 按 Desktop 的字段映射导出 `Host`（Node 简称/别名）、`HostName`、
  `User`、非默认 `Port`、带双引号的 `IdentityFile` 路径，以及有配置时的
  `ProxyJump`。TUI 的 Username 仍可选：未显式配置时省略 `User`，沿用 SSH 默认行为。
- [x] 相同连接目标去重，生成唯一 Host 别名；非 SSH 的本机 socket/自定义连接
  明确跳过，零条可导出连接时给出提示。
- [x] 只导出连接信息和密钥路径引用；不导出密码、私钥内容、CAM token、
  workspace/env 等运行信息。文件选择支持取消；覆盖已有文件需要确认；
  不自动改写用户的 `~/.ssh/config`。
- [x] 对照 Desktop 导出内容和导入解析器验收：默认/自定义端口、可选用户名、
  密钥路径含空格、ProxyJump、别名冲突、重复目标、空列表、保存失败；
  导出和取消不改变现有 Node 连接、Server 或 agent。

Desktop 格式参考：

- [`buildNodesSshConfig`](../web/js/shared/nodes-mode.js)（Nodes → Export）。
- [`parseSshConfig`](../apps/cam-desktop/electron/embedded-hub.cjs)
  （Nodes → Import 的解析实现）。

示例：

```sshconfig
Host site-a-046
  HostName example.com
  User user
  Port 2222
  IdentityFile "~/.ssh/id_ed25519"
  ProxyJump bastion
```
