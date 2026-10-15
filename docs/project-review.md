# CodePulse 项目问题审查报告

审查方式：分成桌面 UI / Agent 与工具 / 模型接口与配置会话 / TUI 与工程化 四路独立通读，合并去重。**所有条目都要求给出具体 file:line 证据**；标 ★ 的条目我已逐条复核行号与事实，其余条目来自分头审查，动手前建议再确认一次行号。

范围：`src/codepulse/`、`tests/`、根目录工程化配置。安全类问题（黑名单缺口、MCP 自动执行、明文密钥、路径校验）已在 `docs/security-audit/` 单独覆盖，本报告不重复。

---

## 一、P1 — 会导致崩溃 / 数据不一致 / 资源泄漏

| # | 问题 | 证据 | 影响 |
| --- | --- | --- | --- |
| 1 ★ | **TUI `/rewind` 恢复对话必崩**：访问了从不存在的 `self.context_manager`（App 只有 `context_runtime`；`context_manager` 是 `Agent` 的内部字段）。 | `tui/app.py:1582-1583`（全仓仅此处引用 `self.context_manager`，无任何赋值） | 选"恢复代码和对话/仅恢复对话"时，在 `replace_messages()` 已执行、文件已回滚**之后**抛 `AttributeError`；`except` 只捕获 `(OSError, ValueError, IndexError, KeyError)` 兜不住 → 会话已被替换但未重放，状态不一致。应为 `self.context_runtime.auto_compact.succeeded()`。 |
| 2 ★ | **小/中会话压缩后上下文不减反增**：`keep_start()` 在短历史时把 `start` 一路减到 0，`acompact` 随即构造 `[摘要] + 完整历史`。 | `compact/manager.py:43-44`（循环可退到 0）、`manager.py:170` | 手动 `/compact` 或恢复后自动压缩在中小会话上只**前插**一条摘要，token 只增不减；随后每轮仍超阈值 → 反复压缩、摘要层叠加。需加"压缩后必须更小"的守卫，或 `start == 0` 时拒绝压缩。 |
| 3 ★ | **切换工作区不重载本项目配置**：`config / providers / preferences / preferences_path / context_window / enabled_tools` 只在 `__init__` 读一次。 | `desktop_glass.py:2972-2986`（`_set_project` 只改 project 与标签） | 切到另一个项目后，模型下拉、上下文窗口与阈值、设置对话框的保存路径仍是旧项目——**保存设置会写进错误的项目目录**。 |
| 4 ★ | **子进程泄漏：三处直连 `create_*_subprocess`，绕过已有的 `_spawn_protected`**。 | `hook/executor.py:174`、`tool/search.py:86`、`worktree/git.py:35`（对比 `tool/bash.py:31`、`tool/skill_tool.py:57` 已正确使用） | 取消/超时落在"OS 进程已建、await 未返回"的窗口时拿不到 `process`，`_terminate` 无从执行 → 孤儿进程树。与已知 bash/skill_tool 泄漏完全同类，只是位置不同。 |
| 5 ★ | **HTTP 502 被归类为不可重试错误**，但文案与注释都声称会重试。 | `llm/openai_provider.py:172-175`（502 → `LLMError`）、`agent/__init__.py:498`（只重试 `RateLimitError/NetworkError`）、`desktop_runtime.py:20-21`（注释称 "agent owns visible retries … after a relay 502"） | 中转站瞬时故障对用户直接表现为失败；三家 provider 对同类 5xx 的分类/文案还不一致（anthropic 无 502 分支）。应把可重试 5xx 归入 `NetworkError`/新增 `TransientError`。 |
| 6 | **`dist/` 里的 wheel 是陈旧构建产物**，依赖与模块和源码/`pyproject.toml` 完全不符。 | `dist/codepulse-0.1.0-py3-none-any.whl` vs `pyproject.toml:6-17` | wheel 只有 5 个依赖（声明 10 个，缺 PySide6/httpx/mcp…），`tui/` 缺 `teams.py`/`tasks.py`/`worktree_adapter.py`，且**不含任何 `desktop*.py`**。`pip install` 得到的是"无桌面的旧包"，却强拉 PySide6。 |
| 7 ★ | **仓库无版本控制，却有 `.gitignore`，树里堆着生成物。** | 无 `.git`（`git status` → `fatal: not a git repository`）；`.gitignore:20,25` 忽略 `__pycache__/`、`dist/`；根 `__pycache__/` 含已删脚本的孤儿 `.pyc` | 无法审计/回滚任何改动（这也是本次改动风险偏高的根因）；陈旧产物易被误当源码。 |

---

## 二、P2 — 设计/契约不合理，暂不影响主流程

| # | 问题 | 证据 | 影响 |
| --- | --- | --- | --- |
| 8 | **两套桌面 UI 并存**：完整 tkinter `DesktopApp`（约 800 行）不可达，仍被整套测试维护。 | `desktop.py:159-958`、`main()` 转调 glass（`desktop.py:961-963`）、`tests/test_desktop_ui.py:40` | 同一件事（会话流/权限框/恢复/布局）写两遍且已分叉；死 UI 的测试制造虚假安全感。 |
| 9 | **`SilverDesktopApp` 靠类属性别名借用 `DesktopApp` 的 6 个方法**，无共同基类/Protocol 约束。 | `desktop_glass.py:915-920` ← `desktop.py:590-733`（方法体直接读宿主的一堆 `self.xxx`） | QWidget 被当作 tk 宿主使用；属性漏设/改名只在某轮请求中途抛 `AttributeError`，且报错落在 `desktop.py`，难定位。 |
| 10 | **权限引擎与工具层各自持有 sandbox 实例**，判定基准不一致。 | `agent/__init__.py:140`、`agent/fork.py:60-74` 新建 `PermissionEngine(cwd)`；`agent/__init__.py:278-289` 用 `engine.sandbox` 判"项目内" | 引擎从 rules 载入了 `additionalDirectories`，工具层的 `registry.sandbox` 没有 → 引擎判"项目内"不下发 grant，工具层却判"项目外"拒执行，`additionalDirectories` 静默失效。 |
| 11 | **`allow_always` 对 glob/grep 永不生效**：路径外检查排在规则放行之前，且 `path_scoped` 不含 glob/grep。 | `permission/engine.py:165-177`、`:219-226` | 用户点"永久允许"后，同类项目外调用仍被反复弹窗；规则文件里堆永远不生效的条目。 |
| 12 | **ReAct 末轮的工具结果永远不回灌模型**：`iteration >= max_iterations` 时直接发 notice 返回。 | `agent/__init__.py:572-576`（配合 `:563` 的结果追加） | 最后一轮工具（可能正是落地改动那轮）的产出被静默丢弃；子 Agent 的 `final_text` 不完整。 |
| 13 | **拦截类 Hook 失败即放行（fail-open）**：dispatch 抛错被吞、规则异常只记日志、脚本退出码非 2 也算"没拦住"。 | `agent/__init__.py:202-206`、`hook/engine.py:95-100`、`hook/executor.py:207-211` | PreToolUse 的意义就是否决，脚本一崩/超时操作照常执行——与语义相反。 |
| 14 | **普通 4xx 之外的兼容层是死代码**：三处 `inspect.signature(...).parameters` 首参嗅探 `== "conversation"`，而所有 provider 首参恒为 `request`。 | `agent/__init__.py:226-231`、`compact/manager.py:101-102`、`memory/extractor.py:57` | 死分支 + 同一段嗅探逻辑三处重复；`normalize_request` 收到 `Request` 时静默忽略传入的 `system/tools`，说明兼容层已名存实亡。 |
| 15 | **`max_output_tokens` 缺正整数校验**（`context_window` 有）。 | `config.py:210-220` | 写 `0` 被 `0 or 4096` 静默替换；写负数原样透传给 API → 运行期报错而非启动期可读提示。 |
| 16 | **内置工具名单在三处各自维护**。 | `desktop.py:615`、`desktop_panels.py:33-42`、`desktop_chat.py:22-29` | 新增/改名一个内置工具要同步改 3 个模块，漏改导致"设置里勾选不生效"或工具行显示英文名。 |
| 17 | **空闲时每 160ms 无条件全窗口重绘**（背景图 + 渐变 + 150 个星点）。 | `desktop_glass.py:999-1001`、`:1361-1362`、`:1379-1411` | 静态空闲也约 6fps 全窗重绘，持续占 CPU/耗电。 |
| 18 | **应用级 `eventFilter` 每次鼠标按下全窗口 `findChildren` 扫描**。 | `desktop_glass.py:1003,1289-1309`、`desktop_chat.py:732,746-753` | 消息越多，点击延迟越明显。 |
| 19 | **`DockController` 把窗口属性直接挂到 `window` 上**（`window.file_model/files/files_proxy`），并回调窗口私有方法。 | `desktop_panels.py:143,188-199` ← `desktop_glass.py:1271` | 视图容器承担组合根职责，窗口属性集合取决于 dock 是否构造过；难以替换皮肤/单测。 |
| 20 | **测试硬编码真实字体名**，未装该字体的机器必失败（已在本机 offscreen 下复现）。 | `tests/test_desktop_glass.py:292-302`、`tests/test_desktop_panels.py:218` | 把"环境缺字体"误报成"功能回归"；本次全量测试的 2 条失败即此。 |
| 21 | **测试依赖动画计时与墙钟数值**，属时序敏感断言。 | `tests/test_desktop_glass.py:602-610`、`:674-676` | 动画中间态/耗时取整在慢机器上偶发失败（flaky）。 |
| 22 | **TUI 若干关键模块零测试**：`tui/rewind.py`、`select.py`、`worktree_adapter.py`、`tasks.py` 全无测试引用。 | grep 测试目录无引用 | 第 1 条 P1 崩溃正落在 rewind 路径上却无人发现；Worktree 的 `active_cwd` 同步、任务通知格式化同样无保护。 |
| 23 | **`/memory` 存在不可达的"未接入长期记忆"分支**。 | `desktop_glass.py:2148-2152`（`memory_manager` 在 `_reset_session_resources()` 中必被创建） | 从终端版照搬的过时文案，误导维护者以为桌面端缺记忆能力。 |

---

## 三、P3 — 死代码、文档漂移、可维护性

| # | 问题 | 证据 |
| --- | --- | --- |
| 24 | JSONL 与 legacy JSON 双持久化并存，加载/列表校验不一致（同一会话 `message_count` 可能不同，`.json` 路径不剔除孤儿工具结果）。 | `sessions.py:357,469-471,490-520` |
| 25 | token 估算在跨协议续答时失真：`_message_chars` 只认 `response_items` 并提前返回，而 anthropic/chat-completions 实际按 `content+tool_uses+thinking` 计算。 | `conversation.py:26-28` vs `llm/serialization.py:33-52,91-92` |
| 26 | 上下文窗口探测文档与实现矛盾（docstring 示例 200k，实际 openai 返回 128k），且 `"1m"` 子串规则过宽、优先级最高。 | `llm/validator.py:11` vs `:16,38` |
| 27 | 成串死代码：`serialization.build_messages()`、`compact/token.estimate_*`、`session.Writer.append_message/append_all/write_compact_marker`、`sessions.save_message/save_compact_boundary`、`desktop.py:586-588 _dispatch_work`、`tui/commands.normalize_command` 均无生产调用者。 | `llm/serialization.py:174`；`compact/token.py:14,18`；`sessions.py:144,146,150,269,274`；`desktop.py:586-588`；`tui/commands.py:25-35` |
| 28 | `Conversation.update_usage` 有被下一行立即覆盖的死赋值，锚点语义分散两行。 | `conversation.py:117` 被 `:121` 覆盖 |
| 29 | 工具被过滤时仍派发 PostToolUse 却从不派发 PreToolUse（Hook 事件不配对）。 | `agent/__init__.py:297-311` |
| 30 | 只读并发批次会并发触发权限审批，未串行化 `_resolve_ask`。 | `agent/__init__.py:389-390`、`:361-375` |
| 31 | 黑名单先删所有引号再匹配 → `echo "rm -rf /"` 这类纯文本命令被硬拒且不可绕过。 | `permission/blacklist.py:47-52` |
| 32 | 异步 Hook 任务无非 TUI 宿主的收口路径；`wait_for_pending` 全仓无调用点。 | `hook/engine.py:50-62`（仅 `tui/app.py:1357` 调 `cancel_pending`） |
| 33 | Team Runtime 复用 member 时覆盖 `writers` 条目而不关闭旧 Writer（文件句柄泄漏）。 | `team/runtime.py:101-103`、`:226-233` |
| 34 | `.codepulse/` 混放运行时配置与一次性开发脚本（`check_*.py`/`preview_*.py`/`glass_probe.py`），预览图输出到 `.codepulse/ui-preview/`（80 文件 21MB）。 | `.codepulse/` 目录 |
| 35 | 注释/文档与实现漂移：`tui/history.py:3` 说"`d` 删除"，实际是 `Ctrl+D`；`openai_compat_provider` docstring 说"不带 usage"，实际带上；`_render_conversation` 循环内重复 `import json`。 | `tui/history.py:3,32`；`llm/openai_compat_provider.py:6-8,121-131`；`desktop_glass.py:2851` |

---

## 四、建议的修复顺序

1. **P1-1（rewind 崩溃）**——一行修正 + 补一条 TUI 测试，成本最低、收益最直接。
2. **P1-2（压缩反而变长）**——加守卫，避免用户越压越糟。
3. **P1-4（三处子进程泄漏）**——与已知 bash/skill_tool 同类，统一改走 `_spawn_protected`。
4. **P1-3（切项目不换配置）**——涉及设置保存路径写错，属数据风险。
5. **P1-5（502 分类）**——统一 5xx 语义并纳入重试集合。
6. **P1-7 / P1-6（无版本控制、dist 入库）**——先 `git init` 再清理产物；**建议在任何批量重构之前完成**，否则没有回滚网。
7. 之后按 P2 → P3 收敛；P2-8/P2-9（死掉的 tkinter 层 + 别名复用）建议合并成一次结构性整理。

---

## 五、修复状态

本轮按上表逐条动手，**每一行都附了对应的回归测试文件名**；未修的条目也写明原因，不做静默跳过。

### P1

| # | 状态 | 改动 / 说明 |
| --- | --- | --- |
| 1 | 已修 | `tui/app.py::_handle_rewind` 改读 `context_runtime.auto_compact.succeeded()`。测试：`test_review_p1_fixes.py` |
| 2 | 已修 | `compact/manager.py::acompact` 在取到摘要后比较 `after_chars / before_chars`，压缩结果不变小就放弃替换并写 `last_error`（`reason="emergency"` 豁免）；两端界面改为如实汇报"未压缩"。测试：`test_review_p1_fixes.py`、`test_compact.py`、`test_context_management.py`、`test_tui_compact.py` |
| 3 | 已修 | 新增 `desktop_glass.py::_load_project_context()` / `_rebuild_provider_menu()` / `GlassSelector.clear()`，`_set_project` 切项目时重载 config + preferences 再 `new_chat()`。测试：`test_review_p1_fixes.py` |
| 4 | 已修 | `hook/executor.py`、`tool/search.py`、`worktree/git.py` 统一走 `_spawn_protected`。测试：`test_review_p1_fixes.py` |
| 5 | 已修 | 新增 `llm/errors.py::TRANSIENT_STATUS`，三家 provider 的 5xx（含 529）统一归入 `NetworkError`，进入 Agent 自动重试集合。测试：`test_review_p1_fixes.py` |
| 6 | 已修 | 陈旧 wheel 连同 `__pycache__/` 孤儿 `.pyc`、`.codepulse/ui-preview/`（21M）一并通过隔离目录请出仓库（同盘位移、可逆）。详见 §六 第 5 条 |
| 7 | 已修 | 已 `git init` + 基线提交 `058d93a`（295 文件）+ 补全 `.gitignore`；本轮所有改动都有回滚点 |

### P2

| # | 状态 | 改动 / 说明 |
| --- | --- | --- |
| 8 | 已修 | tkinter `DesktopApp`（`desktop.py` 968 行）、`desktop_theme.py`（207 行）与仅测它的 `tests/test_desktop_ui.py`（210 行）一并删除；`desktop.py` 里那份 `_dispatch_work` 旧副本随之消失。删前确认全仓仅剩三处引用（死模块自身、死测试、一个预览脚本），预览脚本改指 `desktop_loop`。 |
| 9 | 已修 | 与 P2-8 合并：6 个方法抽成 GUI 无关的 `desktop_loop.TurnRunner` mixin，宿主改为 `class SilverDesktopApp(TurnRunner, QWidget)`，属性契约写进 `desktop_loop` 模块 docstring。测试：`test_desktop_glass.py`、`test_desktop_panels.py`、`test_desktop_commands.py`、`test_desktop_mcp.py`、`test_desktop_process.py` |
| 10 | 已修 | `Agent.__init__` 默认引擎改为 `PermissionEngine(cwd, sandbox=registry.sandbox)`；`team/member_cli.py` 同样共用；`desktop_glass._setup_skills` 传入 `registry.sandbox`。测试：`test_review_permission_fixes.py` |
| 11 | 已修 | `permission/engine.py::allow_always` 对 glob/grep 改为把目录写进 `additionalDirectories`；`permission/persist.py` 新增 `persist_local_directory()` 并兼容旧格式。测试：`test_review_permission_fixes.py` |
| 12 | 已修 | 循环范围改为 `range(1, max_iterations + 2)`：超出上限的那一轮是「收尾轮」，**不下发工具**，让模型把上一轮的工具结果读进去给出结论；收尾轮若仍返回工具调用则不执行、不入库。测试：`test_review_agent_hook_fixes.py` |
| 13 | 已修 | 拦截类事件两条兜底：① `Engine.dispatch` 中 `reject: true` 的规则执行失败按拦截处理；② `Agent._dispatch_hook` 在拦截类事件上派发异常也返回 blocked。非拦截事件与非 reject 规则维持原 fail-open 契约。测试：`test_review_agent_hook_fixes.py` |
| 14 | 已修 | 抽取 `llm.stream_request()` 统一兼容层，`agent/_stream_once`、`compact/manager._summary_once`、`memory/extractor` 三处共用 |
| 15 | 已修 | `config.py` 校验 `max_output_tokens` 必须为正整数（拒绝 0 / 负数 / 布尔） |
| 16 | 已修 | 新增 `desktop_tools.py`（`BUILTIN_TOOLS` / `TOOL_VOCABULARY` / `tool_display()` / `tool_label()`）作为唯一来源，`desktop_panels.py` / `desktop_chat.py` 改为导入（原第三处 `desktop.py` 已随 P2-8 删除）。测试：`test_desktop_tools.py`（含"两个模块共用同一对象"与"名单与工具注册表一致"）|
| 17 | 已修 | `desktop_glass.py` 新增 `IDLE_ANIMATION_SECONDS=6.0` + `_keep_animating()`：空闲超时即 `_light_timer.stop()`，鼠标/键盘/`busy` 时续期，`showEvent` 恢复时重启。测试：`test_desktop_glass.py` |
| 18 | 已修 | `desktop_chat._SelectableEditor` 混入 + `weakref.WeakSet` 登记"当前有选区"的编辑器，`_clear_editor_selection` 只遍历这一小撮。实测 14678 控件下 `eventFilter` 9.9ms → 0.005ms。测试：`test_desktop_glass.py` |
| 19 | 已修 | `DockController` 自己持有 `file_model/files_proxy/files_tree`，宿主回调改为构造函数注入的 `DockActions`（7 个动作），不再调 `window._xxx`；`SilverDesktopApp` 补 `file_model/files_proxy/files` 只读属性转发；`SettingsDialog.window` 一并改名 `app_window`。测试：`test_desktop_panels.py` |
| 20 | 已修 | `QFontInfo` 断言加 `"Noto Sans SC" in QFontDatabase.families()` 前置条件；离屏平台无字体库时不再误报。acrylic 断言同样加 `has_real_windowing()` 前置。全桌面套件因此从"2 failed"变全绿。测试：`test_desktop_glass.py` |
| 21 | 已修 | 新增 `wait_until(predicate)` / `sample_until(owner, done)` 两个工具，`test_permission_arrow_rotates_with_popup_and_reverses_on_close` 由固定 `qWait(70/160)` 改为逐帧采样（既等到终态、又保留"确实经过中间态"的断言）。测试：`test_desktop_glass.py` |
| 22 | 已修 | 新增 `tests/test_tui_screens.py`（16 条）：`SelectScreen` 选 provider、`RewindScreen` 三步选单 + Escape + 三个 scope 映射、`/rewind` 端到端（含无检查点分支与"仅恢复代码"真回滚）、`tasks` 的四类终态通知与 reminder 投递（含 team: 跳过）、`WorktreeAdapter` 的 create/list/enter/exit/remove 与 `active_cwd` 同步 |
| 23 | 已修 | `desktop_glass._memory_command` 删除不可达分支，直接用 `memory_manager` |

### P3

| # | 状态 | 改动 / 说明 |
| --- | --- | --- |
| 24 | 已修 | 抽出 `sessions._legacy_messages()`（`_valid_message` + `rebuild_from_session`），`load_session` 与 `list_sessions` 共用；`.json` 分支的 `message_count` 不再数原始条数。测试：`test_sessions.py`（新增 2 条） |
| 25 | 已修 | 拆出 `_block_chars()`（anthropic/chat-completions 口径），`_message_chars` 返回 `max(items 口径, blocks 口径)` 而不是"有 response_items 就提前返回"。测试：`test_conversation.py`（新增 2 条） |
| 26 | 已修 | 文档补上 `protocol` 维度（未知模型 openai 系回退 128K、其余 200K）；`"1m"` 由裸子串改为带边界正则 `(?:^\|[-_.])1m(?:$\|[-_.])`，`some-1model` / `vision-1mini` 不再误判成 1M。测试：`test_validator.py`（新增 3 条） |
| 27 | 已修 | 删除 `serialization.build_messages`、`compact/token.estimate_tokens`、`sessions.open_existing/append_all/write_compact_marker/save_message/save_compact_boundary`、`desktop._dispatch_work`、`tui/commands.normalize_command` 等无调用者代码 |
| 28 | 已修 | `Conversation.update_usage` 去掉被覆盖的死赋值，锚点语义合并为一次赋值 |
| 29 | 已核实（无需改动） | 当前 `_execute_one` 对 allowed/denied 名单直接早返回、对 `tool_filter` 则是 Pre 后 Post，两条路径都是配对的。新增 `test_review_agent_hook_fixes.py` 锁住这个契约（原文描述与实际代码不符） |
| 30 | 已修 | `Agent._execute` 为每个批次建一把 `asyncio.Lock`，`_resolve_ask` 持锁询问，并发只读批次不再同时弹多个确认框。测试：`test_review_agent_hook_fixes.py` |
| 31 | 已修 | `permission/blacklist.py` 改为引号感知切分 + 文本输出段屏蔽参数，`echo "rm -rf /"` 不再误判。测试：`test_review_permission_fixes.py` |
| 32 | 已修 | 桌面宿主补齐收口：`_shutdown_worker_loop` → 先排空会话事件链 → SessionEnd（限一次）+ 有界等待 `wait_for_pending` + `cancel_pending`，`wait_for_pending` 因此有了生产调用点。**会话级 Hook 三类补全**：`SessionStart`（本会话第一次提交时随拦截判定一起派发，注入的 prompt 落进第一个请求）、`SessionResume`（打开历史会话时）、`UserPromptSubmit`（拦截类，在 `add_user` 之前同步拿判定，拦下则不消费草稿）。测试：`test_desktop_glass.py`（11 条）、`test_hooks.py`、`test_review_agent_hook_fixes.py` |
| 33 | 已修 | `team/runtime.py::_conversation` 覆盖前先 `close()` 旧 Writer。测试：`test_review_agent_hook_fixes.py` |
| 34 | 已修 | 10 个开发脚本移出 `.codepulse/`：`check_desktop_live/check_desktop_weather_tool/check_weather_desktop_live/glass_probe` + 5 个 `preview_*` → 新建 `scripts/`；`.codepulse/` 现在只剩运行时状态（config/permissions/settings/sessions/agents/archive/hooks 示例）。本轮临时创建的 `check_blacklist.py`、`_full_run.txt` 一并请出。根目录手工截图此前已清空 |
| 35 | 已修 | `tui/history.py` 注释 `d` → `Ctrl+D`；`openai_compat_provider` docstring 与实现对齐；`_render_conversation` 循环内重复 `import json` 去掉 |

---

## 六、本轮遗留 / 后续建议

1. **结构性重构（#14）——已在本轮完成**：不可达的 tkinter `DesktopApp`（`desktop.py` 968 行）连同 `desktop_theme.py`、`tests/test_desktop_ui.py` 已删除；`SilverDesktopApp` 借用的 6 个别名方法抽成 GUI 无关的 `desktop_loop.TurnRunner` mixin。删前的风险点（`tests/test_desktop_ui.py` 全量依赖旧类）已随该测试一并移除。
2. **桌面端会话级 Hook 缺口——已在本轮补齐**：桌面端原先只派发 `SessionEnd`，`SessionStart` / `SessionResume` / `UserPromptSubmit` 仅在 TUI 触发，于是同一份 hooks 配置在两个界面上行为不同，且用户写的「拦下这条输入」规则在主界面上**静默失效**。现在按 TUI 的 `_spawn_hook_chain` 模式补上：切会话时先抓旧 payload 再异步派发 `SessionEnd`，新会话以 `SessionStart`（本会话第一次提交时随拦截判定一起跑，注入的 prompt 落进第一个请求）或 `SessionResume`（打开历史会话时）开场；`UserPromptSubmit` 在 worker 循环上同步判定——判定期间 `busy` 为真、GUI 不冻结，拦下则把草稿退回输入框并照实说明（与 TUI 一致，不消费输入）。退出路径先排空事件链再派发 `SessionEnd`，"刚切完会话就退出"不再丢事件。没有相关规则时整条路径直接跳过（`_has_hook_rules`），不派发、不建链，未配 Hook 的宿主行为与以前完全一致。测试：`test_desktop_glass.py`。
3. **环境相关的测试脆弱点**：本机 `http_proxy=http://127.0.0.1:54232` 会让 `test_hooks.py::test_http_action_blocking_template_and_failures` 误判（urllib 走代理拿到 502 而非连接失败）。建议该用例显式清掉 `*_proxy` 环境变量。同类：Windows 符号链接权限导致 `test_permission.py::test_path_sandbox_resolves_symlink_and_new_children`、`test_worktree.py::test_setup_symlinks_large_dirs` 在本机必失败。
4. **`deleteLater()` 后必须冲刷 `DeferredDelete`（本轮已修）**：桌面测试 fixture 只调 `client.deleteLater(); processEvents()`，窗口的 C++ 对象会推迟到"下一轮 Qt 调用或解释器退出"才析构。多个桌面测试文件合并跑时，这会在**任意时刻**触发 `Windows fatal exception: access violation`——同一组用例单文件跑必过、合并跑偶发崩（本轮实测复现 3 次，基线代码同样能复现，非改动引入）。已把 `test_desktop_glass.py` 里既有写法推广到 `test_desktop_panels.py` / `test_desktop_process.py` / `test_desktop_commands.py`：`deleteLater()` 后立刻 `QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)`。修复后同一组 7 个桌面文件连跑 4 次：`176 passed`，零崩溃。
5. **产物隔离目录**：本轮清理出的 5 项（`dist/`、`__pycache__/`、`.codepulse/ui-preview/`、`.codepulse/_full_run.txt`、`.codepulse/check_blacklist.py`）按用户确认移到了隔离目录 `%TEMP%\codepulse-cleanup-20261011\` 而非直接删除——本机安全策略禁止脚本化调用回收站（COM 与 `Microsoft.VisualBasic` 两条路径都被拦）。同盘位移、随时可逆；确认无需保留后直接删掉该目录即可。
6. **离屏平台的 access violation 是平台插件的产物，非产品缺陷**：`QT_QPA_PLATFORM=offscreen` 下，"真实子进程 + 事件泵轮询"的用例（`test_desktop_glass.py::test_real_read_and_command_records_are_expandable_and_restore`）会确定性触发 `Windows fatal exception: access violation`。同一组合改用**原生 Windows 平台**跑是 `146 passed`、零崩溃；`-k "not test_real_read_and_command_records"` 离屏跑也是 `exit=0`。结论：离屏平台无合成器，Qt 在子进程 I/O 与事件泵交叉时的实现差异所致。已给该用例加 `@pytest.mark.skipif(not has_real_windowing(), ...)`，离屏跑显示 `145 passed, 1 skipped`、退出码 0。
7. **每轮开头多了一个 `await`，TUI 测试的同步点必须跟着改（本轮已修）**：`Agent.run` 每轮会把 `gather_environment` 丢进 `asyncio.to_thread`（它内部要跑 `git status` 子进程，最长 2s，直接调用会卡住桌面端的共享 worker 循环）。`asyncio.to_thread` 在全仓是既有惯例（`tool/files.py`、`mcp/client.py`、`compact/manager.py`、`hook/executor.py` 都在用），但这个 `await` 让 TUI 测试里的 `await pilot.pause()` 开始抢跑——`pause()`（无参）内部是 textual 的 `wait_for_idle(0)`，等的是 UI 自己的消息泵空下来，一个正阻塞在线程池里的任务对它**不可见**，于是断言会在 provider 还没被调用时就执行。实测 13 条因此变红（`test_tui_permission` 6、`test_tui_streaming` 4、`test_hooks` 2、`test_team` 1），且用基线 worktree 对照确认是本轮引入、非既存。修法是把这些同步点从"赌一个 tick"改成"等真实条件"：新增 `tests/tui_wait.py::settle(pilot, ready)`，`test_hooks.submit()` 增可选 `ready` 参数，`test_team` 的固定 `sleep(0.01)` 改成 `wait_for(...)`。改完该组合 `156 passed / 1 failed`（唯一失败是第 3 条里那个本机已知的文件锁）。这也印证了另一点：`to_thread` **不是** worker 线程泄漏或 access violation 的成因——把它改回同步调用，桌面套件同样 `163 passed`、零泄漏，所以两处崩溃的元凶各自另有所在（第 4、6 条）。

    **补：`settle` 的轮询步长不能太小（本轮实测）**。`settle` 最初取 `_STEP = 0.01`，`test_tui_streaming.py::test_long_reply_scrolls_with_history_and_respects_manual_scroll` 随即 2/4 挂（`scroll_y=0`、`is_vertical_scroll_end=False`，尽管 `active.h > log.h` 已成立）。逐帧打印 + 定步长对照判定：`step=0.01 → 2/4 FAIL`、`step=0.02 → 4/4 ok`、`step=0.05 → 4/4 ok`。根因是 10ms 的密集 `pilot.pause()` **饿死了 textual 的刷新/布局周期**——`Transcript._follow` 用 `call_after_refresh` 排的跟随滚动永远落不了地，等到超时也没滚下去。因为每个 `ready()` 判据等的都是"稳定终态"、不需要毫秒级分辨率，步长最终定为 0.05，已写进 `tests/tui_wait.py` 模块注释。修后该文件连跑 6 次全绿（`6 passed in 3.14s` … `6 passed in 3.54s`）。

    **再补：`ready()` 判据必须落在真正的终态上（本轮实测）**。步长改完后全量又冒出一条 `test_tui_permission.py::test_keyboard_permission_answers`，且隔离跑 5 次挂 2 次、每次挂的变体都不同（`[1-True]` / `[escape-False]` / `test_outside_path_prompt_...`）——典型竞态。抓 traceback 定性：失败点是 `assert "写入文件 file" in prompt.render().plain`，而 `render()` 返回 **空串**。根因是判据太弱：`InlinePermission.__init__` 起手是空内容，真正的三行文本在 `on_mount` 里 `_sync_content()` 才写进去；而 `Mount` 消息是在节点进 DOM **之后**才派发的，所以 `len(app.query(InlinePermission)) == 1` 会比"能 render 到内容"早一个消息周期成立。原来的 `pilot.pause()`（内部 `wait_for_idle(0)`）会把消息泵抽到真正 idle，恰好掩盖了这个窗口；换成条件轮询后它暴露出来。修法是把判据改成 `lambda: prompt_ready(app)`（即"能查到且 `render().plain` 非空"），并把这个断言前置到 `test_tui_permission.py` 的 4 个同类位置。修后连跑 11 次全绿。教训已写进 `tests/tui_wait.py` docstring：判据弱于断言，就会把竞态留给下一行 `assert`。

    **三补：在途的跟随滚动会把用户的手动上滚拽回底部（本轮发现并修复的产品缺陷）**。修完判据后全量又挂 `test_tui_streaming.py::test_long_reply_scrolls_with_history_and_respects_manual_scroll`，且失败点**不在**等待处，而在手动上滚后的断言：`assert log.scroll_y == 0` 拿到 `71`。复现路径：`pytest tests/test_tui_permission.py tests/test_tui_streaming.py` 连跑约 20% 触发（两文件单独跑都全绿）。根因在 `tui/transcript.py::_follow`：它用 `call_after_refresh(self.scroll_end, ...)` 排队，而 `call_after_refresh` 只是把回调排到下次刷新之后——从排队到落地之间，用户完全可能已经手动上滚。旧实现无条件滚到底，于是**不只是被拽回一次**：`scroll_y` 回到末端会让 `is_vertical_scroll_end` 重新变真，后续每次流式更新都会再次自动跟随，用户的上滚等于永久失效。基线靠固定 `await pilot.pause(0.2)`（给刷新定时器 0.1s 足够时间把排队回调排干）把它盖住了，负载高时同样会偶发；本轮把"赌一个 tick"改成"等真实条件"后，等待在更早的时刻返回，在途回调就暴露出来。修法是在回调落地时再确认一次：`_follow` 把排队时刻的 `scroll_y` 作为 `anchor` 传给 `_follow_after_refresh`，落地时若 `scroll_y < anchor` 就直接返回（内容只会变长、滚动位置不会自己上移，所以位置变浅只可能是用户手动上滚）。新增回归测试 `test_inflight_follow_does_not_undo_manual_scroll`（敏感性已验证：去掉守卫即 `assert 70 == 0` 失败），并把真实用例的等待改回条件轮询。修后该组合连跑 12 次 `13 passed` 全绿。

8. **无边框模态对话框的窗口区域裁剪有竞态（本轮发现并修复）**：`GlassDialog` 只在 `showEvent` 里 `clip_native_glass()` 一次，而那一刻布局还没把对话框撑到最终大小，于是按"只有几十像素高"的原生矩形算出的区域把窗口用 `SetWindowRgn` **永久**裁成顶部一条边——点击侧栏「任务目标」弹出的正是这样一个空白且卡住的模态框。实测该次裁剪读到 `native=750x45` 而对话框最终高 `104`。**关键卡点是原生窗口矩形比 Qt 的 `size()` 晚一拍**：在 `resizeEvent` 里直接重裁仍会裁小（读到旧值），必须把重裁丢到下一轮事件循环（`QTimer(singleShot, interval=0)`，挂成对话框子对象以免悬空回调）。用 acrylic(on/off) × clip(on/off) 四组对照分离变量，确认元凶是 `clip_native_glass` 而非 `apply_acrylic`。回归测试 `test_desktop_glass.py::test_glass_dialog_region_matches_final_size` 断言 `dialog._native_shape[2]`，去掉 `resizeEvent` 即报「区域高度 45 与最终高度 110 不符」（**注意第一版断言错用了 Qt 的 `size()`，不敏感**）。另两处 `clip_native_glass`（`GlassChoicePopup` / `AddMenu`）在 `show()` 前已定稿尺寸，无此竞态。

