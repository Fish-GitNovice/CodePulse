# CodePulse 性能审计报告

- **审计日期**：2026-12-22
- **审计对象**：`C:\Users\admin\Desktop\CodePulse` 当前工作树（含未提交改动，提交基线 `d116165`）
- **运行环境**：Windows，Python 3.12.14，`.venv`；实测数据为单机合成数据，取多次中位数或最小值
- **审计范围**：Agent 主循环、上下文装配与压缩、模型流式调用、工具执行、会话/检查点持久化、桌面 UI 流式渲染、后台任务与缓存
- **审计性质**：只读审计，**未修改任何业务代码**。测量探针位于仓库外 `C:\cp_audit`（脚本清单见附录）

---

## 一、项目整体性能评价

**总体结论：工程化程度较高，稳态下本地开销不是主要瓶颈；端到端响应时间仍由模型 API 的网络/排队/首 token 与长上下文 prefill 主导。** 但在长时间编码、重开大历史会话、多会话并发和长回复流式场景下，存在若干**真实、可复现、可优化**的本地延迟尖峰与共享事件循环阻塞点。

### 1.1 已经做得好的部分

- **工具并发**：只读工具批次真实并发，默认上限 `MAX_PARALLEL_TOOLS = 6`（`src/codepulse/agent/types.py:34`、`src/codepulse/agent/runner_tools.py:714-861`）；写/命令类按序串行，符合安全与一致性要求。
- **流式上下文**：压缩、归档、摘要等 CPU/磁盘工作已通过 `asyncio.to_thread` 移出事件循环（`src/codepulse/agent/runner_phases.py:1053`）。
- **前端流式渲染**：30 fps 帧批处理与代价感知让帧（`src/codepulse/render/batcher.py`）；事件消费 8 ms 分片（`src/codepulse/desktop/chat/desktop_conversations.py:742-830`）；长会话首屏 12 条 + 分片水合（`src/codepulse/desktop/chat/desktop_stream.py:787-850`）；`MarkdownStream` 稳定段冻结、只增量插尾部（`desktop_stream.py:264-345`）。流式 Markdown 尾段解析实测 20k 字符 / 667 帧仅 6–9 ms，已非瓶颈。
- **缓存有界**：会话/页面缓存（`session_cache.py:48` 512 MB、`desktop/chat/desktop_session_cache.py:139` 8 页/128 MB）、`_LAST_META` 20k、`Conversation` 单位缓存（`conversation.py:245-271`）等均有上限，未发现经典内存泄漏。
- **Provider / MCP 复用**：连接池复用，MCP 多服务并行连接（`src/codepulse/mcp/manager.py`）。
- **本地压缩开销小**：压缩本身的本地计算只有几十毫秒，真正的等待在摘要模型调用。

### 1.2 主要问题概览（按影响排序）

| 编号 | 级别 | 问题 | 主要位置 | 实测/结论 |
| --- | --- | --- | --- | --- |
| 1.1 | 高 | 流式请求无首字节/分片空闲超时，上游静默卡住最长等 600 s | `agent/runner_stream.py:218-320`、`llm/__init__.py:352-363` | SDK 默认 `read=600s`，Agent 未覆盖 |
| 4.1 | 高 | 桌面多会话共享一个 asyncio loop，会话写入/补丁在 loop 线程同步落盘 | `desktop_runs.py:88`、`conversation.py:198-243`、`sessions.py:413-431` | 4×260 KB 追加 6.5–8.4 ms；心跳最大间隔 16.04 ms |
| 2.1 | 高 | 重开含大工具结果的会话首轮投影 0.4–0.47 s | `compact/layer1.py:369-465`、`:299-336` | 冷投影 468.8 ms；归档读+sha256 230 ms，长行正则 134 ms |
| 3.1 | 高 | 每轮检查点快照固定 22 ms+，多文件编码会话每轮 125–140 ms | `filehistory.py:264-341`、`checkpoint_store.py:52-63`、`mutations.py:125-162` | 30 个 30 KB 文件每轮 125–140 ms；30 次 edit 共 1.29 s |
| 3.2 | 高 | 无 `rg` 时 search 单次约 185 ms、冷启动约 536 ms，30 s 空闲即杀 worker | `tool/search.py:744-810`、`search_worker.py:58-160` | 624 文件：冷 536 ms / 热 185 ms；`_rg_executable()` 每次 7.6 ms |
| 3.3 | 中高 | 大工具输出全量脱敏正则扫描 | `secret_guard.py:144-171`、`tool/files.py:34` | 48 KB 19.0 ms；199 KB 60.1 ms |
| 1.2 | 中高 | `_stream_once` 用属性 `+=` 累积正文，O(n²) | `agent/runner_stream.py:234` | 120 KB / 3 字符分片 102.5 ms；列表 join 约 2 ms |
| 3.4 | 中 | 每次文件类工具调用都重扫项目规范指纹 | `agent/runner_tools.py:466-470`、`prompt/scoped.py:22-78` | 2.35–2.48 ms/次，p95 3.4–3.5 ms |
| 3.5 | 中 | 每次工具调用写两笔 SQLite 且重复存大内容 | `execution.py:387-416`、`runner_tools.py:488-489,633` | 200 KB 参数/结果：intent 2.83 ms、complete 3.14 ms；20 次后库 8.07 MB |
| 5.1 | 中 | 后台运行会话 `pending` 事件队列无上限 | `desktop_runs.py:172,593-648` | 切走会话后事件、完整工具输出持续驻留内存 |
| 6.1 | 中 | 长代码块结束时在 GUI 线程一次性高亮 | `desktop_stream.py:309-314`、`desktop_chat_code.py:1665-1714` | 2000 行 63.6 ms（离屏，不含重排/重绘） |
| 1.3 | 中 | 默认开启尾部回复审校，额外模型调用最长 2.5 s | `preferences.py:71`、`agent/reply_review.py:25`、`runner_phases.py:460-515` | 策略/延迟取舍，默认开启 |
| 6.2 | 低中 | 每个流式事件都刷新速度表/阶段/思考，未按帧合并 | `desktop_loop.py:852-853`、`desktop_conversations.py:1175-1213` | 思考增量高频进入 GUI |
| 2.2 | 低中 | 压缩等待摘要网络调用，本地成本低 | `compact/manager.py:556-557`、`compact/const.py:26` | deepcopy 每次 13 ms；`SUMMARY_TIMEOUT=60 s` |

---

## 二、实际执行链路

```
Desktop Chat UI
  └─ SessionController (session/controller.py)
       └─ Agent.run / _run_turn (agent/runner.py, runner_phases.py)
            ├─ flush_checkpoints()（每轮最开头，先于模型请求）
            ├─ ContextManager.aprepare_messages() → compact/layer1.offload_and_snip()
            ├─ sanitize_request_messages + build_chat_completion_messages
            ├─ Provider.stream() → OpenAI / Anthropic 适配器（httpx）
            ├─ 工具批次：只读并行 ≤6；写/命令串行
            │    ├─ ScopedInstructions.load（每次文件工具）
            │    ├─ ExecutionJournal.intent / complete（SQLite）
            │    ├─ redact_with_notice（工具结果出口）
            │    └─ FileHistory.prepare_edit / commit_edit
            └─ Conversation 持久化（Writer.append / patch / replace_all）
                 └─ 共享 worker asyncio loop 线程上同步 json.dumps + write + fsync
```

关键事实：桌面端所有会话共享同一个 worker asyncio 事件循环（`desktop/chat/desktop_runs.py:88`，`desktop/shell/desktop_loop.py:411-524`），`asyncio.to_thread` 共享默认线程池。

---

## 三、各模块性能问题

### 1. 模型调用与流式输出

#### 1.1 流式请求没有分片空闲超时，上游静默卡住最坏等 600 s（高）

- **位置**：`src/codepulse/agent/runner_stream.py:218-320` 直接 `async for event in stream_request(...)`，整轮仅在 `runner.py:594-613` 用 `asyncio.timeout_at(budget.deadline)` 包裹（`runtime_policy.py` 硬截止 45 分钟）。`config.py:80` 的 `timeout` 默认 `None`；`llm/__init__.py:352-363` 的 `client_options` 只有显式配置时才透传 `timeout`。
- **根因与实测**：
  - `openai._constants.DEFAULT_TIMEOUT == anthropic._constants.DEFAULT_TIMEOUT == Timeout(connect=5.0, read=600, write=600, pool=600)`。
  - HTTP 建连后若服务端不再吐 chunk，必须等 600 s 才抛读超时进入重试；`SessionTelemetry.is_streaming_stalled()` 只负责显示“等待模型新输出”，不取消也不重试。
- **影响**：单轮可能无反馈阻塞 10 分钟，持续占住会话与共享循环；与重试退避叠加后体验极差。
- **建议**：显式配置流式 `httpx.Timeout`（如 `connect=5, read=30~60, write=30~60, pool=5`，按协议/用户配置可覆盖）；或在 `_stream_once` / `_stream_until_steering` 增加“首事件超时 + 分片间隔看门狗”，触发后关闭流并按现有退避重试（尚未吐出可见文本的流可安全重放）。

#### 1.2 `_stream_once` 正文用属性 `+=` 累积，呈 O(n²)（中高）

- **位置**：`src/codepulse/agent/runner_stream.py:234` `response.text += event.text`。`_Response` 是 dataclass，属性拼接每次都生成新字符串；工具参数与 thinking 用的是 `list.append + join`，只有正文退化为字符串拼接。
- **实测**（模拟中文字符分片）：

| 总字符 | 3 字符/分片 | 10 字符/分片 |
|---:|---:|---:|
| 30 KB | 7.6 ms | 2.0 ms |
| 60 KB | 26.6 ms | 8.2 ms |
| 120 KB | 102.5 ms | 32.3 ms |

  极端 1.28 MB / 4 万片达 8.9 s（列表 join 仅 2 ms）。
- **影响**：60–120 KB 的报告/文档类回复在流式期间额外消耗 30–100 ms 共享事件循环 CPU，且随长度平方增长（DeepSeek 等中文模型按字节切分时接近 3 字符/片）。
- **建议**：正文改为分片列表累积，在边界判断/结束时再 `"".join`，或 `_Response` 内部维护列表与按需缓存，同时保持 `visible_chars` 增量读取不重复拼接。

#### 1.3 默认开启尾部审校，额外一次模型调用最长 2.5 s（中）

- **位置**：`src/codepulse/preferences.py:71` `reply_review_enabled: bool = True`；`agent/runner_phases.py:460-515` `_run_reply_review`；`agent/reply_review.py:25` `REVIEW_TIMEOUT = 2.5`、`:390-439`；`runner_stream.py:184-185,238,348` 审校期间尾部最多约 384 字符暂存到流结束。
- **触发**：`needs_review(draft)` 尾部风险正则命中且满足完整收尾条件时。审校 provider 在 `desktop_loop.py:118-156` 是懒加载的，首次还含建客户端/连接。
- **影响**：命中时结束确认被延后，最坏 2.5 s；这属于产品策略，但应计入可观测延迟并允许用户关闭。
- **建议**：保留开关但显式纳入 `requests.jsonl` 的 `reply_review` 阶段统计；评估将超时缩短到 1.2–1.5 s；文案/风险正则减少误命中。

#### 1.4 其他小项（低）

- `request_trace.py:47-80`：首轮 `record_transport` 对全部消息项 `json.dumps + sha256`；240 条约 1.4 MB 历史实测 7.5 ms，后续复用相等比较，量小。
- `memory/automatic.py:62-110`：每 5 轮或命中记忆信号时后台新建 provider（不走池），本机热初始化 2–4 ms、冷启动约 1 s，并新建 TLS 连接；不占首字但增连接与配额消耗。建议复用池或常驻后台 client。
- 上下文预算**无真实 tokenizer**：`llm/` 下未实现 `tokenizer/count_tokens`，`compact/manager.py:360-362` 退化为字符/CJK 正则估算 `conversation.text_units`。估算保守可能提前触发压缩（一次 60 s 级摘要请求），非 CPU 问题但会放大 API 往返。

---

### 2. 上下文管理

#### 2.1 重开含大工具结果的会话，首轮请求前投影 0.4–0.47 s（高）

- **位置**：`src/codepulse/compact/layer1.py:369-465` `offload_and_snip`；`agent/runner_phases.py:1053` 每次迭代经 `ContextManager.aprepare_messages` 调用（`to_thread`）。
- **实测**（30 个已落盘 `archive_path`、每个 80 KB、合计约 2.4 MB ToolResult）：
  - 冷投影 **468.8 ms**，紧接第二次 **0.7 ms**（`ReplacementsState.seen_ids` 生效）；
  - cProfile 拆解：
    - `_existing_archive_digest`（`layer1.py:299-311`）**230 ms**：即使 `raw_hash` 已随会话落盘，仍逐个 `read_bytes` 全量读取并 sha256；
    - `_extract_middle_error_excerpt`（`layer1.py:314-336`）**134 ms**：对 75 KB 单行文本跑 `_MIDDLE_ERROR_RE`，约 4.4 ms/条；
    - `_archive_target`（`layer1.py:66-81`）**30 ms**：30 个结果触发约 120 次 `Path.resolve()` / 300 次 `_getfinalpathname`。
  - 普通未落盘历史（240 个结果 / 1.5 MB）首次投影约 **113–127 ms**；`layer1.py:409` 在 `size <= single_limit` 判断**之前**就对每个结果做两次 `resolve()`；cProfile 中 `_archive_target` 占 199/209 ms，而真正需要归档的仅少数结果。
  - 冷 spill：40 个 70 KB 结果首次 spill **938 ms**（写盘 + 回读校验 + 哈希 + 预览）。
- **附加风险**：`offload_and_snip` 从 `layer1.py:388` 到 `:464` 持有 `ledger.lock`，期间执行路径解析、文件读写、`_spill`、`_elide_*`；GUI 线程上下文环 `meter_history`（`:473`）与 `_should_elide_mutations` 也获取同一把锁，冷 spill 期间会连带阻塞。
- **建议**：
  1. 把 `_archive_target` 移到大小判断之后，或对同一调用只解析一次规范化路径；
  2. 重载会话优先信任持久化 `raw_hash + archive stat(mtime/size/inode)`，仅在 stat 变化时全量读哈希；校验可放后台异步；
  3. `_extract_middle_error_excerpt` 对超长单行先截前缀（如 512–1024 字符）并用低成本 `in` 预筛，避免对几十 KB 单行跑复杂交替正则；
  4. 缩小 `ledger.lock` 临界区：只保护 `seen_ids/replacements` 查表与写回，I/O 和路径解析移到锁外。

#### 2.2 压缩本身：本地成本小，等待在摘要模型；超时与重试上限偏长（中）

- **位置**：`compact/manager.py:352-358,546-701,703-746`；`compact/const.py:25-27` `SUMMARY_TIMEOUT = 60.0`、`SUMMARY_MAX_RETRIES = 2`、`SUMMARY_MAX_REDUCTIONS = 6`。
- **本地实测**（401 条 / 2.5 MB 历史）：两次 `deepcopy` 各 **13 ms**（`manager.py:556-557`）；`_summary_text` 4 ms；归档序列化 + 校验 JSON 11.7 + 10 ms；`message_chars` 扫描 2.1 ms。全部在后台线程，总本地仅几十 ms。
- **实际慢点**：摘要模型请求（可覆盖窗口一半的前缀，最长 60 s 等待；截断时可能拆成 2 个并发摘要 + 合并，最多 4+ 次调用）；压缩触发时下一轮回复整体延后。
- **建议**：对首字延迟敏感时可评估更早、分块的增量摘要或空闲时段预热；UI 展示压缩进度；不要继续放大 `SUMMARY_TIMEOUT`。

---

### 3. 工具调用与执行效率

#### 3.1 每轮检查点与文件编辑备份：简单问答 22 ms+，多文件会话每轮 125–140 ms（高）

- **位置**：
  - `src/codepulse/filehistory.py:264-299` `_make_snapshot`（对 `tracked` 每文件 `_backup`）；
  - `filehistory.py:226-258` `_stage_backup`（整文件读取 + sha256 + 与现有 `.bak` 比较 + `atomic_write_bytes`）；
  - `filehistory.py:326-341` `_save_message_chain` → `checkpoint_store.py:52-63` `MessageStore._put`；
  - `filehistory.py:73-91` `_transaction` 持有项目根 `file_lock(self.root)`；
  - `mutations.py:125-162` `atomic_write_bytes`（`fsync + os.replace`）。
- **实测**：
  - 无跟踪文件的简单问答：每次 `make_snapshot` **23–27 ms**（首次 45.6 ms）；cProfile 32 ms 中 `_save_message_chain` 25 ms（每个新消息 2 次 Durable 原子写：消息体 + 链节点），`checkpoints.json` 另 5 ms；
  - 30 个 30 KB 跟踪文件：后续每次 `make_snapshot` **125–140 ms**（每轮重读全部文件并 sha256）；
  - `track_edit` 30 个文件共 **1.29 s**；单文件 36 KB `prepare_edit + commit_edit` 15–35 ms（含 2 次 fsync），2 MB 文件一次 edit 约 35 ms；每次 `commit_edit` 还在 `filehistory.py:370,607-626` 重写 `checkpoints.json`（示例 18 KB）。
- **关键影响**：桌面端 `desktop_loop.py:561` 在每轮 `work()` 最开始 `await controller.flush_checkpoints()`，**先于**模型请求准备，因此这 22 ms / 130 ms 直接加到“首 token 前”延迟；且 `_transaction` 持项目级锁，同项目多会话编辑互斥。
- **建议**：
  1. 简单问答的消息链/检查点索引改追加日志或降低持久化级别（`durable=False`，崩溃可重放），减少每轮约 5 次 fsync；
  2. `_make_snapshot` 为每个 tracked 文件缓存 `(mtime_ns, size, inode) -> backup_name`，未变化则跳过整文件读取/哈希（备份文件名本身是内容 sha256，可复用）；
  3. 编辑备份与索引更新合并/延迟，项目锁只保护索引提交，不在锁内做大文件哈希/复制；
  4. `flush_checkpoints` 与模型请求准备并行（首轮按快照一致性冻结消息前缀），避免阻塞首字。

#### 3.2 `search` 工具：无 `rg` 时约 185 ms/次、冷启动 536 ms，30 s 空闲回收 worker（高）

- **位置**：
  - `tool/search.py:744-810` `Grep._execute`、`:464-467` `_rg_executable`、`:504-511` `_can_use_rg`、`:589-736` `_grep_with_rg`、`:824-1006` `grep_sync`；
  - `tool/search_worker.py:58-160` `SearchPool`（`capacity=min(4,max(2,cpu))`、`idle_seconds=30`、`warm()`、`_reap`）；
  - `shell_runtime.py:60-94` `which_without_cwd`。
- **实测**（仓库 `src/` 624 个 .py，本机 PATH 无 `rg`）：
  - `Grep.execute` 首次 **536.3 ms**（含 Python worker 子进程启动），热调用 **184–189 ms**；
  - 进程内 `grep_sync` 单独跑 624 文件仍需 **130–165 ms/次**（每次从磁盘重读并解码候选文件）；
  - `_rg_executable()` 每次 **7.6 ms**（扫全 PATH stat，未缓存；若找到 rg，`_can_use_rg` 与 `_grep_with_rg` 还可能各扫一次）；
  - `Grep._execute` 的 `collect()` 每轮 `iter_files` 冷 133 ms / 热 22.8 ms；worker 又对同批文件做一次 `_clean_relative_str` / `secret_file_name` 校验（cProfile：624 文件 1248 次 `secret_file_name`、2060 次 `lstat`）；
  - `idle_seconds=30`：长任务中隔半分钟再搜索又要重付约 0.35 s 冷启动；
  - `MAX_SCAN_FILES=10000`、时间预算 8 s（`search.py:33-35`），大仓库单次 search 可能吃满数秒。
- **建议**：
  1. 进程级缓存 `_rg_executable`，或安装包内置 rg 并优先走原生路径；
  2. 延长/复用常驻 search worker（按内存/数量 LRU，而非 30 s 即回收），首会话可预启动；
  3. 消除父进程与 worker 对同一批文件的重复 lstat/secret 校验，直接传递规范化候选列表；
  4. 对 `grep_sync` 评估按 `(path, mtime_ns, size)` 的缓存或提前字面量预筛（`_required_prefix`），将文件读取/正则扫描分片并行到多个 worker；
  5. 单批 6 个 search 时容量 4 会排队，可扩大池或按需扩容。

#### 3.3 大工具输出脱敏扫描开销高（中高）

- **位置**：`secret_guard.py:144-171` `redact()`（`:162,170` 只要文本含 `:` 或 `=` 就对全文跑 `_ASSIGNMENT.sub(callback, text)`）；工具出口 `tool/files.py:34`（read/edit/write）、`tool/search.py:721,788,808,998`、`bash.py` / `web.py` 等统一走 `redact_with_notice`。
- **实测**：48 KB 普通代码文本 **19.0 ms**；199 KB 多行文本 **60.1 ms**；200 KB 单行文本 **25.1 ms**。
- **影响**：默认 800 行 / 48 KB `read` 每页固定多约 19 ms；4 个并行大读取同时消耗 CPU，受 GIL 影响相互争用。
- **建议**：先用低成本关键词（`password|passwd|secret|token|api[_-]?key|credential|authorization|bearer|sk-` 等）预筛是否进入 `_ASSIGNMENT` 全文替换；或 `splitlines` 后只对含赋值特征的行做扫描，避免整段代码跑复杂正则。

#### 3.4 每个文件类工具调用都重扫项目规范指纹（中）

- **位置**：`agent/runner_tools.py:466-470` 对 `FILE_TOOLS` 每次 `asyncio.to_thread(self._project_rules.load, ...)`；`prompt/scoped.py:22-78` `load()` 调 `_chain_fingerprint`，沿目录链逐级对 `CODEPULSE.md` / `AGENTS.md` 做 `stat + open/read(上限) + sha256 + 正则`（目录不存在规则文件也会对每级 `stat/open` 失败）。
- **实测**（3 层目录，无/有规则文件）：中位 **2.35–2.48 ms**，p95 **3.4–3.5 ms/次**；批内 4 个并行 read 各自执行并占用 to_thread 槽位。
- **建议**：进程内按目录缓存链 fingerprint（以目录 mtime/inode 或单次 watch 校验），每个 turn 只验根规范；无规则目录缓存负结果；避免重复 render。

#### 3.5 执行日志每调用两笔 SQLite，且重复存大内容（中）

- **位置**：`agent/runner_tools.py:488-489` `journal.intent`（执行前）、`:633` `journal.complete`（执行后）；`execution.py:387-416` 把完整 `call.arguments` 与完整 `result.content` JSON 写入 `steps` 表；`execution.py:266-327` 每项目仅保留最近 100 个完成执行。
- **实测**：200 KB 参数/结果时 `intent` 2.83 ms、`complete` 3.14 ms（在 to_thread 内，但计入工具墙钟）；20 次调用后 `executions.sqlite3` 达 8.07 MB；`prune_completed` 删除后 SQLite 文件不自动收缩。
- **数据重复**：同一批 4×260 KB 工具结果同时存在于 `conversation.jsonl`、`steps.result`、`tool-results/` 归档（>64 KB）、`file-history` 消息库（内容寻址），磁盘占用约 3–4 倍放大。
- **建议**：只读大结果在账本中仅存摘要/哈希/归档路径；合并 intent/complete 为单次事务或批量提交；给会话/账本/备份提供容量统计与清理入口；评估 `VACUUM` / `auto_vacuum` 策略。

#### 3.6 多工具并发的实际边界（设计取舍 + 容量）

- 只读连续批次最多 6 路并发（`types.py:34`、`runner_tools.py:761`）；写/命令/审批串行（`:714-719,650-671`），属于正确性约束，不是缺陷。
- 单批最多 6 个 search 时 `SearchPool` 容量按 CPU 取 2–4（`search_worker.py:79-80`），超出部分在 `_lease` 条件等待；所有 `asyncio.to_thread`（读文件、规范、journal、备份）共享默认线程池（`min(32, cpu+4)`），多会话并发时可能排队。

---

### 4. 并发与多会话

#### 4.1 桌面所有会话共享一个 asyncio loop，会话写入在该 loop 线程同步落盘（高）

- **位置**：`desktop/chat/desktop_runs.py:88` `self._shared_loop = window.worker_loop()`；`desktop/shell/desktop_loop.py:411-524` 单 loop 线程 + `_submit_worker`；写入链 `conversation.py:198-243` `_append()` 在 `self._lock` 内同步调 `on_append` → `session/controller.py:162-180` → `sessions.py:413-431` `Writer._write()`（`json.dumps + write + flush`；`patch` 默认 `sync=True` 走 `os.fsync`）；`agent/runner_phases.py:678-680` 工具批次结束 `conv.add_tool_results(results)` 同步执行。
- **实测**：
  - `conv.add_tool_results(4×260 KB)` 同步耗时 **6.5–8.4 ms**；`patch_message`（fsync）**2.1–4.7 ms**；31 MB 对话 `replace_all` 全量快照 **27 ms**；
  - 同 loop 心跳复现：一次 4×260 KB append + 一次 patch 使 2 ms 心跳最大间隔达 **16.04 ms**（append 8.67 ms、patch 3.23 ms）。
- **影响**：任一后台/当前会话落盘大消息时，同进程内**所有其他正在流式输出的会话**的 chunk 处理、取消响应、权限回调同步推迟；`Conversation._lock` 在落盘期间还阻塞 GUI 线程读取 `units()/estimate_tokens()/messages()`。
- **建议**：每个 `SessionController` 使用独立的**有序持久化队列/线程**（保持 append 顺序与失败可见），`Conversation._notify` 仅入队；`patch` 的 fsync 移到后台；批量工具结果单事务提交；`_lock` 内不执行磁盘 I/O。
- 另：`filehistory.py:73-91` 的 `file_lock(self.root)` 是项目级全局锁，同项目多会话同时 `edit/write` 按文件大小/哈希时间串行。

#### 4.2 默认线程池与 CPU 密集后台任务共享（中）

- 压缩/归档序列化、`offload_and_snip`、`_summary_text`、文件备份都使用共享 loop 的默认 executor。一次 2.5 MB 历史压缩准备、30 文件快照（125 ms）或 40×70 KB spill（938 ms）会占用 worker 并部分持有 GIL，其他会话的快速读文件/规范检查可能排队；并发会话同时触发压缩还会对同一端点同时发大型摘要请求，增加限流风险。

---

### 5. 内存、CPU 与长时间运行

#### 5.1 后台运行会话 `pending` 事件队列无总量上限（中）

- **位置**：`desktop_runs.py:172` `pending: deque`；`:593-648` `_append_pending` 只在相邻纯文本 / thinking 事件间合并到 `_COALESCE_CHARS = 8192`（`:29`），其余事件（含带完整 `Result` 的 `ToolEvent`、`ModelEvent`、权限事件）均追加；`:687` 每个后台事件入列，直到切回会话（restore 时 `replay.extend`）或 `_release_run`（`:230`）回收。
- **触发**：启动长任务后切到别的会话（常见用法），数十分钟内数百次工具调用/大输出时，事件与结果文本常驻内存，切回时一次性喂给 GUI 回放。
- **建议**：`pending` 按字节/条数设上限；已完成的工具输出只保留摘要/归档路径，回放按需读盘；或以持久化历史为准仅保留 UI 状态。

#### 5.2 其他长期增长点（低中）

- `session_telemetry.py:140,321`：`steps` 每次模型请求 append 永不裁剪；`snapshot()`（`:456-541`）每次全量遍历；`_hydrate_archived_telemetry` 克隆全列表。长会话数千步时 MB 级内存 + 每次刷新 O(steps) CPU。建议截断保留最近 N 步，累计值单独维护。
- 内存缓存整体有界；但 `ReplacementsState.seen_ids/replacements` 随工具结果数增长到压缩裁剪（`compact/manager.py:731-743`）；`Conversation._unit_by_id` 持有全部历史消息强引用，与 history 同寿命。
- 磁盘增长更需关注：`conversation.jsonl` 追加保存全部工具全文；`executions.sqlite3` 保留 100 次执行全文；`file-history/messages` 叠加备份文件。长期不清理可达数百 MB。建议提供会话/账本/备份容量统计与清理入口。

---

### 6. 前端性能（桌面 UI / 流式渲染）

整体已较克制：`FrameBatcher` 30 fps + 代价感知让帧（`render/batcher.py`）；事件 `_drain` 8 ms 分片（`desktop_conversations.py:742-830`）；首屏 12 条 + 分片水合每拍 4 块（`desktop_stream.py:787-850`）；`MarkdownStream` 稳定段冻结只增量插尾部（`desktop_stream.py:264-345`），流式尾段解析实测 20k 字符/667 帧仅 6–9 ms。仍存在：

#### 6.1 长代码块结束时语法高亮在 GUI 线程一次性执行（中）

- **位置**：`desktop_stream.py:309-314` 闭合时调用 `row._highlight_code_blocks(...)` → `desktop_chat_code.py:1665-1714` 对每个 token 调 `cursor.mergeCharFormat`。
- **离屏实测**：200 行 **9.1 ms**，1000 行 **30.3 ms**，2000 行 **63.6 ms**（不含完整窗口重排/重绘）。30 fps 收尾阶段出现一次约 60 ms 卡顿。
- **建议**：高亮分批/在 `QTimer` 切片完成，或按可视行懒高亮；>500 行代码块仅高亮视口附近。

#### 6.2 每个流式事件都刷新速度表/阶段/思考，未在进入 GUI 前合并（低中）

- **位置**：`desktop_loop.py:852-853` 每个 `Event` 原样 `messages.put(ModelEvent(event))`；`desktop_conversations.py:1175-1185` 每事件 `telemetry.note_stream_delta(...)` 返回 changed 后 `_refresh_speed_meter()`（`desktop_speed.py:443-470` 做 `_sync_size`、`setToolTip/setAccessibleDescription`）；`:1204-1206` `transcript.reasoning()`；`:1207-1213` `append` + `_stage`（`_stage` 还会 `overview.on_stage_changed()`）。思考模式下 `ThinkingDelta` 按上游 chunk（可达每秒几十次）进入；文本渲染被 `StreamRenderer` 帧批合并，但这些每事件处理不在批内。
- **建议**：speed/status/overview 更新按帧或 100 ms 节流；worker 侧按 itemId 合并 thinking chunk（后台已有 8 KB 合并，前台没有）。

#### 6.3 每帧 `flush` 末尾 `_fit_body()` / `_refresh_footer()`（低，待完整窗口实测）

- **位置**：`desktop_stream.py:983-1080` 每帧末尾 `row._fit_body(); row._refresh_footer(); row.changed.emit()`；`desktop_chat.py:1588-1603` 计算 `self.body.document().size().height()`。
- Qt 对追加文本的布局通常有增量缓存，但本次**未在完整窗口上测长文档（100 KB+）每帧高度计算成本**，建议后续实机 profile 确认。

#### 6.4 列表/切换/预览边界（已做得较好，仅提示）

- 冷打开小档案（<1 MB 且首屏渲染工作量低于阈值）仍同步在当前线程解析（`desktop_conversations.py:1445-1471`）；大请求日志 ≥256 KB、大档案 ≥1 MB 走后台。若出现“正文很小但工具卡片很多”的档案，`first_screen_work` 用字符数近似可能低估渲染成本（静态风险）。
- 同步打开时 `_hydrate_archived_telemetry()` 在 GUI 线程解析 `requests.jsonl`：170 KB 冷解析 19.4 ms，681 KB 38.8 ms（≥256 KB 实际走后台，同步最坏约 20–30 ms）。

---

## 四、按使用场景汇总

| 场景 | 本地实测 / 代码结论 | 主要延迟来源 |
| --- | --- | --- |
| 简单问答 | 每轮检查点约 22 ms + `add_user` 落盘约 2 ms + 请求准备约 1–2 ms + trace 指纹约 2–8 ms；本地合计约 25–35 ms | 远端模型 TTFT/流式（未测） |
| 复杂任务 / 多轮工具 | 只读工具最多 6 路并发；每次文件工具约 2.4 ms 规范扫描 + 2 次 SQLite 事务；每次 write/edit 备份 15–35 ms + 读回核验 | 模型往返次数 + 工具本地开销 + 大输出脱敏 |
| 多工具同时执行 | 读类并行，写/命令串行；6 路 search 超 4 worker 时排队；首次/冷 search 0.5 s 级 | search 全量重读、worker 冷启动、PATH 扫描 |
| 大量上下文 | 每轮装配 100k 估 token 1.1 ms → 260k 1.9 ms → 500k 3.7 ms；`units()` 冷扫 1.5 MB 约 9.4 ms；无真实 tokenizer | 模型 prefill/API；重开大归档投影 0.4–0.47 s 为本地尖峰 |
| 长时间任务 | 压缩本地几十 ms，但摘要网络等待上限 60 s；流式无空闲超时（SDK 600 s） | 网络/上游停顿 + 摘要请求 |
| 多会话并发 | 共享一个 asyncio loop；4×260 KB 结果落盘 8.7 ms、patch fsync 3.2 ms 阻塞其他会话；项目级文件锁 | 同步持久化、共享 loop/线程池 |
| 长时间连续使用 | 页/遥测缓存有界；后台 `pending`、遥测 `steps`、ExecutionJournal/SQLite 与多份大结果副本持续增长 | 磁盘与内存增长、检查点重读 |

---

## 五、优化优先级建议（本次未改代码）

### P0 — 直接改善响应 / 避免长等待

1. **流式空闲超时**：为流式请求配置显式 read 超时（30–60 s）+ 首事件超时/分片间隔看门狗，触发关闭流并退避重试（`runner_stream.py`、`llm/__init__.py`）。
2. **会话持久化移出共享事件循环**：每会话有序后台写队列，`patch` fsync 不在 loop 线程执行；`Conversation._lock` 内不做 I/O。
3. **降低每轮检查点 fsync**：消息链/索引改追加日志或降低持久化级别；`make_snapshot` 对 tracked 文件用 stat 缓存跳过重读重哈希；项目锁只保护索引提交。
4. **修复冷投影热点**：`_archive_target` 后移到大小判断之后并去重 `resolve()`；优先用持久化哈希 + stat 校验归档；限制 `_extract_middle_error_excerpt` 对长行的正则扫描；缩小 `ledger.lock` 临界区。

### P1 — 工具与流式热点

5. `_stream_once` 正文改分片列表 + `join`。
6. 缓存 `rg` 路径；延长/复用 search worker；消除父/子进程重复校验；评估 `grep_sync` 内容缓存或并行扫描。
7. 脱敏先做低成本关键词/行级预筛，再进入 `_ASSIGNMENT` 全量替换。
8. 缓存 `ScopedInstructions` 目录链 fingerprint；执行日志对大只读结果存摘要/引用；`SessionRun.pending` 加字节/条数上限。

### P2 — 体验打磨

9. 大代码块高亮分批/懒高亮；前台 thinking chunk 合并与速度表/阶段刷新节流。
10. 回复审校超时缩短与可观测；自动记忆复用连接池；遥测 `steps` 截断。

---

## 六、测量方法、复现与边界

### 6.1 测量方式

所有毫秒级数字均为**本地 CPU/磁盘耗时**，使用合成会话/目录，多次执行取中位数或最小值；探针统一在 `C:\cp_audit`，通过 `.venv\Scripts\python.exe` 运行，未向真实模型端点发请求。关键探针：

| 探针 | 测量内容 |
| --- | --- |
| `probe_stream.py` | `stream_tail` 在长段落/列表/代码块流式增长下的耗时 |
| `probe_ctx.py` | 上下文装配各阶段耗时（100k/260k/500k 估 token） |
| `probe_l1.py`、`probe_reload_prof.py` | `offload_and_snip` 冷投影与 cProfile 拆解 |
| `probe_misc.py` | 简单快照、重载归档投影、reasoning 字符串拼接 |
| `probe_compact.py` | 压缩路径 deepcopy/摘要文本/归档序列化/校验 |
| `probe_filehist.py`、`probe_filehist2.py`、`probe_snapshot_prof.py` | 跟踪文件快照、编辑备份与提交耗时 |
| `probe_persist.py` | 同步会话写入/补丁/全量替换耗时 |
| `probe_loop_block.py` | 同步落盘对共享事件循环心跳的阻塞 |
| `probe_tools.py`、`probe_tools2.py`、`probe_toolschema.py` | 权限/规范校验、journal 大结果写入、工具定义构造 |
| `probe_search.py`、`probe_search2.py`、`probe_search3.py` | Grep/Glob 端到端、`iter_files`、`grep_sync` 耗时 |
| `probe_redact.py` | 大幅文本脱敏扫描耗时 |
| `probe_telemetry.py`、`probe_trace.py` | 遥测日志冷/增量读取、传输指纹计算 |
| `probe_provider_init.py`、`probe_turnstart.py` | provider 构造与每轮启动固定开销 |
| `probe_qt_highlight.py` | 离屏 `QTextDocument` 大代码块高亮耗时（200/1000/2000 行） |

### 6.2 未测量 / 不等于真实生产

- **未向真实模型端点发请求**：模型 API 排队、首 token、吞吐、网络 RTT、服务端 prompt cache 命中均未实测；端到端耗时不能由本报告本地数字加总得出。
- **未做数小时真实连续运行与多窗口真实压测**：“长期运行”“多会话并发”的结论来自代码路径、结构分析和组件级复现，不等同于整机长时间观测。
- **Qt 前端仅测离屏高亮函数**：不含完整窗口绘制、GPU/显卡、高 DPI 帧时间；长文档每帧 `_fit_body()` 成本待实机 profile。
- **磁盘数字受环境影响**：杀毒扫描、文件系统缓存可使同一函数不同轮次相差 20%–40%。

### 6.3 结论复核要点

- 常见问答的本地额外开销在数十毫秒级，无需重写架构；**不应为了优化而盲目加缓存、异步或并发**。
- 最值得先处理的是已实测的**错误缺省值**（SDK 600 s 读超时）与**同步阻塞点**（共享循环落盘、每轮检查点 fsync、冷投影热点、search/脱敏固定 CPU 成本）。
