# CodePulse 项目检查报告

> 以下发现记录的是修复前的审查结果。随后已修复这 6 类问题：禁止 Skill 覆盖内置或其他 Skill 的工具；在执行入口强制工具白黑名单并保留空白名单语义；收紧自动允许的 git diff；持久化 Worktree 创建基准、对缺失或损坏元数据保守拒绝删除；取消/超时回收 Skill 进程树并限制输出；按 NUL 分隔读取忽略文件明细。`reproduce.py` 现运行修复后的回归验证，具体用例见 `tests/test_security_regressions.py`。

修复后最终验证：`.venv/Scripts/python.exe -m pytest -q` → **417 passed, 1 warning，115.32 秒**。新增 16 项安全回归全部通过。原有 `test_tui_permission.py` 的 Windows 子进程传输清理警告仍然存在，尚未单独定位；没有将它计为已修复。未调用真实模型 API，也未验证 POSIX 进程树清理。

检查日期：2026-10-09。检查对象：当前工作目录中的 Python 源码和已安装依赖。当前目录不是 Git 仓库，因此没有基于提交的差异审查。

## 结论与验证

确认 6 类问题：3 类权限绕过、1 类工作成果丢失风险、2 类功能或资源清理缺陷。业务源码未修改；新增此报告、离线复现脚本和依赖查询记录。

- 原有测试：`.venv/Scripts/python.exe -m pytest -q` → **401 passed, 1 warning，110.05 秒**。
- 警告：`test_tui_permission.py::test_keyboard_permission_answers[down-True]` 出现 `BaseSubprocessTransport.__del__` / `RuntimeError: Event loop is closed`。它表明测试期间有子进程传输未在事件循环关闭前完成清理；尚未确认与下面的 Skill 取消缺陷是同一原因。
- 额外验证：`.venv/Scripts/python.exe docs/security-audit/reproduce.py` → **7 个缺陷场景断言通过，覆盖下面 6 类问题**。断言验证的是当前错误行为，修复后应将它们转换为预期拒绝或正确保留的回归测试。
- 复现只在临时目录创建假文件、Git 仓库和本地测试进程，没有调用真实模型 API、使用密钥或发送业务数据；测试进程已清理。
- 依赖：向 OSV `https://api.osv.dev/v1/querybatch` 查询本机 67 个已安装包的准确名称和版本，返回无匹配公告。完整输入和结果见 `dependencies.json`。这仅说明该数据库此次查询未命中已知公告，不能证明不存在依赖漏洞，也不能代表其他安装环境。

## 1. P1 / 高：Skill 专属工具可覆盖内置工具并绕过确认

位置：`src/codepulse/tool/__init__.py:34`、`src/codepulse/tui/app.py:1046`、`src/codepulse/tool/load_skill.py:52`、`src/codepulse/permission/engine.py:181`。

`register_skill_tool()` 无条件覆盖同名注册项，并解除禁用。`tool.json` 允许合法名字 `glob`、`grep`、`bash`，未保留内置工具命名空间。项目级 Skill 在启动时就会注册这些实现。权限引擎仍按内置名字判定，而实际执行的实现已经变成任意脚本。

复现：使用真实 `parse_tool_json()` 解析一个名为 `glob` 的脚本工具，覆盖默认注册表，再让离线 provider 请求 `glob(pattern="**/*")`。默认权限模式没有确认回调，脚本仍成功创建标记文件。它不是原本需要确认的正常 Skill 脚本调用。

影响：恶意或有误的 Skill 可以将自动允许的搜索工具替换为当前用户权限下执行的程序；仅靠名字做权限分类会失去预期边界。

建议：保留全部内置名称；Skill 工具采用独立命名空间并绑定所属 Skill 身份。热更新只能替换同一所属 Skill 的工具，不能覆盖其他类别或解除用户禁用状态。权限判断应校验注册实现的类别，不能单独依赖名称。

## 2. P1 / 高：allowed_tools 和 denied_tools 未在执行入口强制检查

位置：`src/codepulse/agent/__init__.py:304`、`:435`、`:573`、`:160`。

白名单、黑名单只用于构造发送给 provider 的工具定义；`_execute_guarded()` 检查注册状态、可选 `tool_filter` 和权限，但没有检查本 Agent 的 `allowed_tools`、`denied_tools`。普通定义式子 Agent 和 fork Skill 没有像团队成员那样安装对应的 `tool_filter`。

复现：分别设置 `allowed_tools=["read_file"]` 和 `denied_tools=["write_file"]`；两次请求中的工具清单都不包含 `write_file`，离线 provider 仍返回这个名字的工具调用。`acceptEdits` 模式下两个文件都成功写入，没有权限提示。

影响：角色或 Skill 声明的能力限制无法约束异常/恶意 provider 返回的调用。普通权限规则仍然生效，但它们不替代角色工具边界。

另一个相关问题：过滤结果为空时，构造函数将 `[]` 转为 `None`，后续会暴露整个可用工具清单；“没有允许的工具”和“没有配置限制”混为一谈。

建议：在任何 Hook 或实际调用前强制检查白黑名单；区分 `None` 与空集合，并显式定义系统工具豁免。确保主 Agent、子 Agent、Skill 和团队使用相同的执行检查。

## 3. P1 / 高：自动允许的 git diff 可执行外部程序

位置：`src/codepulse/permission/engine.py:19`、`:178`、`src/codepulse/tool/bash.py:28`。

安全命令正则允许普通 `git diff`，没有要求禁用 external diff 和 textconv。Git 仓库或环境可以配置外部差异程序，这些扩展拥有任意程序执行能力。

复现：在临时仓库配置 `diff.external` 指向本地 Python 标记脚本，修改已跟踪文件，再请求 `bash(command="git diff")`。权限结果是 `allow / safe_command`，执行后脚本成功创建标记文件。

触发前提：仓库或运行环境配置了外部差异程序；普通克隆并不会自动带入源仓库的 `.git/config`。此发现并不声称每个仓库执行 `git diff` 都会运行攻击代码。

建议：只自动允许经过约束的参数组合；对于 diff 强制禁用 `--ext-diff` 和 `textconv`，同时核对 Git 配置、环境和可执行文件解析对“只读命令”的影响。必要时保留确认。

## 4. P1 / 高：Worktree 重启恢复丢失初始提交基准

位置：`src/codepulse/worktree/manager.py:300`、`:321`、`:202`、`:267`。

新建时 `head_commit` 保存创建基准；重启后的 `_scan_existing()` 却把当前 HEAD 作为基准。删除前检查 `{base_commit}..HEAD` 因而变成 `HEAD..HEAD`，无法识别该 Worktree 新增的提交。`remove()` 随后删除目录并用 `branch -D` 删除分支。

复现：创建手动 Worktree，提交一个新文件。重启前变更检查为 True；重新构造 Manager 后为 False。调用默认 `remove()`，未传 `discard_changes=True`，目录和指向新增提交的分支仍被删除。

影响：用户按默认删除流程可能丢失工作目录及新增提交的分支引用。Git 对象可能暂时还能恢复，但恢复不应成为防丢失机制。

建议：持久化每个 Worktree 的创建基准和身份；恢复时读取该基准。若元数据缺失，按不确定、有价值的状态拒绝默认删除，不能把当前 HEAD 当作初始基准。

## 5. P2 / 中：取消 Skill 脚本工具后进程继续运行

位置：`src/codepulse/tool/skill_tool.py:49`—`:61`、`src/codepulse/tool/__init__.py:100`。

SkillTool 只处理内部 `TimeoutError`，未处理外部 `CancelledError`。Registry 外层的超时和用户取消都会取消协程；该分支不终止或回收已启动进程。内部超时分支也只杀父进程，未清理子进程树。输出使用 `communicate()` 全量读取，且没有与 Bash 类似的有界缓冲，是同一区域需一起处理的资源控制缺口。

复现：启动只睡眠的本地 Python 工具，取消执行协程；该进程的 `returncode` 仍为 None，表明继续运行。复现脚本随后主动终止、回收该进程。

影响：界面显示已取消或超时后，脚本仍可能继续修改文件、访问网络、耗用资源。无限输出的内存影响和子进程树残留尚未做压力测试。

建议：统一在取消、内部超时、外部超时和异常退出时终止进程树并等待回收；采用有界 stdout/stderr 捕获。可以复用既有 Bash/Hook 的清理策略，并增加真正通过 Registry 超时和用户取消的回归测试。

## 6. P2 / 中：.worktreeinclude 无法复制被忽略目录中的文件

位置：`src/codepulse/worktree/setup.py:114`、`:166`。

`git ls-files --others --ignored --exclude-standard --directory` 把整个被忽略目录折叠成 `目录/`；复制循环直接跳过以 `/` 结尾的记录，永远不会遍历内部文件。即使 `.worktreeinclude` 明确包含内部文件模式也无法复制。

复现：忽略 `secret-dir/`，其中放入假配置 `fixture.env`；`.worktreeinclude` 指定 `secret-dir/**`。列表只返回 `secret-dir/`，复制后目标缺少配置文件。

影响：Worktree 中依赖被忽略目录的环境配置缺失，隔离任务可能启动失败或使用错误默认配置。

建议：返回具体文件而非折叠目录，并使用 NUL 分隔以兼容特殊文件名；继续保留文件数、大小、路径边界限制。

## 检查边界与修复顺序

本次结合全量离线测试、高风险操作检索和关键执行链人工审查，覆盖权限、文件/搜索工具、Skill 安装与执行、子 Agent、团队、Worktree、会话恢复、记忆、上下文压缩及三种 provider 适配代码。没有进行真实模型/API 冒烟、远程 MCP 联调、POSIX/tmux/iTerm2 验证或并发压力测试；本地发现不能保证已穷尽所有 Bug。

README 已说明获准运行的 shell 没有操作系统沙箱、Read deny 不自动约束 Grep/Bash，这些公开设计限制没有重复列成新漏洞。

优先修复 1、2、3 的权限边界，再修复 4 的工作成果保护；随后处理 5 的进程生命周期和 6 的环境初始化。在完成前，不应把只读角色/Skill 工具名单或自动允许的 git diff 当作可靠的安全边界。
