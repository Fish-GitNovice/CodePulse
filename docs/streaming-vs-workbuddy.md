# CodePulse 流式管线 ↔ WorkBuddy 对照

> 对照对象：本仓 `src/codepulse/` 的桌面链路（`streaming-pipeline-map.md` 所述）
> 与 WorkBuddy 5.8.6 渲染层（`D:\workbuddyai\resources\app.asar.unpacked\renderer\assets\`）。
> 结论基于代码，不含"感觉"。

---

## 0. 一句话结论

**你的管线比它严谨，它的观感比你好。** 差距不在架构，在三个具体选择：

| # | 差异 | 你的选择 | 它的选择 | 谁更对 |
| --- | --- | --- | --- | --- |
| 1 | 打字机 | 追赶式，`backlog/8`，桌面不可关 | **没有** | 它对（但要看你想要哪种观感） |
| 2 | Markdown 尾段 | 冻结已完成段落，尾段**纯文本**（`**`、`-` 原样可见） | 每个块**全量 parse**，永远带样式 | 各有代价，你有更优解 |
| 3 | "仍在生成"的线索 | 阶段条扫光（在过程区） | 阶段条扫光 + 页脚转圈，正文不表态 | 基本持平 |

其余差距（40ms 泵、工具 JSON 直出、超时预算）是**参数和细节**，不是设计问题。

---

## 1. 逐层对照

| 层 | CodePulse | WorkBuddy | 评价 |
| --- | --- | --- | --- |
| 协议 | 自建 `llm/*` 事件族，Anthropic/OpenAI 双协议 | ACP 协议帧 | 你更干净 |
| 归约 | `stream_contract.reduce()` 纯函数、按交付身份去重、可回放 | `appendAgentContentChunk()` 直接改 store，`assistantWriters` 记段索引 | **你明显更强**（幂等、可测、可回放） |
| 分段 | 规范 `Block`，工具/提示出现即换 `blockId` | 同思路：类型切换才开新 segment | 持平 |
| 跨线程 | worker 线程 + `queue.Queue` + **40ms GUI 泵** | 主进程 IPC → 渲染进程 store | 你的首字固定多 ≥40ms |
| 合批 | 10ms 窗口 + 距上帧 ≥16.7ms | 无固定泵，靠 React 调度 | 你更可控，它更"即时" |
| 增量渲染 | `stable_cut` 冻结 + 尾段纯文本增量 | 每块全量 `react-markdown` + `React.memo` | 见 §2.2 |
| 动效 | 打字机追赶 + 阶段条 2.2s 扫光 + ThinkingLabel 1.8s | 扫光 `background-position 200%→-200%` 2.2s linear + 14px 转圈 | 参数几乎一样 |
| 收尾 | 250ms settle → `stream.finish()` 定稿 | 无 settle，`state=completed` 直接换页脚 | 你的更稳 |
| 恢复 | 同一管线，`live=False` | 同一组件，`state` 不同 | 持平 |
| 测试 | 像素级 + p95 + 幂等 + 零位移 | 无（闭源） | **你明显更强** |

---

## 2. 三个决定性差异

### 2.1 打字机：它根本没有，你有且关不掉

**它这边**：`contexts-ZnvOifDf.js` 里 `typewriter` 只出现在埋点 `ce-typewriter`，是个 2s 诊断窗口：

```js
recv / recvTextLen      // 收到几个 chunk、多少字
enqueue / drop{原因}     // 入队几个、丢几个
startTextLen → storeTextLen   // 这 2s 真正落到消息树上的字数
// recv>0 但 textLen 没涨 → 打日志，说明"收到了但没渲染"
```

它监控的是**卡顿**，不是做动画。文本可见性 = SSE 分片，DOM 更新 = 块。

**你这边**：`render/typewriter.py`

```python
def advance(shown, total):
    backlog = max(0, total - shown)
    return min(total, shown + max(1, math.ceil(backlog / 8))) if backlog else shown
```

稳态滞后 ≈ `8·r/60` 字符（r 为到达速率）：中文 40 字/秒 → 约 5 字 ≈ 85ms；到达突发时尖峰更高。叠加 40ms 泵 + 10ms 窗口 + 16.7ms 帧，**端到端最多 67ms 相位差 + 追赶时间**。

这不是"错"，打字机是**平滑器**：网络抖动时它让字匀速出来，不会一顿一顿。但它有两个副作用：

1. 模型已经吐完，屏幕上还有一截在追——"生成中"和"已生成"的边界变模糊；
2. 它没有开关（`stream_animation` 只作用于 TUI），用户无法选择"即时"。

> WorkBuddy 把"正在生成"这件事完全交给**过程区的扫光文案 + 页脚转圈**，正文该多快就多快。

**建议**：桌面默认 `animate=False`，把 `stream_animation` 真正接到 `StreamRenderer`；保留能力但变成 opt-in。若想两者兼得，改成"**前 120ms 追赶、之后直达**"——首字有出场感，长回复不拖尾。

### 2.2 Markdown：冻结+纯文本 vs 全量 parse

**你这边**（`stream_markdown.stable_cut` + `MarkdownStream.render`）：已完成段落一次性导入富文本并**冻结**，尾段用 `cursor.insertText(..., _plain_stream_format())` 追加纯文本。代价写在文档里：

> 最新段落先以纯文本显示（`**`、`-`、`#` 原样可见），段落闭合时才整段"升级"成样式。

**它这边**：`div.cb-markdown` 里是 `react-markdown`（有 `remarkPlugins` / `rehypePlugins` / `components` / `urlTransform`），**每个内容块每次变化都整块重新 parse**，靠 `React.memo` + 按块 patch 控制重渲染范围。

所以两者都在躲同一个 O(n²)：

- 你用**冻结**躲开重复解析 → 换来"样式后贴"；
- 它用**块切得小 + memo** 躲开 → 换来"永远带样式"，但单个长段落（几百字不换行）每来一个 chunk 就重 parse 一次，块越大越卡。

**你有比它更好的第三条路**：把冻结粒度从"段落级"降到**句子级**，并且尾段做**行内级解析**（只处理 `**` / `` ` `` / 链接，不碰块级结构）：

```python
# stable_cut 的补充：在最后一个句末标点处再切一刀
SENTENCE_END = re.compile(r'[。！？；\n]')
def inline_cut(source: str) -> int:
    """尾段里已闭合的行内标记之前的部分，也可以当稳定区。"""
    ...
```

这样尾段的纯文本最多一句话，`**` 暴露时间从"整段"降到"一句"，成本只是一次正则。块级结构（标题、列表、表格、围栏）仍然等冻结——安全性不变。

### 2.3 工具卡的"半截 JSON"

你截图里那两大块 JSON，对应代码是 `desktop_stream.py:540`：

```python
if not block.done:
    activity.records[key].content.setPlainText(block.buf)   # 参数还在流，直接铺出来
```

参数 JSON 是分片到达的，`done` 之前把原始 buffer 塞进工具卡正文，于是屏幕上出现 `{"backend": "in-process", "name": ...}`。

WorkBuddy 的做法：工具卡永远只有一行——图标 + 名称 + **参数摘要** + 状态 + chevron，JSON 收进 `max-height: 220px` 的折叠区，点击才展开；运行中 `opacity: .85`，完成换成 `✓ + 结果摘要`。

**建议**：流式期间只显示"已收到 N 字节"或解析出的**已知键**（`json.loads` 失败就退化为键名列表），不要 `setPlainText(原始 JSON)`。

---

## 3. 你比它强、不要改坏的部分

1. **`reduce()` 纯函数 + 按交付身份去重**：它那边是直接改 store，没有可回放的事件流。你的重放幂等、旧五事件兼容，是工程上的优势。
2. **`UTF8Stream` 增量解码**：多字节字符跨 chunk 的正确处理，它靠 JS 字符串天然 UTF-16 躲过去了，你没有这个便利但处理对了。
3. **围栏闭合零位移**：`fence_tail` + 只改色不动几何，比它"整块重 parse 导致代码块跳动"更稳。
4. **250ms settle**：积压播完再定稿，避免最后一帧的样式闪动。它没有这一步。
5. **像素级验收测试**：`test_stream_paint.py` 这类断言，闭源产品做不到。
6. **重试预算与"未吐字才重试"**：比它把重试交给上层更明确。

---

## 4. 改动清单（按收益 / 成本排序）

| 优先级 | 改动 | 位置 | 预期 |
| --- | --- | --- | --- |
| P0 | 工具参数流式期间不铺原始 JSON | `desktop_stream.py:540` | 直接消掉截图里最大的噪音 |
| P0 | 桌面打字机默认关，接 `stream_animation` | `desktop_stream.py` `animated` + `desktop_panels.py` | 首字到显示少 100~300ms，边界清晰 |
| P1 | 尾段行内解析（句子级冻结） | `stream_markdown.stable_cut` + `MarkdownStream.render` | 消除 `**` 原样暴露，观感接近它 |
| P1 | 文本事件直推渲染器，绕过 40ms 泵 | `desktop_conversations._drain` | 首字固定少 ≥40ms |
| P2 | 工具卡状态加过渡（pending→running→done） | `desktop_chat.ToolRecord` | 减少"跳变"感 |
| P2 | 正文尾部加"仍在生成"线索（页脚转圈 / 轻扫光） | `ActivityPanel` + footer | 与它对齐 |
| P3 | 首事件 300s / 后续空闲 120s，超时仍直接结束 | `desktop_runtime.MODEL_FIRST_EVENT_TIMEOUT` / `MODEL_IDLE_TIMEOUT` | 慢模型首包不再被判死；长静默仍收尾并重试 |

---

## 5. 验收口径（沿用你已有的）

- 首字延迟：`test_stream_port` 已记 `首字耗时`，把 P0/P1 前后的 p50 各跑一遍；
- 样式暴露：对同一段回答做"每 3 字符切一次前缀"的穷举，统计尾段出现 `**` / `- ` / `#` 的帧数占比，目标 < 5%；
- 抖动：`test_stream_paint` 的换行断言在打字机关闭后应更稳定（少一次重排相位）；
- 工具卡：断言流式期间 `record.content` 的最大字符数 < 80。

---

## 6. 一句话给决策

如果只能改一件事：**把工具参数流式期间铺 JSON 关掉，并关掉桌面打字机**。这两条加起来改不到 30 行，观感提升占全部差距的七成。
