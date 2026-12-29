# Agent 回复、工具与上下文回归

在仓库根目录运行 `.venv\Scripts\python.exe -m pytest -q tests/test_harness_fidelity.py`。用例使用本地脚本响应、临时工作区和模拟工具，无需模型密钥。完整回归另跑 `.venv\Scripts\python.exe -m pytest`。

## 配置与兼容性

| 环境变量 | 默认行为 | 可选设置 |
| --- | --- | --- |
| `CODEPULSE_TOOL_LOADING` | 留空时按授权后的工具集与模型窗口选择。窗口小于 64,000、未知或工具定义超过 48,000 字符时使用 `adaptive`。其余情况在同时具备 Agent 和 TeamCreate 时使用 `guided`，否则使用 `full` | `adaptive`、`guided`、`full`。构造 Agent 时的显式选项优先 |
| `CODEPULSE_CONTEXT_ROLE` | `auto`，兼容接口上的 DeepSeek 把运行时上下文放入首条系统消息，其他兼容端点沿用原先的末尾位置 | `system` 或 `user`。改变布局也会改变前缀缓存，需在实际端点测量 |
| `CODEPULSE_DEEPSEEK_SAMPLING` | 保留模型原有的采样限制。请求跟踪记录被调整的值和原因 | `passthrough` 在 DeepSeek 思考模式下透传显式采样值，是否接受由端点决定 |
| `CODEPULSE_LANGUAGE_HINT` | 内置提示检测到英文请求时补充语言提示，保留用户指定的语言和输出格式 | `off` 关闭提示 |
| `CODEPULSE_REPLY_REVIEW` | 配置了审校模型时按需审校 | `0` 关闭审校及其校准流程 |
| `CODEPULSE_REPLY_CALIBRATION` | 审校启用时按需校准 | `0` 单独关闭校准 |
| `CODEPULSE_DECISION_CHECK` | 满足证据和时间条件时复核决策 | `0` 关闭额外模型复核 |
| `CODEPULSE_SHARE_PERSONAL_MEMORY` | 个人事实和经历只在来源项目中自动附带。缺少来源的旧记录保留在磁盘，默认不自动附带。通用用户偏好和反馈仍可共享 | `1` 允许跨项目附带个人事实和经历，包括历史记录 |

## 验收要点

- 原样输出只保护当前用户明确提供的内容。未闭合的工具标记、拒答和失败回执不能触发多余执行或抹掉有效正文。
- 读取完成后，主会话在最后一轮仍可交付明确的只读查询结果。子代理的轮数上限、未完成任务和超时后的重复提交保护仍然生效。
- 已调用工具和成功发现的工具在跨轮恢复时重新检查权限。用户明确指代上轮发现的工具时，仍需检查指代是否明确。子代理各自按实际工具集选择加载方式。
- 目录规范变更后重新确认。无法交互时，未确认的规范不会随请求发给模型，相关写入也不执行。
- 无界面模式的 JSON 用量按 `reply_review`、`reply_calibration`、`decision_check` 记录辅助调用的次数、耗时和用量。主请求的上下文估算不使用这些调用作为基准。
- 真实模型评测与离线回放分开记录。回放固定模型输出，可以验证工具序列、状态推进和判分是否保持一致。准确率、延迟、费用和缓存命中率需要重新请求模型后测量。
