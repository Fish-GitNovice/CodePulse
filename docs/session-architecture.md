# 会话与项目运行时

桌面端（Qt）和终端端（Textual）共用 `session.controller.SessionController`。
UI 保留输入、显示、焦点和权限确认；控制器持有对话、会话身份、上下文运行时、
文件检查点和写入器，负责消息提交、Agent 创建、回复执行与持久化收尾。
`SessionHost` 的属性只转发到控制器，不再保存另一份会话状态。
桌面的事件展示、历史操作、恢复操作和会话菜单移至 `desktop_conversations`，
通过注入控件工厂使用现有外观；主窗口保留快捷键与旧接口的转发入口。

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

## 保存与恢复

- 新消息在追加时写入 `<project>/.codepulse/sessions/<id>/conversation.jsonl`，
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

验证覆盖跨客户端续聊、旧格式迁移、损坏备份、取消、保存失败重试、项目后台资源
隔离、过期回复过滤，以及延迟 Hook 的归属。
