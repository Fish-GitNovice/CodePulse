# 原生桌面端流式渲染

> 本文记录早期 PORT-SPEC 移植；2026-10-17 的 Codex handoff 改造已取代其中的五事件
> 契约、单 16ms 定时器和批次幂等说明。当前架构与验证见 [codex-stream-rendering.md](codex-stream-rendering.md)。

桌面端保持 PySide6 原生界面，仅替换渲染层；模型请求、工具执行和归档格式不变。
移植依据为用户提供的 `D:/REA/streaming-demo/PORT-SPEC.md`。

## 三层边界

- `stream_contract.py`：五种 CanonicalEvent、Block/State 和不可变纯函数 reduce。
  字段使用规范里的 turnId、blockId、kind、buf、done 等原名。
- `desktop_stream.py`：StreamAdapter 将既有正文、思考、工具事件映射为规范事件；
  StreamRenderer 只接收规范事件。工具参数 JSON 仅在 block.stop 后解析。
- `stream_markdown.py`：增量 UTF-8 解码和保守的块边界识别。
  MarkdownStream 冻结定稿的文档范围，只追加未完成尾部。代码围栏未闭合时显示
  “输入中”，闭合时升级颜色；块尺寸、字体和边距保持一致。

`desktop_chat.py` 的实时与历史消息共用以上组件，不维护两套 Markdown 渲染器。
未闭合正文尾部在生成时以纯文本追加，段落/列表/围栏定稿后导入原生富文本。
非流式调用支持同步预览；结束事件会强制提交最后一帧。

## Qt 等价实现

- 浏览器 rAF 对应单次 16ms QTimer；现有消息队列每次 drain 合并提交，工具授权、
  完成和停止为必须先提交的边界。Qt update 再合并实际重绘。
- TextDecoder 对应 Python 的增量 UTF-8 decoder，EOF 必须 final=True 冲刷；现有
  SDK 已经提供 Unicode 的通道不会再次编码/解码，也不改动传输层。
- DOM 安全对应关闭原始 HTML 导入并过滤可执行链接。原生 QTextDocument 不运行脚本。
- CLS=0 对应高亮升级前后的 QTextBlock 几何位置和尺寸逐项相等。
- 截图一致性在固定时间戳、字体、主题和宽度下对比文档及 viewport 像素，不能靠
  忽略差异或截图容差通过。

取消映射为 phase=cancelled，保留已经收到的正文和未完成代码，追加一次中断标记；
错误状态显示错误代码和说明。两者均停止流式光标。重试 reset_text 沿用既有的重放
边界，丢弃被替代的那次尝试，避免重复文本；它不同于用户取消。

## 验收映射

`tests/test_stream_port.py` 对应规范第 6 节的全部十项：

| 规范项 | 测试 |
| --- | --- |
| 1 随机 1–8 字节切片、中文与 Unicode 完整恢复 | test_01 |
| 2 每个前缀不抛异常 | test_02_03_04 |
| 3 HTML 导出的标签开闭配对 | test_02_03_04 |
| 4 仅行首未闭合围栏显示“输入中” | test_02_03_04 |
| 5 完整事件批次重放及边界幂等 | test_05 |
| 6 已闭合或未知块拒绝 delta | test_06 |
| 7 中断保留内容，状态 cancelled，停止光标 | test_07 |
| 8 超过 10000 字的真实滚动区更新/绘制 p95 小于 1/55 秒 | test_08 |
| 9 EOF 及带换行的围栏关闭均无几何变化 | test_09 |
| 10 实时结束与历史回放的文档和像素完全一致 | test_10 |

另测帧合并、正文/思考隔离、工具 JSON 片段和可辨识错误态。

性能数值针对运行测试的机器和 Qt 平台插件，JUnit 属性记录实际字符数和 p95。
这不等于对所有硬件、远程桌面或系统繁忙情况下的实际屏幕刷新率作保证。

规范里的 cancel 到 State.phase 存在命名笔误，本实现按验收映射到 cancelled。
幂等按参考 test.mjs 的完整事件批次重放定义；契约没有事件序号，不能把正常的相同
文本增量当作重复事件丢弃，否则“哈哈”等合法输出会丢字。
