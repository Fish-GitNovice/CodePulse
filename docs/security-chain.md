# 安全链路：范围、接口、依赖与验收

这份文档写给**改这部分代码的人**。它回答四个问题：改动的边界在哪、一条凭据会
经过哪些模块、哪一环断了会怎样、怎么证明整条链路是通的。

面向使用者的口径（"我该注意什么"）在 [security-baseline.md](security-baseline.md)；
逐项漏洞的成因与修复记录在 [security-audit/2026-11-14.md](security-audit/2026-11-14.md)。

---

## 1. 核心范围

这次改造只处理"凭据与不可信输入如何跨越信任边界"这一件事，共四条链路。每条
链路的终点都是**一个具体的用户可见后果**，而不是"某个函数被调用了"。

| 链路 | 起点 | 终点 | 断了会怎样 |
| --- | --- | --- | --- |
| L1 凭据不进上下文 | 项目配置里的明文 key | 模型上下文 / 会话文件 / 导出文件 | 提示注入让模型"顺手读一眼配置"即可外带 |
| L2 凭据不进子进程 | 宿主进程环境 | MCP / Hook / Skill / `run` / 定时任务 / LibreOffice | 第三方包或仓库脚本静默 `printenv` 外发 |
| L3 不可信文件有硬边界 | 用户或模型给的 PDF | 解析线程 / 桌面预览 / 交付校验 | 几 KB 的畸形 PDF 让进程长时间无响应 |
| L4 项目级扩展要经确认 | 仓库里的 agent/hook/skill/MCP 定义 | 子 Agent 的系统提示词、执行的命令 | 克隆仓库即获得持久化提示注入 |

**不在范围内**（做了会跑偏，也别顺手扩）：

- 会话正文加密。密钥本身也要落盘，解决不了同步盘外带的问题。口径写在 baseline。
- 操作系统级沙箱。权限系统是应用层审批，`bypassPermissions` 具备当前用户全部能力。
- 网络层防护（代理、TLS、证书）。已由 `public_http.py` / httpx 负责，本轮未动。
- 产品功能与 UI 行为。任何"顺手改一下交互"的改动都不属于这四条链路。

---

## 2. 联动模块与接口契约

### 2.1 三档子进程环境（L2 的唯一出口）

`src/codepulse/child_env.py` 提供三个函数，**没有第四个**。任何子进程只能是其中
之一，选错档位就是"功能能跑但链路断了"或"链路安全但功能坏了"。

| 函数 | 语义 | 给谁 | 为什么不能再严 / 再松 |
| --- | --- | --- | --- |
| `runtime_environment()` | 白名单（启动器、临时目录、编码、代理、桌面会话） | 不可信的第三方可执行代码 | 这已经是子进程能跑起来的最小集合；缺 `APPDATA` 则 Windows 上 npm/npx 起不来 |
| `filtered_environment()` | 全继承，剔除凭据 | 用户批准的命令、自身 worker 进程 | 用户命令常要读代理与工具链变量；只剔凭据不砍环境 |
| `task_environment(paths)` | `filtered_environment()` + 配置里 `${VAR}` 显式引用的变量 | 无人值守入口（定时任务） | 没有确认框可问，只能把"配置里写了要用哪个变量"当作授权；`paths` 必须是**项目级 + 用户级两份**（用 `config_search_paths()` 取） |

接入点（**这是全量清单，`tests/test_child_env_coverage.py` 会强制它保持全量**）：

| 档位 | 接入点 |
| --- | --- |
| `runtime_environment` | `mcp/client.py`（stdio server）、`document_layout.py`（LibreOffice）、`automation/startup.py`（powershell 建快捷方式）、`tui/clipboard_image.py`（wl-paste/xclip） |
| `filtered_environment` | `tool/bash.py`（前台 + 后台沿用同一份 `child_env`）、`terminal_capture.py`（承载进程与内部命令两层）、`pdf_probe.py`、`document_validation.py`、`tool/search_worker.py`、`hook/executor.py`（Hook shell）、`tool/skill_tool.py`（Skill 脚本） |
| `task_environment` | `automation/runner.py`（`codepulse.automation execute` 子进程）、`transport/codex_client.py`（第三方 codex CLI） |

Hook 与 Skill 用 `filtered_environment` 而不是白名单，理由和 MCP 不同：它们面前
有信任门（未确认的定义根本不加载），点过"同意运行"的是**用户自己的脚本**。白名单
会静默砍掉脚本依赖的自定义变量（`EDITOR`、`GIT_SSH_COMMAND`、自己的 `*_CONFIG`），
表现为"脚本行为不对"而没有任何报错。凭据仍然被剔除，真正的风险没有回来。

MCP server 没有信任门可过（npm/PyPI 上的第三方包），只能给白名单；它需要的变量
由 server 自己的 `env:` 声明，值支持 `${VAR}` 展开（`config._expand_mcp_value`），
所以用户不必把密钥写成明文。

**Qt 的 `QProcess` 不走 `subprocess`**，AST 守卫看不见它，默认又继承整份环境。
`codex_client.py` 因此单独设了 `QProcessEnvironment`；守卫测试用"文件里出现
`QProcess(` 就必须出现 `setProcessEnvironment(`"这条规则兜住它。

豁免（不传 `env`，理由写进测试的 `EXEMPT` 表）：`taskkill` / `icacls` 这类系统
工具、`playwright install`（需要 `PLAYWRIGHT_BROWSERS_PATH`）、`tmux`/`it2`（环境
由 tmux server 决定，传 `env` 不生效）。

### 2.2 凭据内容的两个方向（L1）

| 方向 | 接口 | 调用方 |
| --- | --- | --- |
| 进入时登记 | `secret_guard.register_secret(value)` | `config.py` 的 `_expand_api_key` / `_expand_env_refs`（仅认证类字段） |
| 输出时脱敏 | `secret_guard.redact(text) -> (text, hits)` | 需要掩码但不带说明的场景 |
| 输出时脱敏 + 说明 | `secret_guard.redact_with_notice(text)` | `tool/files.py`、`tool/search.py`、`tool/git.py` |

**内容出口有六个，全部要接**（接一个漏一个就等于没接）：

| 出口 | 为什么不接就是漏 |
| --- | --- |
| `read` | 直接读文件正文 |
| `run` | `cat` / `printenv` 是最省事的外带手段 |
| `search` | 匹配行就是文件原文，一句 `search("PASSWORD")` 绕开前两条 |
| `git` | `git diff` / `git show` 把文件原文交给模型 |
| 会话导出 | 会话离开应用管辖范围的时刻，旧历史里可能还是明文 |
| **会话标题** | 从首条用户消息截出来的，会出现在侧栏、窗口标题、任务栏与截图里——屏幕上看得到，导出却是干净的，两处口径不一致 |

两条规则必须同时存在：形态规则认得出 `sk-`/`AKIA`/`ghp_`/PEM/`Bearer`/URL 密码，
但认不出自建网关的随机串；登记值能匹配任意形状，但只覆盖本进程真正在用的那几把。

**键名形态要容忍前后缀**：`.env` 里写的是 `DB_PASSWORD=`、`OPENAI_API_KEY=`，
只认裸 `password` 就等于给 `run cat .env` 留了一条绕过 `read` 拒绝的通道。

`redact` 的 `hits` 只统计**真的改写过**的位置。看着像凭据但属于占位符的值
（`password = "please_change_me"`）原样返回，也不计入，否则工具会在输出末尾
声称"已脱敏 1 处"而正文没变，模型会以为文件本来就这样。

### 2.3 凭据文件的拒绝（L1 文件侧）

`permission/rule.py::secret_file_reason(tool, value)` 在 `RuleSet.evaluate` 最前面
短路，优先于任何 yaml 规则。覆盖 `read` / `read_image` / `read_document_image` /
`review_ui` / `validate_file`。

判定按"最终落到哪个文件"做（`_file_name` 归一 `dir\file`、`::$DATA`、末尾的点与
空格），不是字符串比较。`.env.example/.sample/.template/.dist` 显式放行。

### 2.4 不可信文件解析（L3）

| 环节 | 接口 | 约束 |
| --- | --- | --- |
| 结构探测 | `pdf_probe.probe_pdf(path, timeout=20)` | 独立子进程 + `subprocess.run(timeout=)`，超时直接 kill；pypdf 的解析循环不响应协作式取消 |
| 探测内容 | `pdf_worker.probe(payload)` | 打开、解密、建页树、数页数、摸前 200 页 `/Contents` |
| 入口 | `document_text.read_document`、`document_validation`、`desktop_document_preview` | 三处都必须先探测；**探测之后不要再开第二个 `PdfReader`** |

`document_layout.py` 的 `PdfReader` 不进这条链路：它解析的是本机 LibreOffice 的
转换产物。一旦这条路径允许外部 PDF 直接进入，必须一并接上 `probe_pdf`。

### 2.5 项目级扩展的信任门（L4）

四条通道同构：指纹 + 用户目录记录 + 改动即重问。

| 通道 | 记录位置 | 入口 |
| --- | --- | --- |
| MCP | `~/.codepulse/mcp_trust.yaml` | 设置页连接时确认 |
| Hook | `~/.codepulse/hook_trust.yaml` | `/hooks allow <名称>` |
| Skill | `~/.codepulse/skill_trust.yaml` | `/skills allow <名称>` |
| Agent | `~/.codepulse/agent_trust.yaml` | `/agents allow <名称>` |

Agent 额外一条硬规则：项目定义与内置角色同名（`Explore` / `Plan` /
`general-purpose`）**直接丢弃**，不进目录也不进待确认清单。

---

## 3. 依赖关系

一条凭据经过的完整路径（L1），每一跳之后产物里都不应有原文：

```
.codepulse/config.yaml（明文）
   │  config.load() → _expand_api_key → register_secret()
   ▼
进程内登记表 ──┬─→ read 工具 ──→ 掩码 + 尾注 ─┐
              ├─→ run 工具 ──→ 掩码 + 计数 ─┤
              └─→ export ──→ 掩码 + 导出说明 ─┤
                                             ▼
                                    会话历史 / 导出文件
```

反向的读取路径则被文件侧直接掐断：

```
read(".codepulse/config.yaml") ──→ RuleSet.evaluate ──→ secret_file_reason → deny
run("cat .codepulse/config.yaml") ──→ 允许 ──→ 输出过 redact（掩码）
```

这两条是**有意的差异**：`run` 是用户批准的命令，砍掉读文件的能力会让正常排查
无法进行；所以文件侧拒绝、内容侧掩码，两层各管一段。

L2 的依赖方向：

```
宿主环境 ──→ child_env.<档位>() ──→ 子进程
                    ▲
                    └── 调用方显式 env 仍可覆盖（会显示在确认框里）
```

---

## 4. 验收标准

四条链路各有可执行的验收方式。**全部通过**才算链路完整，单看某一条会漏。

```bash
# 1) 链路本身：守卫 + 端到端（24 条）
.venv/Scripts/python.exe -m pytest tests/test_child_env_coverage.py \
  tests/test_security_chain_e2e.py -q

# 2) 2026-11-14 审计的 13 项（78 条）
.venv/Scripts/python.exe -m pytest tests/test_security_audit_20261114.py \
  tests/test_security_audit_20261114_p2.py -q

# 3) 受影响的既有模块
.venv/Scripts/python.exe -m pytest tests/test_permission.py tests/test_permission_modes.py \
  tests/test_permission_scope.py tests/test_permission_trust.py tests/test_agent_permission.py \
  tests/test_command_policy.py tests/test_command_execution.py tests/test_config.py \
  tests/test_mcp.py tests/test_mcp_protocol_safety.py tests/test_mcp_trust.py \
  tests/test_hooks.py tests/test_hook_trust.py tests/test_subagent.py tests/test_automation.py \
  tests/test_static_preview.py tests/test_desktop_workspace.py tests/test_document_attachments.py \
  tests/test_document_layout.py tests/test_sessions.py tests/test_terminal_capture.py \
  tests/test_skills.py tests/test_read_cache.py -q

# 4) 认证服务
cd services/auth && AUTH_ENV=test ../../.venv/Scripts/python.exe manage.py test auth_service

# 5) 依赖无已知公告（需要联网）
.venv/Scripts/python.exe - <<'PY'
import json, urllib.request
from importlib.metadata import distributions
q=[{"package":{"name":d.metadata["Name"],"ecosystem":"PyPI"},"version":d.version}
   for d in distributions() if d.metadata["Name"]]
req=urllib.request.Request("https://api.osv.dev/v1/querybatch",
    data=json.dumps({"queries":q}).encode(), headers={"Content-Type":"application/json"})
r=json.load(urllib.request.urlopen(req, timeout=120))
hit=[(x["package"]["name"],x["version"]) for x,y in zip(q,r["results"]) if y.get("vulns")]
print("hits:", hit); assert not hit
PY
```

断言点（每条都对应一个具体的"链路断了"的表现）：

| 断言 | 证明的是什么 |
| --- | --- |
| `test_every_subprocess_call_declares_an_environment` | 新增子进程不会静默继承宿主环境 |
| `test_exemption_table_has_no_stale_entries` | 豁免表不会退化成噪声，掩盖真实漏洞 |
| `test_key_files_use_one_agreed_policy` | 关键文件不会换成"也能跑"的宽松档位 |
| `test_children_really_cannot_see_host_credentials` | 口径落到真实进程上，而不只是函数返回值 |
| `test_qt_processes_declare_their_environment_too` | `QProcess` 这条 AST 扫不到的通道也被盯住 |
| `test_runtime_environment_lets_a_real_launcher_start` | 白名单没有把子进程饿死（功能没被安全改动弄坏） |
| `test_task_environment_keeps_only_referenced_credentials` | 定时任务能用 `${VAR}`，但拿不到未声明的凭据 |
| `test_config_search_paths_covers_the_user_level_file` | key 只写在 `~/.codepulse/config.yaml` 时，无人值守入口也拿得到 |
| `test_unattended_entries_scan_both_config_layers` | 两个无人值守入口不许自己拼项目级路径 |
| `test_auto_title_is_masked_before_it_reaches_the_sidebar` | 侧栏/窗口标题与导出同一口径 |
| `test_truncation_does_not_leave_a_recognisable_key_fragment` | 先脱敏后截断，不留下规则认不出的残片 |
| `test_run_cat_env_is_masked_by_key_shape` | `.env` 的 `DB_PASSWORD=` 形态在内容侧认得出 |
| `test_search_matches_are_masked` | 搜索结果这条出口没漏 |
| `test_git_diff_output_is_masked` | `git diff` 这条出口没漏 |
| `test_placeholder_values_do_not_count_as_redactions` | 不谎报"已脱敏" |
| `test_a_pre_existing_plaintext_history_is_scrubbed_on_export` | 修复前的旧会话在导出时兜住 |
| `test_export_without_credentials_is_unchanged` | 干净会话不会被多写一行提示 |
| `test_broken_pdf_fails_readably_in_document_text` | 坏 PDF 给的是可读错误，不是堆栈 |
| `test_sync_folder_warning_names_the_consequence` | 告警说清楚会同步出去什么，不只是"检测到同步盘" |

### 环境依赖与误判排除

`tests/test_desktop_preview.py::test_agent_tool_loads_only_inside_right_panel` 里带真实
WebEngine 加载的那条依赖 GPU 共享上下文（`Failed to create shared context for
virtualization` → 回退软件渲染 → 15 秒内加载不完）。在远程桌面、虚拟化或驱动异常的
机器上它会失败，**与安全改动无关**。

判定方法（改动前后各跑一次，两边同样失败就是环境）：

```bash
git worktree add C:/cp_base HEAD --detach
cd C:/cp_base && PYTHONPATH=C:/cp_base/src \
  /path/to/.venv/Scripts/python.exe -m pytest \
  "tests/test_desktop_preview.py::test_agent_tool_loads_only_inside_right_panel" -q
git -C <主仓> worktree remove C:/cp_base --force
```

同一模块里其余 20 条（不碰真实加载的）应当全绿，它们是这次改动真正的回归面。

### 两条与代码无关的红

1. **`test_desktop_preview.py::test_agent_tool_loads_only_inside_right_panel`**
   依赖 GPU 共享上下文（`Failed to create shared context for virtualization` →
   回退软件渲染 → 15 秒内加载不完）。远程桌面、虚拟机、驱动异常的机器上必红，
   `QTWEBENGINE_CHROMIUM_FLAGS=--disable-gpu` 也救不了。

   判定方法（改动前后各跑一次，两边同样失败就是环境）：

   ```bash
   git worktree add C:/cp_base HEAD --detach
   cd C:/cp_base && PYTHONPATH=C:/cp_base/src \
     /path/to/.venv/Scripts/python.exe -m pytest \
     "tests/test_desktop_preview.py::test_agent_tool_loads_only_inside_right_panel" -q
   git -C <主仓> worktree remove C:/cp_base --force
   ```

2. **`test_sessions.py::test_delete_session_cannot_win_against_its_own_open_writer`**
   在带 `safe-delete` shim 的沙箱里，`shutil.rmtree` 被改道去回收站，占用失败时
   抛的是 `OSError` 而不是测试期望的 `PermissionError`。**关掉 shim 就全绿**：

   ```bash
   CODEBUDDY_SAFE_DELETE_ENABLED=0 python -m pytest tests/test_sessions.py -q
   ```

   这条不是本项目的代码问题：`_remove_tree` 只在"瞬时占用"时重试，句柄由持有者
   先关，逻辑没变过。

---

## 5. 已知边界

这些是**有意保留**的，不是漏项。改动前先读理由。

| 边界 | 理由 |
| --- | --- |
| `run` 可以读 `.codepulse/config.yaml`，只是输出被掩码 | 完全禁止会让正常排查无法进行；掩码 + 登记已覆盖真实密钥 |
| 白名单里没有 `PLAYWRIGHT_BROWSERS_PATH` | 剔除它会让 `playwright install` 装到另一个位置，属于用户可见的功能变更 |
| git 子进程保留完整环境（含 `GH_TOKEN`） | credential helper 的凭据来源就是环境变量，剔除等于让 `push` 失效；仓库 hooks / fsmonitor 已被禁用 |
| `document_layout` 的 PDF 解析未做进程隔离 | 只解析本机 LibreOffice 产物，不在外部输入路径上 |
| 会话文件本身不脱敏 | 它记录的是"模型当时看到的内容"；导出时才做最后一道闸门 |
| `desktop_startup_process` 的渲染子进程继承完整环境 | 它是自身模块的壁纸渲染进程，需要 `QT_*` 这类不在白名单里的变量；剔除会直接破坏启动动画与高 DPI |
| `${VAR}` 引用的变量在定时任务里放行 | 配置里写明就是显式授权，这是无人值守场景唯一的授权表达方式 |
| 凭据扫描的时间点快照 | OSV 公告会继续增加，每个扫描周期需要重跑 |

---

## 6. 新增代码时的规则

1. **新加子进程**：在 `child_env` 三个函数里选一个，显式传 `env=`。守卫测试会
   在你忘记时失败并指出文件与行号；确实不该传的，在 `EXEMPT` 里写理由和条数。
2. **新加工具输出**：返回值过 `redact`，命中时告知模型（字段或尾注都行，但不能
   静默改写）。
3. **新加"离开本应用"的出口**（导出、分享、上传）：必须过 `redact` 并在产物里
   留下说明。
4. **新加不可信文件格式的解析**：沿用 `pdf_probe` 的形态——独立进程 + 硬超时，
   不要只在解析器里加 `cancelled.is_set()` 检查点。
5. **新加项目级定义来源**：复用四条信任门的同构形态，记录落到用户目录。
