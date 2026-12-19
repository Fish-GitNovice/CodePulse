# CodePulse 全项目静态审查报告

- **日期**：2026-12-18（00:40 完成二次核验修订）
- **对象**：`src/codepulse/` 全部 475 个 Python 文件（182,758 行）＋ 门禁/构建配置
  （`pyproject.toml`、`.github/workflows/`、`scripts/*.py`、`scripts/*.json`、`tests/` 389 个测试文件）
- **方法**：只读静态阅读 + AST/文本全仓扫描 + 定向实测（实跑 1 个测试文件、内联脚本验证 2 个关键判定）。
  **未修改任何源码。**
- **配套记录**：`.workbuddy/memory/2026-12-18.md`

---

## 0. 结论摘要

| 级别 | 数量 | 编号 |
| --- | --- | --- |
| 严重（可直接导致未授权代码执行 / 确定性数据损坏 / 凭据泄露） | **0** | — |
| 高（P1：保护失效、核心功能失效、门禁缺口、兼容性风险） | **5** | H0、H1、H2、H3、H5 |
| 中（P2：特定条件下出错、可维护性、资源/性能） | **9** | M1–M9 |
| 低（P3：一致性、卫生） | **9** | L1–L9 |

**一句话结论**：安全敏感面（权限链、路径沙箱、SSRF、凭据掩码、原子写、并发锁、无人值守入口）
逐条核对后实现扎实，无严重级缺陷；但发现 **1 个主界面核心功能缺陷且有红灯测试佐证（H0）**、
**1 处保护逻辑因启发式过宽而 fail-open 并已实测复现（H1）**，此外一半以上代码在类型/覆盖率门禁之外。

**最优先的 3 件事**
1. 修 H0：`_is_valid_snapshot_path` 不认 `sessions/desktop/` 布局，桌面端产物快照回退整体失效；
   `tests/test_artifact_isolation.py` 当前 11 例 2 例失败。
2. 修 H1：`user_requested_file_replacement` 扫描整段历史且词表含「继续/修改」等泛词，
   历史里出现一次即对任意路径返回 `True`，三道成品保护守卫同时失效。
3. 修 CI 缺口（H5）：所有 job 只跑 Windows；同时 `desktop/` 163 文件 10.6 万行不在 mypy/覆盖率门禁内（H2）。

严重程度口径：**高**＝可导致数据丢失/保护失效/核心功能失效或显著抬高回归风险；
**中**＝特定条件下出错或可维护性/资源问题；**低**＝一致性与卫生问题。
优先级：**P1**＝本轮排期修；**P2**＝按迭代清理；**P3**＝顺手处理。

---

## 1. 高优先级（P1）

### H0 桌面端产物快照校验硬编码终端目录布局，快照回退在桌面端整体失效

- **涉及文件**
  - `src/codepulse/artifacts.py:146-155` `_is_valid_snapshot_path()`
  - `src/codepulse/artifacts.py:166-182` `resolve_artifact_source()`
  - 会话目录：`src/codepulse/sessions.py:201-210` `sessions_dir()`；作用域设置：
    `desktop/desktop_glass.py:345`、`desktop/desktop_glass_startup.py:174`、`cli.py:120`
  - 桌面调用点：`desktop/workspace/desktop_artifacts.py:751,1774,1862`、
    `desktop/shell/desktop_overview_state.py:1167`、`desktop/chat/desktop_chat.py:1985`
- **问题**
  - 校验写死 `parts[art_idx-2] == 'sessions' and parts[art_idx-3] == '.codepulse'`，
    只接受终端布局 `.codepulse/sessions/<id>/artifacts/<file>`；
  - 桌面端会话在 `.codepulse/sessions/desktop/<id>/artifacts/<file>`，
    此时 `parts[art_idx-2] == 'desktop'`，校验恒为 `False`；
  - 结果快照文件虽已写好（`capture_artifact_snapshot` 成功），`resolve_artifact_source`
    仍返回 `(原磁盘路径, False)`，桌面端"快照回退"永不生效。
- **实测证据**
  - `_is_valid_snapshot_path(Path(".../.codepulse/sessions/desktop/s1/artifacts/index.html"))` → `False`
    （同函数对 `.codepulse/sessions/s1/artifacts/index.html` 返回 `True`）；
  - 实跑 `tests/test_artifact_isolation.py`（`QT_QPA_PLATFORM=offscreen`）：**11 例 2 例失败**，
    分别是 `test_artifact_card_falls_back_to_snapshot_when_disk_file_overwritten_or_deleted`、
    `test_workspace_home_and_html_preview_work_with_session_snapshot`——两例恰好是使用 `window`
    fixture 的用例，而构造 `SilverDesktopApp` 会把作用域设为 `desktop`，与桌面真实进程一致。
- **影响**：桌面端"文件被别的会话覆盖/删除后仍打开本会话不可变快照"的隔离承诺整体失效，
  用户看到的是被覆盖后的新内容且界面无提示；两盏应绿的测试当前为红，且这两例不在
  `README` 的已知环境失败清单中，说明该路径没有被回归门禁守住。
- **修复建议**
  1. `_is_valid_snapshot_path` 允许可选客户端段：`.../.codepulse/sessions[/<client>]/<id>/artifacts/<file>`；
     更稳妥是直接校验 `resolved_snap` 位于 `sessions_dir(root)` 之下的某个 `artifacts/` 目录内，
     而不是按固定段数猜；
  2. 补参数化单测：terminal 与 desktop 两种布局都覆盖；
  3. 全局排查按 `.codepulse/sessions/<id>` 写死层级的其它位置（重点 `artifacts.py`、`session_cache.py`）。
- **优先级**：P1。

### H1 覆盖意图判定过宽，成品文件保护守卫实质失效（fail-open）

- **涉及文件**
  - `src/codepulse/artifacts.py:371-380` `_OVERWRITE_INTENT_HINTS`；
    `artifacts.py:382-408` `user_requested_file_replacement()`
  - 消费点：`artifacts.py:545`、`tool/files.py:355,372-373,548`
- **问题**
  - 函数把**整段会话历史的所有 user 消息**拼成一段文本，再
    `any(hint in combined for hint in _OVERWRITE_INTENT_HINTS)`；
  - 词表含 `继续`、`接着`、`更新`、`修改`、`调整`、`优化`、`这个文件`、`原有`、`之前`、`刚才`
    等高频日常词；只要历史中任意一条用户消息命中其中之一，该函数对 **任意路径** 返回 `True`；
  - 三个消费点因此退化：
    - `files.py:372-373`：`allowed = allow_overwrite_deliverable and (user_intent is not False)`，
      其中 `allow_overwrite_deliverable = bool(args.get("overwrite"))`。
      "用户本轮并未要求改这个文件"的硬拒绝分支（`user_intent is False`）几乎不可达，
      守卫退化为"模型自己传 `overwrite=true` 即放行"；
    - `files.py:548`：`edit` 的跨会话成品保护（`user_intent is False` 才拒）几乎不触发；
    - `artifacts.py:545`：运行级快照守卫 `if user_requested_file_replacement(...) is True: continue`
      ——**直接跳过快照**，后续 Bash/脚本把该成品覆盖后无法 `restore_violated_deliverables` 回滚。
- **实测证据**：调用真实函数（`Conversation` + `Message`）：
  - `["帮我做一个俄罗斯方块网页"]` → `index.html: False`，`report.docx: False`（正常）；
  - `["帮我做一个俄罗斯方块网页", "继续"]` → `index.html: True`，`report.docx: True`；
  - `["重做记账页面", "把这个页面的颜色改一下"]` → 任意路径均 `True`；
  - 现有测试 `tests/test_artifact_isolation.py:384-398` 只用"单条全新消息"验证硬拒绝，
    未覆盖多轮含泛词场景；`tests/` 中也没有直接引用 `user_requested_file_replacement`。
- **影响**：跨会话同名成品（`.html/.docx/.pdf/.svg` 等）可能被误覆盖且失去快照回滚保护；
  三道防成品错乱的守卫在同一条消息触发后同时失效，且失效不可见。
- **修复建议**
  1. 判定范围收敛到"**本轮**用户消息"（最后一条 user 消息或本轮新增，不含历史轮次）；
  2. 词表剔除泛词（`继续/接着/更新/修改/调整/优化/完善/升级/修复/这个文件/原有/原来/已有/现有/之前/刚才`），
     仅保留明确替换语义（如"重写/替换/覆盖/overwrite/replace/rewrite"）；
  3. `artifacts.py:545` 去掉 `is True` 跳过：快照"宁多勿漏"，仅在"文件名/stem 精确出现在本轮消息"时才可跳过；
  4. 补三条单测：历史含"继续"但本轮未提该文件 → 写仍拒绝、编辑仍拒绝、快照仍保留。
- **优先级**：P1。

### H2 桌面端 163 文件 / 105,657 行（约 58% 代码）在类型门禁与覆盖率门禁之外

- **涉及文件**：`pyproject.toml`（`[tool.mypy] files`、`[tool.ruff.lint] select`）、
  `scripts/coverage-baseline.json`、`scripts/check_types.py`、`scripts/check_coverage.py`
- **问题**
  - `mypy --strict` 只覆盖 `agent/ tool/ permission/ compact/ llm/ stream/ session/` 与
    `config.py sessions.py sessions_codec.py headless.py`（`disallow_untyped_calls=false`）；
  - 覆盖率门禁只有 `core` 一组：`agent/ tool/ permission/ compact/`，123 模块，基线 89.5%，容差 0.05%；
  - ruff 只启用 `E9,F63,F7,F82,F401,F841,B006`（7 条"必然错误"规则，不查复杂度/未用变量语义/import 顺序）；
  - 未纳入任何类型/覆盖率基线的规模：`desktop/` 163 文件 / 105,657 行、`glass/` 7 / 7,114、
    `tui/` 21 / 6,310、`automation/` 14 / 1,966、`command/` 13 / 867、`media/`、`documents/`、`render/`、`plugins/`。
- **影响**：一半以上代码的回归只靠 389 个测试文件兜底；桌面端重构（改基类、改 mixin、改信号连接）
  没有任何编译期/类型期保护；`automation`（无人值守定时执行）14 个模块仅 2 个测试文件按名对应。
- **修复建议**
  1. 对 `desktop/` 增量启用 `mypy --check-untyped-defs`（不强求 strict），把当前错误数写入
     棘轮基线（复用 `scripts/type-baseline.json` 机制，只许降）；
  2. 覆盖率基线增加第二组：`automation` + `mcp` + `permission/engine.py`，初始值取实测，
     只许不降；后续按迭代把 `glass/tui` 纳入；
  3. ruff 增补规则子集：`B`（bugbear 高危项）、`ASYNC`、`S`（bandit 高危项）、`SIM` 按需。
- **优先级**：P1（工程性风险）。

### H3 巨型模块与高耦合：113 个文件 ≥500 行（占全部代码 67%），433 处跨模块私有导入

- **涉及文件**
  - 最大文件：`glass/controls.py` 3,518 行（17 个 `__init__`、13 个 `paintEvent`）、
    `desktop/settings/desktop_settings_web.py` 3,471、`desktop/workspace/desktop_workspace_browser.py` 3,169、
    `desktop/workspace/desktop_workspace_panes.py` 2,721、`desktop/shell/desktop_panels.py` 2,617；
  - 导入枢纽：`desktop/theme/desktop_theme.py` 被 113 个模块导入，`desktop_typography` 68、`desktop_ui` 43。
- **问题**
  - 113 个文件 ≥500 行，合计 123,171 行（占全仓 67%）；
  - 433 处跨模块私有符号导入，分布在 85 个文件（如 `_expand_api_key`、`_BoundedSafeLoader`、`_decode`、
    `_PinnedTransport`、`_Glass*Mixin`、`_build_inline`），私有名事实上充当公共 API；
  - `controls.py` 一个文件塞入十余类控件（按钮、图标按钮、下拉、滑块、标签页等），职责边界靠类名约定；
  - 单函数过大：`desktop/settings/desktop_preferences_ui.py:102 _build_settings_inner`（337 语句）、
    `desktop/provider_editor.py:396 _build_inline`（166 语句）、`desktop_automation_ui.py:936 __init__`（144 语句）。
- **影响**：改动半径不可预测；任意一次私有改名即跨模块破坏；`desktop_settings_web.py` 同时是
  `except: pass` 最密集文件（19 处），排障与拆分成本高。
- **修复建议**
  1. 被跨模块引用的私有符号升格为公共 API（在各自模块 `__all__` 中声明），随后在
     `tests/test_architecture_boundaries.py` 中禁止私有符号跨包导入（该测试已存在，扩白名单即可）；
  2. `glass/controls.py` 按控件类别拆分（纯移动、不改行为），用 `tests/test_appearance_*` 回归；
  3. 两个 160+ 语句构建函数按区块拆小，目标单函数 ≤60 语句。
- **优先级**：P1（可维护性/扩展性的根因）。

### H5 CI 仅 Windows，POSIX / `fcntl` / `os.chmod` / `ptyprocess` 路径零验证

- **涉及文件**：`.github/workflows/tests.yml`（`lint`/`gates`/`regression`/`distribution` 全部
  `runs-on: windows-latest`）；平台分支：`mutations.py`（`msvcrt` vs `fcntl`）、
  `team/mailbox.py:38-44`、`permission/os_sandbox.py`（Windows Job Object/受限令牌）、
  `tool/bash.py`（`winpty`）、`sessions.py`（Windows 删除句柄重试）
- **问题**：CI 从未执行 POSIX 分支（`fcntl.flock`、`os.chmod` 权限位、`ptyprocess/pyte` 终端路径）；
  `README` 记录了 3 个本机环境相关失败用例
  （`test_path_sandbox_resolves_symlink_and_new_children`、`test_setup_symlinks_large_dirs`、
  `test_mailbox_concurrent_send_and_consume`）仍在默认集合中，未做隔离或标记。
- **影响**：任何"跨平台可用"的承诺缺乏验证；环境敏感用例会让回归出现与改动无关的红点，
  削弱门禁可信度（也与 H0 的两盏红灯混在一起，真问题容易被当成环境噪声）。
- **修复建议**
  1. `tests.yml` 增加 `ubuntu-latest` job，跑 `-m "not qt"` 核心集（agent/tool/permission/compact/team/mcp）；
  2. 把上述 3 例标记 `@pytest.mark.env_sensitive` 并在 `scripts/run_regressions.py` 显式列出，
     默认门禁跳过、单独 nighty 跑；
  3. 同步补登记 H0 的两个失败用例到已知问题清单，修复前先让门禁可区分"已知红"与"新红"。
- **优先级**：P1。

---

## 2. 中优先级（P2）

### M1 邮箱 peek→consume 非原子，窗口期内到达的消息被标记已读后丢弃

- **位置**：`team/member_cli.py:58-60`（先 `mailbox.read()` 只读）、
  `team/mailbox.py:164-194`（`receive()` 一次性把所有未读置 `read=True`）
- **问题**：`read()` 不消费；循环末尾 `receive()` 全量消费。两次调用之间到达的新消息
  会被标记已读但只存在于"旧快照"之外，调用方从未处理；`receive(exclude_types=...)` 只按类型过滤，
  没有"仅消费指定 id"的能力。
- **影响**：团队/子 Agent 协同偶发"指令已读但从未执行"，表现为随机卡住或计划审批被跳过，日志无线索。
- **建议**：`FileMailbox` 增加 `ack(ids)`（或 `receive(ids=...)`），调用方改为 `read() → 处理 → ack(ids)`。

### M2 进程级可变全局状态缺少重置钩子

- **位置**：`team/mailbox.py:109 _EMPTY_MAILBOX_STAMPS`；`sessions.py:121 _sync_warned`、
  `sessions.py:176 _client`；`mcp/manager.py:27 _SERVER_COOLDOWNS`
- **问题**：四个模块各自持有全进程共享字典/集合；`_EMPTY_MAILBOX_STAMPS` 满 256 条整体 `clear()`；
  `_SERVER_COOLDOWNS` 只在再次查询同一 key 时才检查过期，不同 cwd/config 组合的 key 永不淘汰；
  `_client` 是单值全局。
- **影响**：常驻桌面进程内存缓慢增长；用例间互相污染需手工 reset；多客户端并发时作用域依赖写入时序。
- **建议**：收敛到可注入的 runtime/context 对象并提供 `reset_for_tests()`；
  `_SERVER_COOLDOWNS` 改有界 LRU（`OrderedDict`）；stamp 缓存改逐条淘汰。

### M3 `automation/store.py` 每次操作新建一条 SQLite 连接

- **位置**：`automation/store.py:59-67` `connect()`（`finally: db.close()`），
  `put/get/list/delete/finish/recover_interrupted` 全部 `with self.connect()`
- **问题**：一次任务运行内多次往返（读 revision、回写状态、`finish`）各自 open/close，WAL 下重复建 page cache。
- **影响**：定时任务密集触发时 IO 放大、`database is locked` 概率升高。
- **建议**：改长连接 + `threading.local`（参照 `execution.py` 的 `ExecutionJournal`），或提供一次任务复用一条连接的 `batch()`。

### M4 敏感配置写入警示依赖路径字面匹配，且解析失败静默降级

- **位置**：`permission/engine.py:59-71` `sensitive_config_reason()`
- **问题**：`base.resolve(strict=False)` 失败只 `except ...: pass` 退回未解析路径（恰好是要识别的重解析点场景）；
  逐段比对只做 `lower/rstrip(". ")`，Windows 8.3 短名（`PROGRA~1`）、`\\?\` 前缀、UNC 写法不归一；
  它只是提示文案，不阻止写入。
- **影响**：可构造"写 `.mcp.json`/hooks 配置但不弹专项警示"的路径；项目沙箱内该写入本来允许，此提示是唯一提醒。
- **建议**：比对前统一 `normcase + win_long_path`；解析失败按命中处理（fail-closed 给提示）；
  `.mcp.json` / `.codepulse/config.yaml` / hooks 目录写入升为强制确认。

### M5 大量静默吞异常（256 处 `except ...: pass`，覆盖 110 个文件）

- **位置**：最密集：`desktop_settings_web.py`(19)、`process_runtime.py`(12)、`mcp/client.py`(9)、
  `desktop_glass_account.py`(9)、`desktop_workspace_terminal.py`(8)、`artifacts.py`(8)、`sessions.py`(7)、`tool/search.py`(6)
- **问题**：进程回收、MCP 传输、快照读失败等路径的 `pass` 把失败变成静默无操作。
- **影响**："有时没杀掉进程/没恢复快照/请求没发出去"无日志可追。
- **建议**：`process_runtime.py`、`artifacts.py`、`mutations.py`、`public_http.py` 每处补日志与计数；
  纯 UI 路径统一 `contextlib.suppress` 便于检索。

### M6 Windows 原子替换不保留原 ACL/属主，`mode` 参数在 Windows 是空操作

- **位置**：`mutations.py:77-100` `atomic_write_bytes()`（docstring 声明"ACL 收紧是替换后调用方职责"）；
  `config.py::_atomic_write_text` 有 `icacls`，`mailbox.atomic_json`、`sessions` 等调用方没有
- **问题**：`os.replace` 后新文件继承目录 ACL；原文件被手工收紧为"仅当前账户"时替换后放宽；
  `os.chmod(temporary, mode)` 在 Windows 只影响只读位。
- **影响**：凭据类/信任类文件在多用户机器上可被同机其他账户读取。
- **建议**：把 Windows ACL 收紧下沉到 `atomic_write_bytes`（`os.replace` 成功后默认执行，失败告警一次）。

### M7 单会话归档目录无容量/条数上限

- **位置**：`tool/base.py:168`（`raw-<sha256[:12]>` 归档）、`compact/state.py:120`（`tool_results_dir` 仅 `mkdir`）、
  `compact/layer1.py:313-355`（溢出归档，只在覆写时 `unlink`）
- **问题**：原始输出归档与会话同生命周期，无 LRU、无总字节限额；`Read` 还能把该目录文件当普通文件读入。
- **影响**：长会话磁盘占用不可控。
- **建议**：按会话设字节预算（如 64 MB）与条数上限，超限按 mtime 淘汰最旧。

### M8 模块级循环依赖：11 个环，最大 79 个模块；核心层也有 9 模块环

- **位置**（AST 建图 + Tarjan，文件级）
  - 79 模块：`desktop.chat.desktop_activity* / desktop_chat* / desktop.automation.*` 一整簇；
  - 9 模块：`child_env`、`config`、`hook.engine`、`hook.executor`、`hook.loader`、
    `permission.os_sandbox`、`plugins.manifest`、`plugins.store`（+1）；
  - 5 模块：`desktop.theme.{desktop_combo_popup,desktop_popup,desktop_scaling,desktop_tooltip,desktop_ui}`；
  - 4 模块：`documents.document_{images,layout,structure,text}`；`media.comfyui_{image,presets,video}/image_generation`；
  - 3 模块：`mcp.{catalog_cache,client,manager}`；2 模块：`conversation/llm`、`memory.extractor/memory.manager`。
- **影响**：环形导入把初始化顺序变成隐式契约（`config` 与 `hook.engine`/`plugins.store` 互引），
  顶层导入改动即可能 `ImportError`/半初始化；拆分 `desktop_chat` 必然牵动整簇。
- **建议**：核心 9 模块把共享常量/类型下沉到无依赖的 `contracts` 模块或显式延迟导入；
  增加一条断言"非 desktop 核心包无环"防止继续扩大。

### M9 工作区 worktree 删除兜底会留下半清理状态（原 H4，核验后降级）

- **位置**：`worktree/manager.py:288-306` `_remove_path()`；保护逻辑：
  `worktree/git.py:98-116 has_worktree_changes()`（git 出错返回 `True`，fail-closed）
- **核验结果**：`exit()`(:198)、`remove()`(:213) 均先查 `has_worktree_changes`；`auto_cleanup()` 捕获异常即保留；
  `sweep_stale()` 同时查 `has_changes` 与 `has_unpushed` 且失败跳过。**"直接删掉未提交内容"的主场景不成立。**
- **剩余问题**：`git worktree remove --force` 失败后对仍存在的目录执行 `shutil.rmtree(path, ignore_errors=True)`，
  失败被吞，随后仍执行 `git branch -D` 与元数据删除（:300-306），可能留下"目录残留、分支与元数据已删"。
- **影响**：脏目录/文件被占用时需要手工收拾；不构成确认的数据丢失路径。
- **建议**：`rmtree` 去掉 `ignore_errors=True`，失败即抛出并跳过后续 `branch -D` 与元数据删除。

---

## 3. 低优先级（P3）

| 编号 | 位置 | 问题 | 影响 | 建议 |
| --- | --- | --- | --- | --- |
| L1 | `config.py:217-260` `_expand_api_key` | 仅整串 `${VAR}` 走 fullmatch；其它形式退回 `expandvars`，`sk-abc$X` 混写不被拒绝，与 docstring 声称不符 | 与文档语义不一致，校验弱于预期 | 含 `$` 的串只接受 `${VAR}` fullmatch，其余拒绝或按字面量 |
| L2 | `tool/bash.py` `_start_background` | 后台启动分支不重复调用 `validate_run_options`（`bash.py:185`、`engine.py:498` 各调一次） | 纵深防御少一层，未来新增入口易漏 | 入口再调一次（幂等） |
| L3 | `team/mailbox.py:148-167` | `read/receive` 在锁外比对 `_EMPTY_MAILBOX_STAMPS`，命中即返回 `[]` | 极端时序下消息延迟一轮（0.5s 量级）才被看到，不丢失 | 把 stamp 判定挪进锁内 |
| L4 | `tool/web.py` `_get_pinned_client` | `_PINNED_CLIENT_POOL` 以 loop 对象为键的普通 dict，loop 关闭后条目残留 | 反复新建事件循环的进程残留已关闭 `AsyncClient` | 改用 `WeakKeyDictionary` 或注册 loop 关闭回调 |
| L5 | `desktop/settings/desktop_plugins.py:39` | 3 个 ruff `F401` 未使用导入（`inspect_archive_bytes`/`inspect_zip_file`/`install_from_zip`） | 门禁带红/靠豁免，误导阅读 | 删除或接入真实入口 |
| L6 | `sessions.py` `Writer` + `delete_session` | 会话以 `open("ab")` 常开句柄写 JSONL；持有方未关 writer 时 Windows 删除靠重试兜底 | 句柄未释放时删除失败或留孤儿文件 | 改 tombstone 标记由持有方自删，或统一走 `session/controller.py` 关停 |
| L7 | `automation/server.py` `endpoint.json` | 先 `touch` 收紧 ACL → 写内容 → `os.replace`，中间存在"文件存在但为空"的窗口 | 并发读方需容忍空内容 | 读方对空内容退避重试，或文档写明 |
| L8 | `scripts/coverage-baseline.json` 与测试分布 | `automation`(14 模块)仅 2 个测试文件、`glass`(7)1 个、`plugins`(5)1 个、`worktree`(6)1 个 | 这些模块回归保护弱 | 与 H2 合并：至少给 `automation` 加一组纯函数/状态机用例 |
| L9 | `README.md` 已知失败用例 | 3 个环境相关用例仍在默认集合，未标记/隔离 | 回归红点与新问题混淆 | 与 H5 建议 2 合并 |

---

## 4. 正向核对通过（重点检查且未发现问题的部分）

以下位置逐行/抽段核对，未发现越权、绕过、竞态类缺陷。**改动时不要打破这些约束。**

1. **权限判定链**：`permission/engine.py` 规则层 → 本轮任务范围（`TaskScope`）→ 权限档位；
   `run` 按 `&&` 分段评估且整串精确规则优先于逐段 allow；`|;<>` 等元字符在
   `permission/commands.py:command_parts` 直接拒绝；`_strict_tokens` 拒绝含空白 token；
   项目任务白名单收敛到 `.venv/Scripts/python.exe -m pytest`、`npm/pnpm/yarn run test|build|lint`、`ruff check`。
2. **路径沙箱**：`permission/sandbox.py` 先 `resolve` 再判定；`call_grants` 用 `ContextVar` 做一次性项目外授权；
   `tool/base.py:BaseTool.path()` 不通过即抛 `SandboxViolation`；`tool/ctx.py` 的 `with_cwd` 用 `ContextVar` 而非全局 cwd。
3. **出网请求**：`public_http.py` 先解析并拒绝私网/回环（`public_target_async`），非回环走
   `AsyncPinnedTransport` 固定 IP 防 DNS rebinding；`http_redirects.SameOriginRedirect` 只允许同源跳转；
   插件/技能安装走 `open_public_stream`；`mcp/client.py` 对非 loopback 同样先校验。
4. **凭据边界**：`secret_guard.register_secret/redact`；`child_env.filtered_environment()` 白名单；
   `sessions.export_session` 递归 `redact`；`.codepulse/config.yaml`/`.env`/私钥由内置 deny 拦截且不可被
   `permissions.yaml` 覆盖（`rule.py:secret_file_reason`）。
5. **写盘与并发**：`mutations.atomic_write_bytes`（随机临时名 + fsync + `os.replace` 重试）；
   `file_lock`（`msvcrt`/`fcntl` 内核锁，进程崩溃自动释放）；`EventJournal`/`Writer` 追加写；
   `approval_lock` 串行化审批；`team/mailbox.file_lock` 用稳定锁文件避免 unlink 竞态。
6. **执行完整性**：`agent/runner_tools.py` 的 `_resolve_ask` 串行化、写后回读核验（`check_write`）、
   失败后不确定指纹 `_uncertain_calls`、steering 中断宽限 + 补写中断结果；
   `execution.py` 的 `intent/complete/checkpoint` 三段账本。
7. **压缩层**：`compact/layer1.py` 溢出归档写后回读校验 sha256；超大工具输出截断并保留原文引用；
   读写参数省略与旧图片剥离的判定均按消息位置，不依赖全文关键词。
8. **无人值守入口**：`automation/runner.py` 的 `no_interactive_approval` 一律 deny；
   `resume_from` 只允许收紧权限档位并校验执行来源/MCP 指纹；`automation/server.py` 仅绑 `127.0.0.1:0`、
   Bearer 用 `hmac.compare_digest`、拒带 `Origin` 的请求、请求体上限 128 KB。
9. **Hook 语义**：`hook/engine.py:dispatch` 用占位防同一条 `only_once` 并发重入；`reject: true` 规则失败按拦截处理；
   `hook/executor.py` 退出码 2 或输出 `{"decision":"block"}` 拦截，HTTP 走同源重定向。
10. **全仓扫描结论**：类内同名方法覆盖 0 处（重复定义均为不同类或 property setter）；
    `eval/exec` 0 处（命中均为 `dialog.exec()` 等）；`pickle` 0 处；`os.system` 0 处；`tempfile.mktemp` 0 处；
    `yaml.load` 均带 `_BoundedSafeLoader`；`async def` 内无 `time.sleep/subprocess.run` 阻塞调用；
    未显式 `encoding` 的 `open()` 0 处；SQL f-string 仅 `execution.py:305-307` 且只拼 `?` 占位；
    `shutil.rmtree` 20 处均有受控父目录校验或属 clean 兜底；`shell=True` 仅 `background.py:310`（设计用途）。

---

## 5. 审查范围、未覆盖与残余风险

**已逐行/抽段阅读**：`permission/`（engine/sandbox/commands）、`tool/`（base/bash/files/ctx/web 片段）、
`agent/`（budget/runner_tools 全量、runner 前半）、`compact/`（layer1/budget/state）、`execution.py`、
`mutations.py`、`sessions.py`、`session/`（controller/backends）、`mcp/`（client/manager）、
`automation/`（runner/store/triggers/server）、`hook/`（engine/executor）、`worktree/`（manager/git）、
`skills/trust.py`、`plugins/`（manifest/installer/store）、`team/`（mailbox/manager）、`config.py`、
`public_http.py`、`background.py`、`process_runtime.py`、`artifacts.py`、`pyproject.toml`、
`.github/workflows/tests.yml`、`scripts/coverage-baseline.json`。

**未做（因此风险仍在）**
- **全量测试未跑**：仅实跑 `tests/test_artifact_isolation.py`（11 例 / 2 失败，见 H0），
  其余 388 个测试文件未运行；并发类判断（M1、L3）未实测复现。
- **桌面端未逐文件审**：`desktop/` 163 文件中只精读了设置/工作区/聊天/主题入口及 H0 涉及的调用点；
  `glass/`、`tui/`、`media/`、`documents/`、`render/` 业务逻辑未逐行核对。
- **依赖未审**：未核对 `uv.lock` 中依赖的 CVE 与维护状态，未审计许可证兼容性。
- **平台行为未实机验证**：Windows Job Object/受限令牌、ACL 收紧、`\\?\` 长路径、POSIX 分支。
- **第三方代码执行面**：插件/技能安装后其 Python 代码与 MCP 服务进程以当前 OS 账号运行，
  沙箱与 `filtered_environment` 只约束环境变量与工作目录，不构成进程隔离——这是
  `docs/security-baseline.md` 已声明的设计边界，审查确认声明与实现一致，但边界本身仍在。

---

## 6. 建议修复路线（按性价比排序）

| 顺序 | 事项 | 工作量 | 说明 |
| --- | --- | --- | --- |
| 1 | 修 H0 + 补两种布局单测 | 0.5h | 先让 `test_artifact_isolation.py` 两盏红灯转绿 |
| 2 | 修 H1（范围收敛 + 去泛词 + 不跳快照 + 补 3 条单测） | 0.5d | 恢复三道成品保护守卫 |
| 3 | CI 加 `ubuntu-latest` 核心 job、隔离环境敏感用例并建"已知红"清单 | 0.5d | 让门禁能区分真红与噪声（H5/L9） |
| 4 | M6：Windows ACL 收紧下沉到 `atomic_write_bytes` | 1h | 一处修复覆盖所有调用方 |
| 5 | M9 残余：`rmtree` 去 `ignore_errors=True`、失败即中止 | 15m | 消除半清理状态 |
| 6 | M1：mailbox 增加按 id 消费 | 0.5d | 消除协同丢消息 |
| 7 | H2/H3/M8 专项：增量 `check-untyped-defs` 基线、私有符号公共化、核心包无环断言 | 按迭代拆 | 结构性治理，先立基线再逐步收紧 |

---

## 附录 A：二次核验修订记录

原初版报告（同日 00:20 输出）经定向补验后修订如下，编号沿用：

| 编号 | 变更 | 依据 |
| --- | --- | --- |
| H0 | **新增（高）** | 实跑 `test_artifact_isolation.py` 11 例 2 失败；`_is_valid_snapshot_path` 实测对 desktop 布局返回 `False` |
| H1 | 维持，补实测证据 | 内联脚本：`["帮我做一个俄罗斯方块网页", "继续"]` → 任意路径 `True`；现有测试只覆盖单条全新消息 |
| H4 → M9 | **纠正并降级 P1→P2** | `exit/remove/auto_cleanup/sweep_stale` 都有 `has_worktree_changes` / `has_unpushed`；剩余仅 `_remove_path:300` 的 `rmtree(ignore_errors=True)` |
| M8 | **新增（中）** | AST 建图 + Tarjan：11 个循环依赖组（79 模块桌面环 + 9 模块核心环等） |
| 其他 | 无新增高/中 | 20 处 `rmtree` 复核、SQL 拼接复核、`os.system`/`mktemp`/`shell=True` 全仓 0 命中（除设计用途） |

## 附录 B：复现命令

```bash
# 1) H0：实跑产物隔离测试（预期当前 2 例失败）
QT_QPA_PLATFORM=offscreen PYTHONUTF8=1 .venv/Scripts/python -m pytest \
  tests/test_artifact_isolation.py -q -p no:cacheprovider --basetemp=C:/cp_t/vr01

# 2) H0 根因：路径校验对 desktop 布局返回 False
.venv/Scripts/python - <<'EOF'
import sys; sys.path.insert(0, "src")
from pathlib import Path
from codepulse.artifacts import _is_valid_snapshot_path
for layout in (".codepulse/sessions/s1/artifacts/index.html",
               ".codepulse/sessions/desktop/s1/artifacts/index.html"):
    print(layout, _is_valid_snapshot_path(Path("C:/tmp/proj") / layout))
EOF

# 3) H1：多轮历史下覆盖意图判定返回 True
.venv/Scripts/python - <<'EOF'
import sys; sys.path.insert(0, "src")
from pathlib import Path
from codepulse.artifacts import user_requested_file_replacement
from codepulse.conversation import Conversation, Message
for msgs in (["帮我做一个俄罗斯方块网页"], ["帮我做一个俄罗斯方块网页", "继续"]):
    c = Conversation()
    for m in msgs: c.history.append(Message("user", m))
    print(msgs, "->", user_requested_file_replacement(c, Path("index.html")))
EOF
```
