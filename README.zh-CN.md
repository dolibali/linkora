# Linkora

[English](README.md) · [完整使用指南](docs/guide.zh-CN.md) · [MIT 许可证](LICENSE)

Linkora 是一个在 Mac 上运行的 MCP 服务。你可以让 Codex 把改动交给 Claude Desktop 里的已有会话评审，也可以让 Claude 在独立的 Git worktree 中新建 Codex 会话。任务完成后，Linkora 可以通知最初发起请求的会话。

> 请让 Claude 在之前的评审会话里检查本次改动，完成后通知我。

客户端沿用各自的登录和额度。Linkora 通过标准输入输出通信，无需额外的 API Key，也不开监听端口。已激活会话的普通消息和回读走后台。部分界面操作会短暂占用前台或移动指针。

## 支持范围

| 目标 | 客户端 | 验证情况 |
| --- | --- | --- |
| `codex` | ChatGPT 桌面端中的 Codex | 已实测新建、续聊、回读、冷启动和回调 |
| `claude_manager` | Claude Manager 沙箱中的 Claude Desktop Code | 已与 Codex 双向实测。启动测试时 Manager 后台服务在运行 |
| `claude_desktop` | 原生 macOS Claude Desktop Code | 实验支持，已做模拟验证，尚未在真实客户端实测 |

Claude 仅支持本地 Code 会话。当前以 macOS 为宿主，Linux 仅用于 Manager 沙箱。Windows 和 Linux 桌面端暂未支持。

## 快速开始

1. 将项目克隆或解压到可长期保留的可写目录。需要 macOS 14+ 和 Python 3.11+，无需安装第三方 Python 包。界面操作还需要 Xcode Command Line Tools。
2. 登录两端应用。使用 Manager 时，打开管理器，将 Linkora 所在目录和必要的工作目录共享给沙箱。
3. 在项目根目录执行以下命令。

```sh
./linkora doctor
./linkora setup
```

4. **核对并执行输出的注册命令，或填写输出的 MCP 配置。** `setup` 只生成说明。已有同名服务时先核对，注册后重连两端 MCP。
5. 先说「列出对方应用的已有会话，不唤醒、不发送任务」，确认目标和权限符合预期。

如果同时装了两种 Claude，使用 `./linkora setup claude_manager` 或 `./linkora setup claude_desktop` 指定目标。Manager 只有一个账号时自动识别。多个账号时，先设置 `LINKORA_MANAGER_ACCOUNT` 为唯一账号名或 ID。移动项目或 Python 后，需要同步更新两端注册路径。

## Agent 讨论语言（可选）

默认不加语言提示。想让两端 Agent 用英语讨论，在运行 Linkora 的 Mac 上新建或编辑 `~/.config/linkora/config.toml`，在文件顶层写入

```toml
discussion_language = "en"
```

设为 `en` 后，即使用户用中文交代任务，两个方向的发送工具都会提示调用方用英语写正文和插话，接收方也会收到英语回复提示。简体中文用 `zh-CN`，繁体中文用 `zh-TW`。删除这一项即可恢复默认。两端共用这个设置，无需给工具传新参数。详见[支持的语言与生效范围](docs/guide.zh-CN.md#讨论语言)。

## 更新

从 0.9.0 起，在注册时使用的目录执行 `git pull --ff-only`。下次查询工具列表或调用工具时，Linkora 会检查本地更新。新版通过启动检查后接收新请求，正在执行的调用、排队消息和回调继续使用原版本。Linkora 不会自行联网下载更新。

**0.11.0 支持双向自动重连。** 同一安装目录和账号配置下的新连接共用本机服务。服务意外退出时，轻量代理保留客户端连接，按需恢复服务，无需重启应用或修改配置。空闲时没有心跳轮询。工作进程空闲 60 秒后释放，最后一条连接断开几秒后服务退出。

普通结果查询中断后可自动恢复。发送、插话、新建会话和补开回调都不会自动重放。若丢失回执，用原请求号调用不带 `notify` 的 `get_result` 核对状态。已启动的排队任务和回调进程继续独立运行。

旧连接下次正常重连 MCP 时启用轻量代理。若代理本身退出或客户端关闭管道，需在对应客户端重连 Linkora。共享模式使用 macOS 自带的 `/usr/bin/perl`，启动时不可用则退回单连接模式。详见[更新与回退](docs/guide.zh-CN.md#更新与回退)。

## 使用提示

- **回答技术问题**　两端都可以从 `get_result` 取得问题和选项。向同一目标调用 `send_message`，只传 `question_id` 和选项原文 `answer`。结束建议通过后台消息续聊，支持的阻塞问题通过原连接提交。涉及授权、凭据或敏感操作时交给用户。详见[双向选择题](docs/guide.zh-CN.md#双向选择题)。

- **查找目标**　`list_agents`、`list_models` 和 `list_sessions` 分别查询可用应用、模型和会话。
- **交办任务**　`create_session` 新建后直接发送，`send_message` 复用已有会话。新建 Codex 会话需要绝对工作目录，按需选择模型、推理强度、worktree 和起始分支。
- **恢复历史会话**　Claude Manager 中已激活的会话沿用原设置时直接走后台。恢复未激活的会话前，Linkora 先检查沙箱、代理和沙箱内的 TLS 连接，再通过原生链接打开原会话。恢复过程无需录屏。Claude 可能短暂前置并选中目标聊天。无法核实原会话时停止投递。[查看恢复条件](docs/guide.zh-CN.md#历史会话)。
- **插话和排队**　独立任务遇忙按顺序等待。要补充正在执行的任务，沿用同一会话，给本次消息一个新请求号，并用 `follow_up_to` 指向原请求。共享原结果和回调。Codex 可按完整会话 ID 查询 `follow_up_to`。优先通过原连接或共享 App Server 插话。连接不可用时，尝试入队一次，再通过 macOS 辅助功能操作唯一匹配的「引导」按钮。不会切换窗口或移动鼠标。若返回 `delivery=native_queue`，消息仍在排队，请勿重发。Claude 可能在下一轮处理较晚到达的补充。详见[使用指南](docs/guide.zh-CN.md)。
- **本轮需要结果**　默认不回调。发送或读取时传 `wait=120`，最多等待 120 秒。
- **查看进度**　`running` 可能附带最近的活动 `activity` 和距上次活动的秒数 `last_active_seconds`。工具执行完只代表一步结束，等 `done` 再取最终答复。缺少进度信息不能说明任务卡住了。
- **后台执行**　长任务可在发送时传 `notify=true`。若已经排队或等待超时，两个方向都能从原会话按原目标调用 `get_result(request_id="review_001", notify=true)` [补开回调](docs/guide.zh-CN.md#双向自动回调)。已完成就直接返回结果，重复申请共用一次通知。无法核实来源的旧请求仍可正常查询。
- **收到 `notification=watching`**　做完其他工作就结束本轮。通知等原会话空闲后发出，可能额外唤醒一轮。提前读到最终结果会省去尚未发出的通知。
- **避免重复投递**　投递状态不明时，用原请求号回读，勿换号重发。`done` 表示已取得最终回复，仍需核对实际执行结果。

## 使用前须知

只接入可信客户端。接收方可能在自身权限内调用工具，敏感操作由你确认。部分桌面功能需要辅助功能权限，Manager 的图像窗口还可能需要屏幕录制权限，并短暂使用系统剪贴板。请勿在任务里放密钥。

通过 Claude Manager 新建会话时，Linkora 会核对沙箱目录和弹窗里的完整路径，匹配后自动确认信任所选目录或新建的 worktree。请只选择允许 Claude 读写和执行文件的目录。其他审批仍需手动处理。

`.state/` 保存请求记录、路径和会话标识，请勿上传或分享。客户端可能保留完整聊天记录。Linkora 是独立项目，部分功能依赖客户端的本地会话格式和界面。客户端升级后建议复验，并遵守各服务的使用条款。

## 开发与测试

在安装了 Swift 和 Git 的 Mac 上运行 `python3 -B scripts/check.py`。离线检查覆盖 Python 测试、Swift 类型检查、模拟控件和文字识别，无需登录或消耗模型额度。

[工具参数与回调](docs/guide.zh-CN.md#六个工具) · [安装与排障](docs/guide.zh-CN.md#安装与诊断) · [架构与边界](docs/guide.zh-CN.md#架构与边界) · [实测范围](docs/guide.zh-CN.md#验证范围)
