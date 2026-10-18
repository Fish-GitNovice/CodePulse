# 会话与项目运行时

桌面端（Qt）和终端端（Textual）共用 `session.controller.SessionController`。
UI 保留输入、显示、焦点和权限确认；控制器持有对话、会话身份、上下文运行时、
文件检查点和写入器，负责消息提交、Agent 创建、回复执行与持久化收尾。
`SessionHost` 的属性只转发到控制器，不再保存另一份会话状态。
桌面的事件展示、历史操作、恢复操作和会话菜单移至 `desktop_conversations`，
通过注入控件工厂使用现有外观；主窗口保留快捷键与旧接口的转发入口。

**共用的是代码与格式，不是记录**：会话存储按客户端作用域分开，见下节。

```mermaid
flowchart LR
    Desktop[Qt 适配器] --> Controller[SessionController]
    Terminal[Textual 适配器] --> Controller
    Controller --> Agent[Agent.run]
    Controller --> Store[JSONL Writer]
    Agent --> Provider[模型 / 工具 / 权限]
    Agent --> Controller
    Controller --> Events[Agent 事件]
    Events --> Desktop
    Events --> Terminal
```

## 客户端作用域（两端记录互不出现）

`session.controller` 两端共用，但**存储根按客户端分域**：

| 客户端 | 会话存储根 |
| --- | --- |
| 终端 TUI | `<项目>/.codepulse/sessions/` |
| 桌面端 | `<项目>/.codepulse/sessions/desktop/` |

作用域由入口设定一次（`cli.main` / `CodePulseApp.__init__` 设 `terminal`，
`desktop_glass.main` / `SilverDesktopApp.__init__` 设 `desktop`），所有路径都经
`sessions.sessions_dir()` 取根，因此 `list_sessions` / `Writer` / 过期清理 /
上下文归档 / 检查点目录不必逐个调用点传参。

分域之前两端共用同一个 `sessions/`：同一个项目里终端聊过的记录会直接出现在
桌面端的「最近」列表里（反之亦然），一边的历史污染另一边的列表。分域后两端的
`*/conversation.jsonl` 扫描互不覆盖，磁盘解析缓存也按存储根分键。

**兼容口径**：终端沿用历史路径而不是改到 `sessions/terminal/`，既有的
`sessions/<id>/` 档案原地可用、不做任何迁移；作用域出现之前写下的档案都归终端，
桌面端从修复后开始只看到自己写出的会话。回归见
`tests/test_client_session_isolation.py`。

**跨进程传递**：团队功能用 `python -m codepulse --teammate ...` 起子进程
（tmux / iTerm2 pane），那条路径不经过 `cli.main` 的终端默认值。作用域因此要
显式带过去，否则桌面端派出的队员会把会话写进终端目录、出现在终端的 `/resume` 里：

- `team/pane.spawn_pane()` 在子进程命令行里追加 `--client <发起方作用域>`；
- `cli._claim_client_scope()` 在分派 `--teammate` **之前**解析该参数并设定作用域，
  然后把它从 argv 里剥掉（`member_cli` 的 argparse 不认识这个参数）；
- `sessions` 另以 `CODEPULSE_CLIENT` 环境变量作为兜底初值，覆盖没有命令行参数的
  子进程。命令行参数优先于环境变量——tmux 复用常驻 server，继承来的环境不一定
  属于发起方。两处都走白名单校验，非法值回落终端。

## 保存与恢复

- 新消息在追加时写入本客户端的 `<存储根>/<id>/conversation.jsonl`，
  写入后 flush/fsync。两端均使用这一通路，不依赖整轮成功后才保存。
- `save_session` 兼容入口也写入同一个 JSONL，以单条 `snapshot` 记录替换当前视图。
  压缩使用 `compact` 记录；旧记录和工具结果归档不被截断。
- 早期 `<id>.json` 仍可恢复。两种格式并存时比较记录更新时间，选择最新有效历史。
  第一次打开写入器会把较新的旧记录接入 JSONL，保留 JSON 文件作为备份。
- 读取容忍损坏行和崩溃尾部，并剔除没有配对的工具结果。再次打开写入器时，
  为不完整尾部补换行，让后续有效记录可独立恢复。
- 重命名保存在 `metadata.json`，不会被下一轮普通消息覆盖。
- 消息回调写盘失败时保留内存内容并记录错误；控制器在收尾或切换前重试完整保存。
  保存仍失败时向适配器报错，项目切换不能继续。

## 项目隔离

`session.projects.ProjectRegistry` 管理注册路径、配置预检和 `ProjectView` 草稿快照。
项目身份使用完整路径；注册项目不会因为数量增加而被截断。
项目切换先验证目标配置并保存当前会话，然后才改变当前项目。

`session.backends.ProjectBackend` 按项目持有子 Agent、任务管理器和团队运行时。
切换时更换通知消费者，原项目资源保留，返回时重新接入。
有后台任务时保留其模型/MCP 连接，空闲收尾或退出时关闭。
草稿快照仍只在当前进程中保存；项目列表和最近会话指针持久化到客户端设置。

## 桌面线程边界

`desktop_events` 定义具名的模型增量、阶段、权限请求、完成、错误和命令事件。
生产者使用固定 `EventSink`，捕获项目、会话、绑定代次和回合标识；
不能在异步结果返回时才读取当前窗口身份。

Qt 消费者过滤旧项目、旧绑定和旧回合事件。被过滤的权限请求会回答拒绝，避免工作
线程永久等待。项目级任务通知只绑定项目，不随每轮回复变化；回复事件绑定回合。
旧嵌入程序的元组协议仅保留在边界兼容转换中，客户端内部使用具名类型。

`session.hooks.HookBinding` 在调度时捕获 Hook 引擎及提醒队列所属的运行时，
旧 SessionEnd 的结果不再写入新项目或新会话。

## 适配器仍负责的部分

Qt 工作线程/事件循环、Textual 任务调度、各自的模型连接启动策略、设置页面和组件
绘制仍属于两端适配器。主窗口中的布局和绘制代码尚未全部拆分，这次收敛的是会话
业务与项目资源的所有权，后续组件拆分不应重新把这些状态复制到视图中。

验证覆盖客户端作用域隔离（两端记录互不出现）、旧格式迁移、损坏备份、取消、
保存失败重试、项目后台资源隔离、过期回复过滤，以及延迟 Hook 的归属。
