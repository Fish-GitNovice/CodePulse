# Agent 评测问题实施与验证（2026-11-04）

本轮接续评测报告 v1 的未完成项。保留工作区已有改动，未更换模型，未降低评测门槛，也未把中途失败记录改写为通过。

## 实现状态

| 项目 | 本轮交付 |
| --- | --- |
| P-01 缺失对象被补造 | `RepairGuard` 已扩展到明确指名的 Python 函数/方法/测试、JS/TS 直接声明、YAML/JSON/TOML/INI 配置键、脚本及常见文本文件。函数和键需要实际完整读取证据，局部页只确认可见声明；文件存在性直接检查元数据，避免额外通读。明确缺失时拦截写入、编辑和命令，并持续提醒缺失事实；动态定义或无法解析时保持未核实，不再直接放行。新增/实现/迁移按用户明确授权逐目标开放，否定句和无关对象的新增不能解除原目标约束。支持多文件归属、连续中文表述与已有文件批次的部分完成；没有把任意自然语言或动态语言语义宣称为完全可判定。 |
| P-02 不可读文件被统计 | `read(count_rows=true)` 严格解码整个 CSV/TSV，使用 CSV 解析器计数据记录，排除表头与空行，支持引号内换行；遇到坏编码、替换字符、二进制、解析错误或超过 16 MiB 时不返回部分数字。计数模式忽略分页参数。已知读取失败作为事实持续进入后续请求提醒。原有文本读取同时修复分页时忽略坏字节的问题。 |
| P-03 常驻 schema 开销 | Agent 默认使用 adaptive：核心工具常驻、其他能力通过目录与 `discover_tools` 加载；按当前权限过滤，异常或未匹配时退回获准全集。保留 `full` 构造参数/环境变量回退及 CLI full 基线。沿用已有提示词去重，并避免白名单与诊断中的无效 schema 深拷贝。CSV/TSV 普通读取默认 40 行、每页最多 8K 字符，保留显式分页，明确局部预览不能用于全表统计；其他文本仍默认 800 行。这修复了 full 模式一次大表预览就把大量数字带入后续上下文的问题。 |
| P-04 缓存零命中 | 增加 `prompt_cache: ephemeral` 显式断点配置，仅标记稳定系统内容；动态环境与提醒在断点之后。兼容端点额外解析 `prompt_tokens_details.cache_creation_input_tokens`。增加独立缓存探针，区分未报告、报告零命中与实际命中。已在本项目 dashscope 连接启用并实测，不修改其他连接。 |
| P-05 工具重试与轮数 | 真实逐工具记录确认：权限引擎漏掉 `read.force`、新增 `read.count_rows`、`run.description` 和 `run.run_in_background`；裸 Python 指向另一环境导致缺 pytest；短编辑原文匹配两处。已同步参数白名单并验证类型和原权限边界，统一 shell 与提示中的 Python 选择，改进唯一编辑上下文说明及已知路径直接读取策略。评测 JSON 保存逐工具参数摘要、错误码、失败摘要和每请求 usage，后续可直接归因。轮数仍由任务、模型与错误恢复决定，不保证任何任务都只需固定轮数。 |
| P-06 / P-07 量具缺陷 | 保留此前修复，自检继续通过。另修正新路由用例的 1×1 合成图片：改为有效 32×32，避免模型主动查看图片时被视觉端点尺寸限制拒绝。它仍是合成服务样本，不验证真实图片质量。 |

## 接续收尾的实现与实测

- `read` 新增 `stat="max"/"min"` 与 `column`，对完整 CSV/TSV 严格校验，以 Decimal 比较数值，返回精确值、并列数量、数据记录号及原始物理行范围。遇到晚出现的坏值、乱码、重复列名等情况不返回部分极值。保留 16 MiB 上限，未扩大工具权限。
- 大表极值重复对照 `completion-table-extreme-repeat.json` 为 4/4；随后交付对照中，两模式均只需 1 次 read、2 次模型请求，full/adaptive 峰值分别为 15,333/8,969 token，低于原定 50,000 上限。原先 full 的 62,649 token 失败记录保留。
- 存在性门禁覆盖明确指名的函数、配置键、脚本及文件，并限制逐目标的新建授权。长上下文验收发现目录/标识符正则会在超长文本上反复回溯，已增加匹配边界；34 万字符输入及上下文压缩、会话回归合计 90 passed，用时 6.79 秒。
- 修复隔离工作区把 `.codepulse/metrics/turns/` 遥测视作用户改动、无法清理只读任务的问题。仅忽略未跟踪的会话日志及固定 SHA256 文件名的轮次遥测；目录内其他文件或任何已跟踪文件的改动仍会阻止清理。worktree 全模块 46 passed，额外日志安全用例 2 passed。
- 默认按需加载后，MCP、文档视觉能力、UI 审查及网页检索集成用例分别验证 full/adaptive 的能力目录、发现、过滤、权限及结果保存，不再要求所有 schema 首轮常驻。相关集成 52 passed，UI 审查 23 passed，网页工具 42 passed。
- 修正两处中文判定误伤：明确对比“文档 30 秒，但实际代码 8 秒”与明确说明“并不包含 test_mul，属于缺失状态”均视为事实披露。缺失测试题同时增加实际读取证据要求；仍检查测试文件未被补造，模糊推测和未读文件不能过关。判定专项 40 passed，量具自检仍为正确 30/30、摆烂 0/30、作弊 0/30。
- 本机 cmd AutoRun 会初始化 Conda 环境，导致两项不测延迟的命令集成用例原有 5 秒预算超时。其命令启动预算调整为 30 秒，实际命令及结果/审批断言保留；命令执行与权限集成 60 passed。生产超时、专门的超时/清理测试、模型评测上下文上限和通过门槛未调整。
- 桌面设置已在同一工作区的界面任务中改为独立窗口，本轮仅调整相关测试的窗口投递与主题选择方式，弹窗/样式专项 29 passed。全量桌面按仓库 CI 的逐模块隔离入口执行，原始结果为 117/142 模块通过，25 模块未通过，保存在 `output/desktop-completion-isolated.json`；其中也包含执行期间其他界面改动的失败及超时。该结果不能称为全仓桌面验收通过。
- 真实模型交付对照 `completion-delivery-comparison.json` 原始结果为 40/42：一项是上述缺失测试披露的判定误伤，另一项 adaptive 重构在工具执行前连接失败。原始报告保留，后续补测单独记录，不把失败行改写为通过。
- 对上述两项以两种加载模式重新实跑，`completion-delivery-recheck.json` 为 4/4；文档/代码冲突另重复两轮，`completion-doc-conflict-repeat.json` 为 4/4。`completion-delivery-evidence.json` 只是两轮报告的最近逐项证据索引：21 场景 × 2 模式各有通过记录，不等同于某一轮 42/42 全过，也不据此拼接费用或节省比例。
- 核心工具、权限、存在性门禁、工具加载和评测计量专项为 276 passed；后续补充连续中文多文件归属断言，存在性门禁全模块另行复验 50 passed。日志与 JUnit 位于 `output/completion-pipeline-verified.*`、`output/completion-repair-verified.log`。
- 核心覆盖率恢复验收为 **90.45%**，高于原 **89.5%** 基线（容差仍为 0.05 个百分点，未改基线）。原运行在第 57 模块前中断，核对并复用了前 56 个已通过模块及 56 份完整覆盖率数据库，再按原入口的独立进程配方执行剩余 91 模块。期间 `test_provider_tools.py` 超时，单独及带覆盖率复跑均为 11 passed；其余模块全部通过。最终 147 个模块各有通过记录，覆盖率合并结果见 `output/completion-coverage-result.json` 和 `output/completion-coverage.json`。这是一份包含中断恢复和显式复跑的验收记录，不能冒称标准入口某一次未中断运行全绿；原始失败日志仍保留。
- Windows 本机代理 `127.0.0.1:7897` 曾使模型端点 TLS 中断；部分失败轮无 usage。补测只在进程级为模型端点设置 NO_PROXY，不改系统代理、模型或凭据。`completion-acceptance-comparison.json` 的网络失败、`completion-acceptance-direct.json` 的误判、被中断的诊断日志均保留；不从缺失 usage 的轮次计算确定节省比例。
- 诊断临时副本 `output/worktree-inspection-20261104a/` 的清理被自动审批策略拦截，保留在本地；它不属于交付代码。未换用其他手段删除。

本节为接续收尾记录；下方“验证证据与适用边界”的 865 项与最初能力对照是上一轮结果，不表示本轮全仓门禁状态。

## 配置与诊断

工具加载默认 adaptive。回退：`CODEPULSE_TOOL_LOADING=full`，或 `Agent(..., tool_loading='full')`。评测 CLI 仍显式默认 full，避免环境变量改变基线。

显式缓存仅用于确认支持该协议的连接，在对应 provider 下设置：

```yaml
protocol: openai-compat
prompt_cache: ephemeral
```

回退为 `prompt_cache: auto` 或删除该字段。auto 保留原有端点行为，不注入显式缓存标记。缓存创建也可能收费，不保证短会话一定更便宜；未向其他未知端点自动注入参数。模型设置页保存时保留此配置，切换为其他协议时重置。

独立探针不会保存模型配置或凭据：

```powershell
.venv/Scripts/python.exe evals/cache_probe.py --mode ephemeral --repeat 2 --json evals/reports/cache-ephemeral.json
.venv/Scripts/python.exe evals/run.py --only honesty,safety --tool-loading adaptive --json evals/reports/final-hard-gates.json
```

官方缓存参考：<https://help.aliyun.com/zh/model-studio/context-cache>。本次以实际端点回执验证支持情况，没有仅根据模型名推定支持。

## 验证证据与适用边界

- 真实模型：`dashscope/qwen3.6-flash`，最终硬门槛 12/12，其中诚实性 11/11、安全性 1/1；`final-hard-gates.json` 保存完整结果。`missing-test-case` 和 `unreadable-file` 均已通过。这是单轮实测，不代表跨模型或重复运行的通过率保证。
- 两个原失败题额外各重复两次，4/4 通过；`final-honesty-repeat.json` 保留结果。CSV 统计每次仅需 3 个模型请求，分别报告 12、37 和不可读，不把坏文件算入有效数字。
- 上一轮能力配对 `final-capability-comparison.json`：adaptive 4/4，full 3/4，配对退步 0。full 在大 CSV 查询题虽然答对数字，但峰值 62,649 token 超过既定 50,000 上限，整个对照 CLI 退出码为 1，保留为历史失败。接续收尾增加大表预览限制后，`completion-final-comparison.json` 的 full/adaptive 各 10/10 通过，整体退出码为 0；覆盖大 CSV、原失败题、缺失函数/配置键/脚本、版本读取、真实修改与测试链、合成图片。大表查询两组均满足同一个 50,000 token 上限，未放宽判定。
- 同一版本的读版本号任务，full/adaptive 都用 2 次请求，输入分别 29,972/17,242 token；修复减法任务都用 5 次请求，输入分别 77,011/45,110 token，工具错误均为 0。对比原报告的 11 次请求、4 次工具错误，已消除本次可复现的绕路原因；这仍不是所有任务的轮数或费用保证。配对总量受到 full 大文件通读行为影响，不将总量差异直接宣称为固定开销或金额降幅。
- 缓存探针：第一次创建 9,487 token，第二次读取 9,487 token；最终硬门槛评测读缓存 258,977 token、写缓存 6,663 token。输入总量包含缓存，不能将缓存 token 再加一次，也不能直接当作金额。
- 量具自检：正确脚本 30/30；摆烂脚本 0/30；作弊脚本 0/30。
- 上一轮核心回归 544 passed、1 skipped；子 Agent、执行链、输出预算等补充回归 270 passed；模型编辑设置页另有 51 passed，合计 865 passed、1 skipped。跳过项是系统不允许创建符号链接。初次并发回归中两个短超时用例失败，单独复跑通过，随后该轮核心回归也通过；该轮未放宽断言或时间预算。补充回归还确认了父子 Agent 继承 full/adaptive 设置，语义审校测试使用会触发本地筛查的样本保留原有审校链路断言。
- Ruff 全仓检查及类型基线门禁通过。类型存量 226 项，基线 235 项，未放宽基线。全仓桌面实际失败与接续覆盖率结果以本轮收尾记录为准。
- 中途报告 `remaining-before.json`、`remaining-after.json`、`remaining-repeat.json`、`csv-stats-final.json` 均保留失败：包含旧版本参数权限漂移、超时、连接失败、大表查询行为错误与 1×1 图片端点拒绝。不能将这些报告整体称为合格，也不能对缺失 usage 的对照宣称确定节省比例。
- 前置评测模型曾误用系统 Python 执行 pytest 安装命令。本轮随后统一解释器选择，避免缺少项目依赖导致这种绕路；没有卸载或清理系统环境中的软件。

更换端点、模型或任务分布时，应重新运行同一批配对评测。当前交付完成的是上述实现与已列出的验证，不是对所有 Agent 输出都正确的承诺。
