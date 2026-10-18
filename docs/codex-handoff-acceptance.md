# Codex 对话界面改造验收

> 后续修正：按用户要求移除了头像及“回到底部”按钮。回答正文始终保留在回答区，
> 不再在工具出现时移入可折叠过程区；已同步修复历史恢复。过程记录在回答结束后默认收起。
> 2026-10-18 再次执行以下八项验收，并修复白色横杠、正文布局空白和不准确的思考提示。
> 按后续要求保留字号，将正文字距收紧为 97%、行高约 1.45 倍、段距 8px，列表间距同步减少。
> 白杠复发后增加像素复现：删除流式光标绘制与闪烁重绘，关闭只读正文原生光标，
> 清除 Markdown 全宽分隔线格式；分隔符以空白间隔展示。第 6 项按用户后续要求调整。
> 最新参考：`C:/Users/admin/Desktop/逆向/workbuddy-stream/index.html`。
> 已调整为正文前的思考/工具过程组与底部单一生成状态，完成后折叠；保留现有壁纸及输入框。

2026-10-17，本机 codex-cli 0.161.0。在修改应用代码前已执行：

```powershell
codex app-server generate-json-schema --out ./schema
```

本地 schema 确认为 84 个通知、104 个请求方法、10 个服务端回调。
实现沿用本项目 PySide6 原生界面。现有 Python Agent/provider 后端保留；另提供可绑定
现有对话界面的 Codex stdio 客户端，不静默替换模型配置。

## 八项逐条结果

| 项 | 标准 | 自检结果 |
| --- | --- | --- |
| 1 | 300 字以上回答，提交次数小于源事件帧数的 1/3 | 通过：1200 字自然语言测试文本，1200 个源帧，64 次渲染提交（阈值 400） |
| 2 | 首 delta 到首字不超过 100ms | 通过：24.312ms |
| 3 | 长回答滚动至少 55fps | Qt 等价验证通过：13980 字，更新/滚动/绘制 p95 为 13.807ms，等效 72.43fps |
| 4 | 代码围栏闭合高亮不跳动，CLS=0 | Qt 等价验证通过：带换行、不带换行两种闭合，所有 QTextBlock 位置与尺寸逐项完全相等，位移 0 |
| 5 | 向上阅读不被新内容拉回底部 | 通过：增量及新助手条目到达后滚动值保持；按后续要求无“回到底部”按钮 |
| 6 | 原要求：流结束后光标 200–300ms 收尾；后续要求：去除流式白杠 | 已按后续要求改为全程不绘制光标，浅深主题像素检查通过；内部流状态在积压显示完后 264.274ms 收尾，错误/中断立即停；可见阶段条随完成隐藏 |
| 7 | splitStable、reduce 幂等、工具更新 merge 单测 | 通过：行内三反引号、每个交付事件重复输入、独立相同文本不丢字、工具输出追加且状态/标题覆盖 |
| 8 | 断网后有可见错误，不静默挂住 | 模拟断网通过：schema 合法网络错误注入、阶段收尾期间网络错误、真实 stdio 子进程断开均显示错误且结束忙碌状态 |

## 验证边界与证据

- Qt 不是浏览器。第 3 项测原生更新与绘制耗时的 p95 帧预算，不宣称已测得显示器真实刷新率；
  第 4 项比较原生布局几何，没有伪造浏览器 CLS 值。
- 第 8 项没有关闭用户机器的系统网络，也没有调用真实模型制造外网中断。
- 第 1 项的“帧”指源增量事件帧；计数为实际渲染提交次数，不把阶段点重绘混入数据提交数。
- reducer 去重使用同一交付对象身份。Codex JSON-RPC delta 没有事件序号，不按文本去重，
  也不承诺跨连接重新反序列化后可识别重复通知。详见 codex-stream-rendering.md。
- 本轮 191 项相关回归、57 项命令和通知测试通过，包括原八项验收（第 6 项已按后续要求调整）、
  视口像素检查、实际帧计时器逐段展示、有效绘制行检查及字号设置验证。
- 本机真实 Codex 完成 initialize / initialized 握手并正常退出，未发模型请求。
- 工具审批的 8 类负应答已按对应 response schema 校验；没有自动批准。

本轮回归命令：

```powershell
.venv/Scripts/python.exe -m pytest tests/test_desktop_process.py tests/test_desktop_thinking.py tests/test_codex_handoff.py tests/test_stream_port.py tests/test_stream_paint.py tests/test_message_footer.py tests/test_message_content_layout.py tests/test_code_card_layout.py tests/test_transcript_restore_batch.py -q -o junit_family=xunit1 --junitxml=.codepulse/workbuddy-results.xml
.venv/Scripts/python.exe -m pytest tests/test_desktop_commands.py -q --junitxml=.codepulse/workbuddy-command-results.xml
```

本轮结果：`.codepulse/workbuddy-results.xml`、`.codepulse/workbuddy-command-results.xml`。
并行运行两个桌面测试进程时首次长回答 p95 为 27.373ms，未达目标；随后单独运行
37 项验收为 9.463ms，完整 191 项单进程回归为 13.807ms，均通过。未修改阈值或减少样本。
可复现新版原生界面：`scripts/preview_desktop_reply.py --theme dark`（或 `light`）。
截图位于 `.codepulse/ui-preview/reply-presentation/<theme>/`；检查了实际思考、工具摘要、
手动展开、完成折叠与完成后重新展开，正文始终独立显示。未调用真实模型。

## 模型回复混乱的修复

- 后台通知曾创建 literal 助手行并替换当前回答目标；后续文本因而跳过 Markdown 渲染。
  通知现在进入过程记录或状态栏；独立命令/异步助手消息恢复原流式目标，团队继续回复
  不再插入一条假的团队通知回答。结束时所有运行中的过程面板都停止计时。
- 运行时思考与工具摘要位于正文之前，思考到达时展开、正文到达时收起；工具参数/JSON
  不自动展开，结束后整体折叠。后台通知、原始工具输出不会混进回答正文。
- 底部仅一个转圈和扫光阶段条；只有实际推理时显示“思考中”，不会给连接、工具执行
  和生成正文附加该前缀。无耗时且无过程的空回复不显示“已处理 0s”。

## 横杠与正文空白的复现和修复

- 上轮删除 ActivityPanel 内固定 1px 高的 QFrame 分隔控件，但未覆盖其余绘制路径。
- 本轮原生逐帧画面可复现末尾光标，以及 Markdown `---` 导入后的整行白线：
  前者由 ChatTextBrowser.paintEvent 显式绘制；后者由 QTextBlockFormat 的
  BlockTrailingHorizontalRulerWidth 绘制，采用正文颜色，在深色主题为白色。
  已移除光标绘制与闪烁计时器、关闭 Qt 原生光标，并在 Markdown 格式化时清除分隔线属性。
  修复前新增 4 个浅深主题用例全部失败；修复后像素、实际计时器分批展示共 6 个新用例通过。
  对照画面：`.codepulse/stream-stroke-before.png`、`.codepulse/stream-stroke-after.png`。
- 正文空白可在历史恢复和完整桌面事件队列收尾中复现：文本、尺寸、可见性都正常，
  但 QTextBlock 布局行数和几何高度均为 0，因而没有文字可绘制。将 Markdown 尾段的
  删除、插入及格式设置放入一个 QTextCursor 编辑块后，复现用例恢复有效布局。
  使用旧会话只读回放，先前空白的回复已重新可见；未调用模型或修改会话存档。
- 连接、等待和工具执行使用各自状态，不再统一添加“思考中”；实际推理仍由思考块展示。

![浅色原生界面](images/codex-stream-light.png)

![深色原生界面](images/codex-stream-dark.png)
