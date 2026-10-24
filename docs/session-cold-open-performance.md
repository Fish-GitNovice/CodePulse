# 长会话首次打开：源码参考与性能验证

本次针对应用重新启动后，第一次点击历史会话的耗时。Agent 调用 `read` 读取项目文件是另一条路径。

## 成熟项目的具体做法

以下直接核对项目源码；固定提交便于复查，没有把单纯提高磁盘缓存命中率当作界面优化。

### OpenCode

核对提交：`3fda0e39a494c58f7866128067b637a540541434`。

- [timeline/virtualizer.tsx](https://github.com/anomalyco/opencode/blob/3fda0e39a494c58f7866128067b637a540541434/packages/app/src/session/timeline/virtualizer.tsx#L93)：区分冷启动时的底部定位，保存已有行高和工具展开状态；通过范围提取器控制实际创建的行。普通范围使用少量额外行，冷启动范围还会区分轻量尾部和重内容。
- [timeline/virtualizer.tsx 的滚动补偿](https://github.com/anomalyco/opencode/blob/3fda0e39a494c58f7866128067b637a540541434/packages/app/src/session/timeline/virtualizer.tsx#L364)：补入前面的内容或行高发生变化时补偿滚动位置，避免阅读位置跳动。
- [timeline/cache.ts](https://github.com/anomalyco/opencode/blob/3fda0e39a494c58f7866128067b637a540541434/packages/app/src/session/timeline/cache.ts#L15)：按会话保存有限数量的页面，未选中的页面保留自己的输入，切换工作区时清理。这是进程内页面复用，不代表重启后的控件仍然存在。

### Cline

核对提交：`1619168bdeb570aa233d0f0a9af1d332d83a2816`。

- [MessagesArea.tsx](https://github.com/cline/cline/blob/1619168bdeb570aa233d0f0a9af1d332d83a2816/apps/vscode/webview-ui/src/components/chat/chat-view/components/layout/MessagesArea.tsx#L240)：使用 Virtuoso 管理消息列表，首次定位到末尾，并配置额外渲染范围来减少折叠时的跳动。不能据此简单断言它永远只创建一屏内容，源码里的额外范围也有针对尾部跟随的特殊处理。
- [useScrollBehavior.ts](https://github.com/cline/cline/blob/1619168bdeb570aa233d0f0a9af1d332d83a2816/apps/vscode/webview-ui/src/components/chat/chat-view/hooks/useScrollBehavior.ts#L201)：按消息索引定位；展开内容时保护用户主动阅读的位置，区分自动跟随和用户滚动。
- [MessagesArea.tsx 的首次挂载说明](https://github.com/cline/cline/blob/1619168bdeb570aa233d0f0a9af1d332d83a2816/apps/vscode/webview-ui/src/components/chat/chat-view/components/layout/MessagesArea.tsx#L108)：明确指出虚拟列表第一次测量和绘制也需要多个帧，对空列表的等待提示设置轻量路径。这是发送新任务时的措施，不能直接当作历史会话冷打开的实现照搬。

共同可借鉴的方向是：把会话数据与昂贵界面控件分开，只为当前展示的内容支付排版成本，并独立保护滚动位置。框架和具体 API 不适合直接移植到本项目的 PySide6 界面。

## 本项目实测发现

测试使用图书管理系统已有长会话的隔离副本：约 413 KB、146 条档案记录。原档案、用户偏好和用户缓存均未修改。

优化前带 cProfile 的采样中，首次显示约 2731 ms，其中读取档案约 31 ms。隐藏首屏的准备过程重复构建了两遍窗口；最终页面只有 8 条聊天行，却提前创建了 47 个工具控件和 50 个思考控件，以及多段过程叙述浏览器。

已有的后台读取、磁盘解析缓存、页面分页和进程内页面缓存无法消除这些控件在重启后第一次打开时的创建成本。

## 本次实现

1. 历史回合先归并完整的语义事件，再一次性投影其可见正文；不再把恢复记录逐条当作实时生成来排版。
2. 已完成回合的折叠工具、思考和工具前叙述保留在完整事件模型中。首屏只显示最终正文和完成摘要，展开内部过程时才创建对应控件。
3. 摘要里的操作类别、耗时、思考标记仍然可见；刷新复制按钮、切主题、记住页面状态不触发隐藏控件创建。
4. 沿用现有分页、首屏填充、后台加载、取消过期请求和滚动定位；没有退回先显示一条尾消息、稍后再补齐首屏的做法。
5. 实时生成路径保持原有流式行为。需要复制、展开完整回复或访问具体工具记录时，仍能取得原始完整内容。

本次是历史回合内部的按需控件创建，不宣称已经把整个 Qt 消息列表改造成完整虚拟列表。

## 独立进程对照

关闭性能采样，各运行 3 次；每次创建新进程和空的隔离缓存，通过侧栏点击路径，测量到目标会话视口实际绘制。`--eager-history` 仅是基准程序的对照开关，关闭本次历史回合延迟投影，不是产品设置。

| 指标 | 提前创建隐藏控件 | 按需创建隐藏控件 |
| --- | ---: | ---: |
| 第一次显示，样本 1 | 2159 ms | 416 ms |
| 第一次显示，样本 2 | 2300 ms | 406 ms |
| 第一次显示，样本 3 | 2238 ms | 400 ms |
| 第一次显示，中位数 | 2238 ms | 406 ms |
| 首屏工具控件 | 47 | 0 |
| 首屏思考控件 | 50 | 0 |
| 首屏聊天行 | 8 | 8 |
| 完整档案记录 | 146 | 146 |

该样例中位耗时减少约 82%。这是当前机器、窗口尺寸和档案的结果，不是所有会话的固定保证；操作系统文件缓存不在本次清理范围内。档案解析阶段仍会还原完整模型，特别大的档案还可能需要进一步分页读取数据。

## 复测

使用 `scripts/bench_cold_session_open.py`，每次独立运行都会复制指定档案并隔离偏好、项目和缓存。

```powershell
.venv/Scripts/python.exe scripts/bench_cold_session_open.py '<conversation.jsonl 的完整路径>' --output .codepulse/ui-preview/session-open/deferred
.venv/Scripts/python.exe scripts/bench_cold_session_open.py '<conversation.jsonl 的完整路径>' --output .codepulse/ui-preview/session-open/eager --eager-history
```

需要定位 GUI 函数耗时时追加 `--profile`，会生成 `gui.prof` 和 `profile.txt`；带采样的耗时不要与不带采样的耗时混为一组对照。

回归重点包括：首次绘制前首屏完整、之后不自行跳动；工具/思考按原顺序展开；错误状态、原时间和耗时不变；长回复全文、复制、主题切换及页面缓存复用正常。

验证结果：200 项会话、流式渲染、过程时间线及滚动相关测试通过；另外 6 项附件、消息复制、编辑重发及历史过程恢复测试通过。编辑重发测试的轮询改为释放 Python 线程锁并处理 GUI 事件，避免测试循环阻塞后台请求线程；产品请求逻辑未因此调整。
