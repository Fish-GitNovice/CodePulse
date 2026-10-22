# 审计修复交付记录

日期：2026-10-22。对应 `report.md` 的交付顺序 1、2、3 和发布门禁部分；本文件区分已经实现的修复和仍需独立建设的能力。原始审计数据保留在 `results.json`。

## 已实现

| 项目 | 现在的行为 | 主要代码 |
| --- | --- | --- |
| F1 并发修改丢失 | 同一项目的内置文件修改与检查点串行协调；同一文件跨 CodePulse 进程使用 OS 文件锁。先校验、备份，再以同目录临时文件原子提交；发现外部内容变化返回 `file_conflict` | `src/codepulse/mutations.py`、`tool/files.py` |
| F2 停止后晚到写入 | 未提交时响应取消；进入提交时等待实际结果。已提交的成功结果保留在工具历史，Agent 随即停止，后续调用不再执行。桌面宿主观察真实 asyncio Task 的退出，避免提前发出 Finished | `mutations.py`、`agent/__init__.py`、`desktop_loop.py` |
| F3 委派修改漏入检查点 | Agent、Fork、同目录团队成员继承父检查点；命令触发的 fork Skill 也先建立检查点，再关联修改。隔离 Worktree 继续使用独立变更审查路径 | `agent/agent_tool.py`、`agent/launch.py`、`team/runtime.py`、`skills/executor.py` |
| F4 不支持的 Hook 假成功 | subagent Hook 返回明确的未实现错误；`reject: true` 的规则执行失败时拒绝工具调用。没有把占位动作当成已通过审查 | `hook/executor.py` |
| Hook 配置解析边界 | 在递归构造 YAML 对象前，使用事件解析检查 64 层嵌套 / 100000 节点上限；读取最多 1 MiB，避免异常配置导致爆栈或无界读取 | `hook/loader.py` |
| F5 bash timeout 契约 | 权限层接受正的有限数值或数字字符串，拒绝 bool、NaN、无穷大和非正值；参数能够进入实际执行路径 | `permission/engine.py` |
| F6 子任务预算与恢复 | 子任务轮数取角色与宿主上限较小值。前台/后台子 Agent 共用 4 个执行槽，最多注册 64 个未完成后台任务，默认执行期限 1800 秒；保留最多 100 条任务记录。后台任务状态、结果、历史和用量落盘；满事件队列仍保留计数 | `task/manager.py`、`agent/agent_tool.py` |
| F7 MCP 握手和分页 | HTTP 与 stdio 均发送 initialized；处理 tools/list cursor，拒绝重复 cursor，最多 128 页 / 10000 个工具；HTTP notification 接受空确认，SSE 匹配响应到达便返回 | `mcp/client.py` |
| 长会话检查点 | 消息按内容寻址去重，以链尾引用代替每个快照内嵌完整历史；保留旧格式读取并在保存时迁移；淘汰快照时回收不再引用的消息对象；恢复前验证备份内容 hash | `checkpoint_store.py`、`filehistory.py` |
| 发送时界面响应 | 桌面与终端都将检查点提交推迟到工作线程，执行模型/工具前完成；取消也等待检查点工作收尾 | `session/controller.py`、`desktop_loop.py`、`tui/stream.py` |
| 大文件与搜索 | read_file 支持从 1 开始的整数 offset、1–2000 的 limit，并提示下一页；Git 搜索调用 Git 自身的忽略规则，处理嵌套忽略、否定规则和已跟踪文件；跳过缓存、依赖与运行目录，Glob 扫描移出事件循环 | `tool/files.py`、`tool/search.py` |
| 依赖与 CI | 新增 `uv.lock`；Windows CI 使用锁定依赖，核心与桌面分组，按测试模块启动独立进程隔离 Qt 生命周期。新增可本地使用的测试运行器及检查点基准 | `uv.lock`、`.github/workflows/tests.yml`、`scripts/run_regressions.py`、`scripts/bench_checkpoints.py` |

任务记录在 `.codepulse/tasks/<client>/`，桌面与终端分域。重启后，未完成任务显示 `interrupted`，保留原任务及已保存的上下文，不自动重新执行外部副作用。恢复的旧任务可查看结果，续派需要新建任务；没有伪装成恢复了模型连接及执行栈。`Manager` 构造参数允许调整并发、队列、保留数量与执行期限。

文件备份使用临时文件、fsync 和原子替换；已有备份内容不正确时重新建立，避免一次中断留下的半份备份被后续修改继续复用。备份失败返回 `backup_error`，不会继续修改。文本及生成图片的最终发布都使用同一修改服务。OS 锁只约束使用同一协议的 CodePulse 进程；对外部编辑器使用提交前内容检查，不能保证外部程序在最后一次检查后绝不再次写入。Bash、第三方 MCP 工具、外部程序及多文件恢复的事务性不在本次内置文件提交保证内。

## 性能观测

与原审计相同的 10/20/40 轮场景：每轮 user/assistant 各 8000 字符，在独立临时目录运行，不调用模型。新数据为 `checkpoint-after.json`，脚本统计索引和新增消息对象的累计写入量，包含对象落盘成本。

| 40 轮指标 | 原始实现 | 本次实现 |
| --- | ---: | ---: |
| 检查点总存储 | 12,745,972 字节 | 652,589 字节 |
| 累计写入 | 174,209,753 字节 | 745,142 字节 |
| 最后一次快照 | 63.715 ms | 11.839 ms |
| 全部快照用时 | 0.956 s | 0.400 s |

该次运行存储减少约 94.9%，累计写入减少约 99.6%。这是单次本机微基准，不是模型任务成功率或整机性能排名。10 轮小会话的总用时从 0.028 s 增加到 0.122 s：独立对象的原子落盘增加启动成本；20/40 轮之后才更明显地减少重复历史成本。两端的检查点磁盘工作已经移出界面线程，另有真实 Qt 定时器与取消测试验证响应。

## 验证

新增 `test_runtime_safety.py` 和 `test_mcp_protocol_safety.py`，覆盖独立 Registry 并发编辑、跨进程锁、外部变更冲突、取消前后实际提交、停止后剩余操作跳过、子 Agent / Fork / Skill 撤销、备份失败、旧格式迁移、存储增长、快照完整性、分页读取、Git 忽略、任务并发和持久化、Hook 失败拒绝、HTTP 握手 / SSE / 分页等。

依赖锁在独立 `.codepulse/audit-venv` 环境安装验证，原 `.venv` 未同步升级。OpenAI / Anthropic 采用本次已测试的 3.24.0 / 1.11.0；其余依赖以锁文件为准。

| 验证组 | 结果 | 用时 |
| --- | --- | ---: |
| 锁定环境：24 个核心模块，包含 Agent、权限、子任务、团队、Hook/MCP、Worktree、文件、上下文、模型适配层等 | 526 passed | 118.91 s |
| 锁定环境：9 个独立进程的桌面 / 终端 / Skill 模块 | 220 passed；9/9 模块通过 | 各进程合计 135.03 s |
| 最后一次文件备份修复后的专项回归：运行时不变量、MCP 协议、图片发布、SessionController | 90 passed | 8.40 s |
| Hook 深度与体积边界补充验证 | 2 passed | 0.93 s |
| 最后一次备份修复后的桌面变更卡及文件工作区 | 108 passed；2/2 模块通过 | 各进程合计 42.03 s |
| 最后一次 Worktree 检查点隔离修复：运行时、子 Agent、团队及 Worktree | 140 passed | 48.14 s |
| 编译、锁文件一致性、工作流 YAML | 通过 | — |

各组存在重复，不将它们相加为去重后的用例数量。新增故障注入测试使用真实文件和进程锁、假模型及假 HTTP 传输；没有访问收费模型。CI 文件已经添加，尚未在远端 GitHub Actions 上执行。完整仓库测试将在 CI 中按模块隔离执行，本机本次运行的是上列定向集合，没有声称全仓库测试全部通过。

本地运行：

```powershell
uv sync --locked --extra test
uv run --locked --extra test python scripts/run_regressions.py --group core
uv run --locked --extra test python scripts/run_regressions.py --group desktop
uv run --locked --extra test python scripts/bench_checkpoints.py
```

## 后续能力清单

以下没有在本次补丁中宣称完成：

- 真正执行模型审查的 subagent Hook；本次交付的是明确报错和拒绝失败保护。
- OS 级文件/网络沙箱，以及对 shell/MCP 副作用的统一提交日志。
- 一项用户任务内的全局 token/费用预算、跨进程统一调度，以及任意执行栈的继续恢复。
- 自动 lint/test 验收、有限修复循环、独立 headless 产品入口和 20 项真实编程任务评测。
- 符号索引、Repository Map、LSP 诊断，以及大 UI 对象的渐进式所有权拆分。
- 检查点文件备份的总磁盘配额、任务通知队列的整体配额，以及权限参数校验完全收敛到单一 Schema 来源。

这些应作为后续独立交付项，分别指定项目配置、验收条件和成本预算。本次补丁没有把路径检查改名为操作系统沙箱，也没有用工具成功次数代替任务验收。
