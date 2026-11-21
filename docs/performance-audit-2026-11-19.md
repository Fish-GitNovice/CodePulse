# 性能审计与修复：2026-11-19

桌面端之外的核心链路（agent 流水线、工具层、会话层、服务层、文档解析）全面过了一遍，
桌面端沿用 desktop-perf-notes.md 的既有结论。两个探针代理 + 三段 cProfile
（`scripts/bench_desktop.py --profile`、restore 段独立 profile、逐项 micro-bench）。

## 已修复（全部有回归测试，`tests/test_performance_20261119.py` + 各域测试组）

### 1. 会话恢复：链接落点缓存（restore_300 6.9 s → 4.0 s，−42%）
`desktop_chat_code.relative_file_href` 每个候选 token 都要付 `Path.resolve(root)`
（~90 µs）+ `Path.resolve(candidate)`（~95 µs）+ `is_file()`（~9 µs）。两处改动：

- `resolved_root`：项目根的 resolve 结果按 TTL 缓存（目录结构不随消息变化）；
- **is_file 提前**：交付正文里大多数候选 token 并不存在，一次 `is_file()`（9 µs）
  先挡掉，不再走昂贵的 resolve——不存在的候选从 227 µs 降到 **12 µs**。

实测 `restore_300` 6879 → ~4000 ms（两次基线确认）；`window_build` ~570 ms。

### 2. 文档读取：按文件指纹缓存探针与提取（read 翻页不再整条管线重跑）
`read` 对文档是分页返回的，此前**每一页**都重跑：PDF 探针子进程（冷启动解释器
0.5–2 s）→ pypdf 全文提取 → 可能的整轮 OCR（预算 20 页/60 s）。两处按
`(normcase 路径, mtime_ns, size)` 指纹缓存，文件被修改即失效：

- `pdf_probe.probe_pdf`：成功结果缓存（16 份上限，失败不缓存）；
- `document_text.read_document`：提取结果缓存（4 份 × 192 KB 上限，失败不缓存）。

翻同一份文档的第 2、3 页现在只付分页切片的成本。

### 3. find/search：清单缓存接入 budget 路径 + 相对路径快速通道
Glob/Grep 每次调用都传 `budget`，而 `_iter_paths` 只要 budget 非空就走未缓存路径
——`FileListCache`（TTL 2 s）在这两条最高频工具上**永远不命中**，每次调用都
spawn `git ls-files`。三处改动：

- `search_cache.files` 接受 budget：loader 被 deadline 打断（`reasons` 非空）时
  **不缓存部分清单**，完整清单正常缓存；
- `_iter_paths` 统一走缓存：千文件仓库 warm 枚举 **58 ms**（原实现每次都是
  cold 级，含 git 子进程 ≈ 0.3–3 s）；
- `_clean_relative` 快速通道：candidate 相对 root、无 `..`、中间目录无
  symlink/junction（检查 `FILE_ATTRIBUTE_REPARSE_POINT`——`Path.is_symlink`
  不认 junction）时跳过逐文件 `Path.resolve`（0.1–0.3 ms/文件）；任何拿不准的
  形状落回完整 `sandbox.contains`，快慢路同语义。

### 4. 权限判定：候选路径只解析一次（每工具调用省 5–20 ms）
`RuleSet._matches_rule` 此前在**每条规则**的循环里重复 `Path.resolve` 候选值——
解析只依赖 `(value, cwd)`。现在 `evaluate()` 解析一次传下去；精确规则的 pattern
解析也按内容缓存。30 条规则 + review_ui 双路径检查时收益最大。

### 5. TUI 启动链：切断 httpx
`tui/app.py` 顶层 `from ..tool import InstallSkillTool` → `install_skill` →
`skills/install` → 顶层 `import httpx`：终端入口每次启动多付 ~0.3 s。导入压到
`_install_from_url` 使用点（与 desktop_glass 对同一依赖的处理一致）。验证：
导入 `InstallSkillTool` 后 `httpx not in sys.modules`。

### 6. 零碎
- `dangerous_command_reason`：`_reveal_substitutions` 提出模式循环（原来 26 条
  模式每条重算一次同一字符串）；
- `shutil.which` 按名缓存（`git_runtime._git_executable` / `shell_runtime`）：
  每条 git/run 命令省一次全 PATH 扫描；找不到的空串同样缓存，中途装 Git 重启生效；
- 团队成员进度档案从每事件一次 fsync（30 工具任务 ≈ 60–100 次）节流到 2 s 一次，
  结束/异常路径补最后一次。

## 尝试后回退（契约守护）

- `Registry.definitions()` 共享快照缓存：既有测试
  （`test_registry_definitions_and_enable_disable`）明确守护"调用方可原地修改
  返回的 schema 而不回写"的深拷贝契约。省这 5–15 ms/轮不值得破坏契约，回退
  并在原地把契约写进注释。

## 明确不做（记录理由）

- **流式每 chunk 的 `review_visible_chars` 全量正则**（桌面默认路径，每 token
  1–3 ms）：增量前缀方案要处理跨行保护段的边界，需要专项实现与验收；
- **每条消息落盘的 fsync**（事件循环线程上）：把 fsync 从逐条改为周期性会改变
  崩溃恢复的持久性窗口，需要产品决策；
- **web_fetch/web_search 的 AsyncClient 池化**（每次联网多付一次 TLS 握手，
  0.5–2 s）：改动中等， pinned transport 的按 host 缓存需要与 SSRF 校验链
  协同，留作后续；
- **task 档案启动懒恢复**、**MCP HTTP keep-alive**（重定向语义）、
  **formulas 常驻 worker**（进程管理）：改动面/风险与收益不成比例；
- **token 估算重复扫描、request_trace 全量 hash、TurnTrace 每事件 open/close**：
  每轮几十 ms 级，等有长上下文投诉再动。

## 测试

`tests/test_performance_20261119.py`（8 项）+ 各域回归：搜索 55、权限 200、
工具/MCP/git/chat-links 148、文档相关 194——共 403 项全绿，ruff 清洁。
顺手修掉一个既有红测试：`test_real_remote_roundtrip_and_divergence` 用本地路径
做 remote/clone，被 2026-11-17 安全修复（本地 URL 硬拒）拒绝——origin/clone 改由
原生 git 配置，file_exists 断言改用 scp 形式 URL（执行期、连网前抛出）。
