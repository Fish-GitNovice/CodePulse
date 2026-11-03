# Agent 执行边界与可观测性改进（2026-11-03）

根据 `codepulse-improvement-plan.md`，本次落实批次 A、B、C 中的七项改进。主模型回退链与 stdio 服务属于方案的可选批次 D，本次未接入。审校尾部的句子提前释放建议未采用，原因见下文。

## 已实现

| 改进 | 实际行为与入口 |
| --- | --- |
| 整轮时间预算 | 默认 20 分钟提醒收敛、45 分钟触发取消；提前预留最多 30 秒的无工具收尾轮。正在等待的模型、工具、退避和审批也受预算约束。 |
| 结构化计划 | 新增 `update_plan`，校验 1–12 个步骤、最多一个正在执行的步骤；变更标题或顺序必须说明原因。桌面计划卡片、终端提示和历史回放均接通。 |
| 计划恢复 | 计划原子保存到 `.codepulse/plans/<session_id>.json`，新 Agent 使用同一会话运行时可恢复。损坏文件保留并提示，路径不能逃出项目。 |
| 审批状态 | 统一事件新增 `approval_status`：`awaiting_approval / approved / denied`。桌面、终端及诊断记录可见，独立于表示执行副作用的 `execution_status`。 |
| 按类别上下文估算 | `system / environment / tools / reminder / history / skill_block` 六项合计与现有请求估算一致，技能消息不重复计入历史。分类数据用于请求诊断和周报，不在每条聊天回复中显示估算文字或进度条。 |
| 跨轮诊断 | 每轮摘要原子写入 `.codepulse/metrics/turns/`，包含轮数、重试、压缩、耗时、完成状态、工具失败、已返回的用量和最后一次主请求的分类估算。独立文件避免多个会话争写汇总文件。 |
| 命名与阈值 | 工具阶段改为 `ToolPhase`，展示阶段类型改为 `DisplayPhase`；保留旧 `Phase` 导入别名。停滞阈值与预警线集中到不可变 `StallPolicy`，默认行为保留。 |

计划的“完成”状态仍是模型进度声明，不能代替实际执行与验收。`update_plan` 在规划模式可用，仅修改内部计划元数据；已有拒绝规则仍可阻止该工具。普通问答不要求生成计划。

时间预算在驱动 Agent 的 `anext()` 时生效，不会跨越 `yield` 去取消消费事件的界面任务。硬线到达后以 `blocked / turn_deadline` 结束，与用户停止的 `interrupted / cancelled` 区分，并补齐尚未完成的工具回执、保留已经完成的结果。原子写入、子进程清理和持久化检查点需要先安全结束，因此不承诺在第 45 分钟整强杀进程。已经发出的外部操作也不能靠取消自动撤回。

## 使用与调节

日常使用无需新增设置。修改代码后重启正在运行的 CodePulse 进程即可加载。

开发侧可以按 Agent 注入预算和停滞策略，避免修改进程级全局变量影响其他会话：

```python
from codepulse.agent import Agent
from codepulse.agent.budget import TurnLimits
from codepulse.agent.progress import StallPolicy

agent = Agent(
    provider, registry,
    turn_limits=TurnLimits(soft_seconds=1200, hard_seconds=2700, closing_seconds=30),
    stall_policy=StallPolicy(stale_rounds=4, stale_warning=2),
)
```

项目目录下生成最近七天的 JSON 报告：

```powershell
.venv/Scripts/python.exe scripts/metrics_report.py . --days 7
```

报告包括结果分布、停止原因及触发率、验收状态、累计请求与工具计数、耗时和轮数的 P50/P95，以及六项上下文估算的分布。没有历史记录时返回空报告，新运行的轮次才会积累统计。损坏或超大统计文件会被跳过并计数。

上下文分类属于估算，没有统一 tokenizer，不能保证原方案提出的“误差小于 8%”，也不表示服务商的计费分类。实测 token 独立累计，缓存口径按请求记录处理；缺失 usage 会单独计数，不当成零消耗。实测用量包含已返回用量的审校请求。并发工具的运行时间会重叠，不能直接当作整轮耗时相加。

统计与新增分类诊断只记录允许的数值及状态，不记录提示词、工具参数、工具输出或密钥。

## 方案调整与保留项

- 保留审校现有的 384 字符缓冲。提前放出“完整句子”无法保证审校之后不再删除该句，可能导致本应删掉的内容先出现在用户界面；本次不宣称尾部延迟已降低。
- 主模型回退链与 `codepulse serve --stdio` 尚未实现。现有瞬时错误重试机制继续工作。
- 预算及停滞参数支持构造参数覆盖，尚未增加面向用户的配置页面。
- `TurnTrace` 原本就有整轮耗时；本次补充了终止原因、轮数、重试和验收状态，没有重复建设另一套请求日志。

## 验证

分批验证累计覆盖 442 项相关测试：324 项核心及桌面渲染回归、117 项桌面与终端回归，以及新增的旧命名兼容测试。后续小改动又针对预算、计划、分类统计与原生渲染单独复验。覆盖预算中断、保留并发结果、用户停止、审批等待、计划持久化与历史卡片、分类合计、统计隔离、协议序列化、审校和执行恢复。`ruff check src scripts tests` 与 `git diff --check` 通过。

完整 mypy 门禁仍有现有类型债务；已单独运行 HEAD 基线确认其同样失败。本次新增的预算、计划和分类估算模块未报告类型错误，不把局部检查描述为全项目类型检查通过。

桌面预览可离线重建，不请求模型也不执行写入工具：

```powershell
$env:QT_QPA_PLATFORM='offscreen'
.venv/Scripts/python.exe scripts/preview_agent_improvements.py
```

输出位于 `.codepulse/ui-preview/agent-improvements/light.png` 与 `dark.png`，已人工查看浅色、深色布局与授权等待提示。
