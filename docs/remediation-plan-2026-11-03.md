# 整改方案（2026-11-03）

依据：同日全面审查。核心结论是**一个单位换算错误把中文证据砍到 1/3～1/7**，
其余问题都是它的放大器或独立的结构债。本方案按「改一行能看见效果」→「去掉结构性浪费」→
「拆结构」三批推进，每批都可单独上线、单独回滚。

所有行号对应当前工作树；改完请以符号名为准。

---

## 批次一（P0）：把证据还给模型

**目标**：中文项目里 `read` 的有效上限从 1.67 万字恢复到 4.8 万字；单条工具结果
不再被 2KB 预览替换；「读归档」不再可能自我循环。**预计输入 token 上升 15%~40%
（这是目标，不是副作用）**。

### P0-1 工具结果预算改为字符口径

**问题**：`compact/const.py:3-4` 的 `SINGLE_RESULT_LIMIT = 50_000` 与
`layer1.py:145` 的 `len(block.content.encode("utf-8"))` 按**字节**计，而所有生产者
（`read` 48,000 字符、`bash` 15,000 字符/流、`web` 20,000 字符）按**字符**计。
中文 1 字符 = 3 字节，阈值实际只有 1/3。

**改 `src/codepulse/compact/const.py`**：

```python
# 工具结果预算一律按「字符（code point）」计，与 read / bash / web 的截断口径一致。
# 曾按 UTF-8 字节计：中文 1 字符 3 字节，50KB 阈值实际只有 1.67 万字，48K 字符的
# read 结果被判成 144KB「超限」→ 砍到 2KB 预览。模型看到的中文证据只有英文的 1/3。
SINGLE_RESULT_CHARS = 64_000      # 覆盖 read 48K、bash 双流 60K、文档提取 96K 的大部分
MESSAGE_RESULT_CHARS = 160_000    # 一条消息里多个工具结果的上限（6 路并发 read 会触发）
PREVIEW_HEAD_CHARS = 4_096        # 与 dsh 的 headChars 对齐
PREVIEW_TAIL_CHARS = 1_024        # 与 dsh 的 tailChars 对齐
PREVIEW_LINE_LIMIT = 160          # 4K 字符按 40 字符/行约 100 行，留余量
```

同时删除 `PREVIEW_BYTE_LIMIT`、`SINGLE_RESULT_LIMIT`、`MESSAGE_RESULT_LIMIT`
（保留别名会让人继续按字节思考）。

**改 `src/codepulse/compact/layer1.py`**：

1. `REPEAT_MIN_BYTES` → `REPEAT_MIN_CHARS = 8_192`，判定改 `len(block.content) < REPEAT_MIN_CHARS`。
2. `_preview_head_tail()` 按字符切，且**行对齐**（避免半行、避免 UTF-8 断字）：

```python
def _preview_head_tail(content: str) -> str:
    if len(content) <= PREVIEW_HEAD_CHARS + PREVIEW_TAIL_CHARS:
        return content
    separator = '\n[…中间内容已省略，完整原文见归档…]\n'
    head = content[:PREVIEW_HEAD_CHARS]
    cut = head.rfind('\n')
    if cut > PREVIEW_HEAD_CHARS // 2:          # 尽量落在行尾，但不吃掉超过一半预算
        head = head[:cut]
    tail = content[-PREVIEW_TAIL_CHARS:]
    start = tail.find('\n')
    if 0 <= start < PREVIEW_TAIL_CHARS // 2:
        tail = tail[start + 1:]
    return head + separator + tail
```

3. `offload_and_snip()` 里两处 `size = len(block.content.encode("utf-8"))` → `len(block.content)`，
   `if size <= SINGLE_RESULT_CHARS and total <= MESSAGE_RESULT_CHARS`。
4. `_spill()` 的文案 `原始内容：{len(...)} 字节` → `{len(content)} 字符`。

**影响面**：`compact/manager.py` 只用 `offload_and_snip`，无需改。
测试 `tests/test_compaction_strategy.py:107-108` 用的是常量，会自动跟随；
需要新增一条中文用例（见验收）。

### P0-2 `read` 不再被自己的归档反噬

**问题**：模型按提示去 `read` 归档路径 → 读回 48K 字符 → 若仍超阈值会被再次 spill，
预览指向**新的**归档文件。每次 `tool_use_id` 不同，`progress.observe` 的指纹也不同，
**不会被判停滞**，可以空转多轮。

P0-1 之后 48K 字符的 read 已不会 spill，主因消除。再加两道保险：

- `tool/files.py`：当目标路径位于 `SessionRuntime.tool_results_dir` 下时，在结果尾部追加
  「这是已归档的工具结果，请用 offset/limit 分段读取，不要整读」，并**跳过** `already_read`
  的短路（归档文件内容不会变，但模型需要能分段取）。
- `compact/layer1.py::_spill`：若 `content` 已包含 `<persisted-output>` 且路径指向自身，
  直接返回 `None`（放弃 spill，宁可超一点预算也不要制造自引用）。

### P0-3 `bash` 单流输出恢复到与 dsh 同级

**问题**：`tool/bash.py:41` `OUTPUT_LIMIT = 30_000` 再 `// 2`，单流只有 15,000 字符；
dsh 是 `maxOutputBytes` 默认 **64,000 字节/流**。

```python
# 单流 30K 字符（dsh 为 64KB/流）。总上限 60K 字符仍低于 SINGLE_RESULT_CHARS，
# 因此正常命令不会被落盘成预览。
OUTPUT_LIMIT = 60_000
```

调用点 `bash.py:217-218` 的 `OUTPUT_LIMIT // 2` 保持不变（自动变成 30K/流）。

### P0-4 通用工具上限与 spill 阈值对齐

`tool/base.py:19` `MAX_CONTENT = 256 * 1024`（字符）远大于 `SINGLE_RESULT_CHARS`，
意味着工具先花内存拼 256K，再由 spill 丢掉 98%。改为：

```python
MAX_CONTENT = 96_000   # 字符；超过这个量级交给 spill 的首尾预览，不在工具内拼整串
```

---

## 批次二（P1）：去掉每轮重复付出

| # | 改动 | 位置 | 预期 |
|---|---|---|---|
| P1-1 | `render_capabilities` 只保留 schema 表达不了的**策略**（`open_preview` 必须用、`deliver` 才算成品、`validate_file` 必须调用、`run` 退出码语义、检索必须附链接、无视觉时不得猜图）。删掉与工具 `description` 重复的 read/read_image/find/load_skill/Agent 条目 | `prompt/capabilities.py:15-33` | 1,082 → 约 450 tokens/轮 |
| P1-2 | `reply_reminder()` 从「每轮」改为「第 1 轮 + 每 4 轮」（与 `plan_reminder` 同节奏） | `agent/__init__.py:446` | −260 tokens/轮 |
| P1-3 | `estimate_request` 每轮只算一次：在 `_run` 里缓存 `(request_id → full_input)`，`usage_categories` 复用 | `agent:1220/1285/1300`、`compact/token.py:66` | −12ms/轮 |
| P1-4 | `reply_review` 与 `summary_provider` 纳入连接池 | `desktop_loop.py:313/319` | 每条消息少 2 次 TLS 握手 |
| P1-5 | `_execute` 里 worker 的**非 `Result` 异常**降级为 `Result(..., True, 'internal_error')`，只让该调用失败 | `agent/__init__.py:935-937` | 单工具崩溃不再废掉整轮 |
| P1-6 | `usage_categories` 的 `result['history'] += total - sum(...)` 加 `max(0, ...)` | `compact/token.py:74` | 估算漂移时不再出现负数 |
| P1-7 | `openai-compat` 的运行时上下文从「末尾 system 消息」改为「最后一条 user 的 text block」（Anthropic 已这么做） | `llm/openai_compat_provider.py:120` | 规避严格端点拒非首条 system |
| P1-8 | `stable_system` 不再随工具集变化：把「工具边界说明」整体移到缓存断点之后 | `agent:1197`、`prompt/projection.py` | 切 plan/收尾轮不再作废整段前缀缓存 |

---

## 批次三（P2）：结构债

按 `docs/architecture-review.md` 的顺序，前两条是纯搬家、零行为变化：

1. **拆 `desktop_glass.py`（4,831 行）**：控件类搬 `desktop_controls.py`，菜单工厂搬 `desktop_menus.py`。
2. **`TurnHost` 变真接口**：`TurnRunner` 的 24 个宿主属性收敛成 `TurnDeps` dataclass，
   47 处 `getattr(self, ..., default)` 降到只剩真正可选的几个。
3. **registry / permission / provider 移出 `_run_turn`**，落到 `session/backends.ProjectBackend`
   （顺带解决 `load_instructions` 每轮同步读盘）。
4. **断环**：`task/manager.py:26` 不再 `from ..agent import Agent`，改依赖 `agent.context` /
   `agent.decision` 叶子模块；`tool/preview.py:9` 的 `PreviewRequested` 下沉到 `events.py`。
5. **拆 `_run`（650 行）**为 `_prepare_request` / `_stream_turn` / `_run_tools` / `_finish_turn`——
   代码里的空行和注释已经标出了这四条边界。

---

## 明确不做的事

- **不动** `AUTO_COMPACT_TOKEN_LIMIT = 175_000`。压缩本身没问题，问题是压缩前的证据已经被削薄。
- **不关** 去重（`deduplicate_results`）与 `already_read`。它们省的是真冗余。
- **不调** `MAX_ITERATIONS`、`StallPolicy` 阈值。等 P0 生效后看真实轨迹再决定。
- **不把** `read` 默认行数继续加大。48K 字符已经是单次请求的合理上限。

---

## 验收

### 回归

```bash
.venv/Scripts/python.exe -m pytest \
  tests/test_compaction_strategy.py tests/test_context_management.py \
  tests/test_request_projection_efficiency.py tests/test_compact.py \
  tests/test_compact_responsiveness.py tests/test_inference_efficiency.py
```

### 新增用例（`tests/test_compaction_strategy.py`）

1. 中文 48,000 字符的 `read` 结果**不**被 spill，内容逐字保留。
2. 中文 60,000 字符的 `bash` 结果（stdout 30K + stderr 30K）**不**被 spill。
3. 200,000 字符结果被 spill 后：保留首 4,096 字符与尾 1,024 字符，中间有省略标记，
   `'\ufffd' not in preview`（无断字）。
4. 同一消息内 6 个 48K 字符结果 → 落盘到合计 ≤ 160,000 字符，且每个预览可读。
5. `read` 归档路径不触发二次 spill。

### 量化对比

用同一批中文任务，在改动前后各跑一次：

```bash
.venv/Scripts/python.exe scripts/analyze_requests.py "<会话目录>"
```

看三个数：`tool_result` 平均字符数、单轮 `input_tokens`、`cache_read` 占比。
**预期**：前者上升 2~3 倍，`input_tokens` 上升 15%~40%，`cache_read` 占比不下降
（P0 不改前缀，缓存结构不受影响）。若 `cache_read` 下降，说明 P1-8 被提前做了，回退。

### 人工验收

挑一个中文项目做「读大文件 → 改代码 → 跑测试」的完整回合，检查：
模型是否还会说「文件内容被截断，我再看一次」；同一文件是否仍被重复读取；
归档路径是否还会出现在工具调用里。
