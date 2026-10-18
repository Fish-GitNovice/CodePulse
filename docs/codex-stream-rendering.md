# Codex 对话展示改造

依据 `D:/REA/codex-adapter/CODEX-HANDOFF.md`，在现有 PySide6 对话界面内完成改造。
改代码前已生成 schema，版本和字段差异见 `schema/README.md`。

## 边界

- `stream/canonical.py`：交接文件指定的十种 CanonicalEvent，唯一公开事件契约。
- `stream/adapt.py`：纯函数 adapt，不修改输入，不使用 Qt、网络、时钟或计时器。
  终态命令输出扣除已收到前缀；计划状态、标题和用量均按本地 schema 转换。
- `stream/reduce.py` / `stream_contract.py`：不可变纯 reducer。output/diff 追加，title/status
  覆盖；size=0 的结算帧保留已有用量。旧五类 block 事件仅兼容旧测试/嵌入端回放。
- `desktop_stream.py`：把现有 Python 模型事件也接到公开契约，负责解码、调度和提交。
  原生工具参数等展示元数据由接收器保存，不往 CanonicalEvent 增加协议外字段。
- `render/batcher.py`：10ms 合并窗口，再安排不超过 60Hz 的 Qt 帧回调，Qt update 合并重绘。
  生产队列 drain 不再 flush；非生成状态的历史/预览可以同步提交。
- `render/typewriter.py`：每帧 shown += max(1, ceil(backlog / 8))，无固定每字延迟。
- `stream_markdown.py`：行首围栏 `re.compile(r'^```', re.MULTILINE)` 等价于 `/^```/gm`。
  MarkdownStream 冻结闭合段落和围栏，仅增量更新未闭合尾部。

幂等以**同一次交付的事件身份**为准：重复传同一事件对象直接返回原 State；两个独立的
相同内容 delta 都保留，例如“哈”+“哈”。JSON-RPC 增量通知没有事件序号，不能靠文本哈希
判断跨连接重放。需要可靠重放时，接收器必须提供稳定交付身份。

## 五类原生组件

ChatTranscript 对应 MessageList，ChatMessage 负责正文；ThoughtBlock 为可折叠思考，
ToolRecord 为工具卡，PlanCard 为计划，PhaseBar 为底部转圈、文字扫光、阶段和耗时。

正文默认 15px，按后续要求收紧为 97% 字距、约 1.45 行高、段距 8px，用户既有字号偏好仍有效。
流式尾段、最终 Markdown 和用户消息使用一致的正文间距；代码保留等宽字距。
按 `C:/Users/admin/Desktop/逆向/workbuddy-stream/index.html` 的最新参考调整原生展示结构：
思考采用 13px/20px、4px 左侧描边、200px 高度上限；真实推理到达时展开，正文到达时
收起，可手动重新展开。字数放在提示与无障碍描述中，避免标题堆叠状态文字。
思考也使用冻结段落与增量尾部，在转入正文及完成时解析尾段 Markdown。
输入框与消息共享居中的阅读区域：通常占聊天可用区域的 68%，宽屏上限为 920px。
窗口缩小时同步收窄，常规最小宽度为 560px，空间不足时按滚动条与边距预留继续收窄。
用户消息右对齐；按后续截图反馈，将原先无边框的 14% 蓝色底改为带 1px 渐变描边的
中性玻璃底，深色为灰蓝、浅色为浅灰蓝，背景 alpha 直接对应气泡不透明度设置（默认 50%）。
文字不随底色变淡；按最新反馈将四角统一为 12px，消除右上角偏方导致的不对称观感。
单行用户消息按实际字形边界做视觉居中，补偿全角标点的侧留白；保留完整字符占位宽度，
避免末尾标点被挤到下一行。多行、长消息和带图片的消息继续左对齐排版。
按后续要求取消助手头像及其左侧占位。
工具卡保留 7px 蓝/绿/红状态点、中文名称与分类，使用带细边框的单行摘要，点击才展开
参数和输出，工具开始不自动展开 JSON；用户手动展开的记录在更新时保留其选择。
代码卡深底、语言标签、复制、10px 圆角。
按用户反馈移除正文及推理文本的流式光标绘制、525ms 闪烁重绘，并关闭只读正文的原生光标。
原交接文件的光标要求被本次去除白杠的要求取代；内部流状态仍在积压显示完后用 250ms 收尾，
取消/错误立即结束收尾。按用户后续要求，
回答结束后工具和思考过程整体默认收起，通过“已处理”入口展开查看；延迟提交不会自动
重新展开。回答正文独立于过程区，工具开始或结束都不会清空、移入过程区；历史恢复
同样保留带工具调用消息的正文。仅粘底时自动跟随，按用户后续要求移除“回到底部”按钮。

过程组位于正文之前，运行中只展示思考与工具摘要；完成摘要只在结束后出现，无耗时
也无过程的空轮次不显示“已处理 0s”。正文底部保留唯一阶段条：14px/2px 转圈（0.8s）
与文字扫光（2.2s），直接使用真实阶段文案；结束停止计时器并显示原有时间与复制操作。
保留用户现有壁纸、主题、字号、收紧的字距行距、居中输入框和用户气泡，不复制网页演示控件。

后台 TaskNotice、模型 notice 归入过程记录，无当前回复时使用状态栏。它们不会新建
普通文本回答并抢占 `transcript.current`。独立命令结果和异步助手消息展示后恢复原流式
回答目标；团队继续执行直接创建正常助手回复。结束时清理所有仍运行的过程面板，避免
残留“等待模型响应”计时。此路由问题正是后台通知之后 Markdown 原样打印、旧等待行
长期残留的原因之一。

移除过程面板里固定 1px 高的全宽分隔控件，避免流式输出时在背景图上出现浅色横杠。
复发排查发现另外两处白线：ChatTextBrowser.paintEvent 额外绘制的末尾光标，以及
Qt 导入 Markdown 分隔符产生的 BlockTrailingHorizontalRulerWidth。前者已移除绘制和
闪烁计时器；后者在导入段落格式时清除，使用空白间隔，覆盖流式冻结片段及历史恢复。
tests/test_stream_paint.py 直接抓取原生视口像素检查换行、暂停和分隔符，再用实际帧计时器
验证多批文字在结束通知提前到达时仍逐步显示，完成后正文保留。代码围栏中的字符不变。
连接、等待和执行工具直接显示各自状态；不再统一添加“思考中”前缀，思考块只展示实际推理。
每帧 Markdown 尾段的删除、插入和格式设置置于同一个 QTextCursor 编辑块内，避免 Qt
在中间的空段落上完成布局，导致最终正文仍存在却没有可绘制行。回归测试同时检查文本、
可见性、QTextBlock 几何及行数，覆盖完整桌面事件队列的收尾和历史恢复。

Qt 没有 DOM/rAF/TextDecoder/浏览器 CLS；对应 PreciseTimer 帧回调、增量 UTF-8 decoder
（EOF final=True）、逐个 QTextBlock 位置和尺寸完全相等。55fps 按更新/滚动/绘制耗时
p95 <= 18.18ms 验证，不等于对实际显示器或全部硬件刷新率的保证。

## Codex 接入

transport/codex_client.py 管理 QProcess、初始化、JSONL、请求超时、审批和 EOF。
支持明确路径、CODEPULSE_CODEX、npm 的 codex.cmd/ps1；优先原生 exe，后备 Node +
codex.js，不用 shell 执行 cmd。宿主使用 `transcript.bind_codex(client, thread_id)` 绑定
已有 app-server 后端；client 提供 start/start_thread/start_turn/interrupt/close。

本仓库实际后端是自己的 Python Agent/provider，并非交接文件假定的 Codex 后端。
按“不改后端”要求保留现有调用、执行、存档和 provider 配置；Codex 通道作为可用的
传输/界面接入边界，没有静默切换用户后端。

命令/文件审批使用非阻塞原生对话框；无处理器、未知方法、超时或暂不支持的表单、
用户输入、扩展权限等回调会拒绝/负应答，避免悬挂，不会默认批准。进程退出、协议错误、
超时和 error 通知可见；按 threadId/turnId 隔离；turn/started 立即反馈，600ms 无增量时
合成 model_requesting。client 是 QObject，宿主关闭时调用 close。

## 验证

```powershell
.venv/Scripts/python.exe -m pytest tests/test_codex_handoff.py tests/test_stream_port.py tests/test_desktop_thinking.py tests/test_message_footer.py tests/test_code_card_layout.py tests/test_message_content_layout.py -q --junitxml=.codepulse/codex-handoff-results.xml
```

新增测试按交接文件八项验收编号。JUnit properties 保存源事件帧数、提交数、首字耗时、
滚动 p95、代码位移和光标收尾耗时。另校验 schema fixture、审批应答、UTF-8 切片、
工具快照去重、零用量帧、600ms 阶段和思考折叠。

断网验证使用 schema 合法网络错误注入和真实子进程 stdio 中途断开，未关闭系统网络。
真实本机 Codex 另做 initialize/initialized 握手和正常退出，不发送模型请求或修改账号。

最新参考改造：`191` 项流式/界面回归和 `57` 项命令/通知测试通过；结果分别为
`.codepulse/workbuddy-results.xml` 与 `.codepulse/workbuddy-command-results.xml`。
`scripts/preview_desktop_reply.py --theme dark`（或 `light`）经真实桌面事件队列回放，
不调用模型，设置写入临时副本；输出 thinking/busy/details/complete/history 原生截图至
`.codepulse/ui-preview/reply-presentation/<theme>/`。
