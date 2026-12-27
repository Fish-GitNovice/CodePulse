# 流式专项回归命令

工作目录为仓库根目录。各组有交集，执行时间受并发影响。当前工作区含最后新增的授权与修订测试，重新执行早期命令时收集数可能增加。最初 474 项基线与实现后的测试结果分开记录，原始范围如下。

### Web、传输和重试，61 项

```powershell
.venv/Scripts/python -m pytest -q tests/test_turn_hub.py tests/test_web_server.py tests/test_phase4_web_frontend.py tests/test_stream_retry.py tests/test_web_persist_error.py tests/test_audit_stream_events.py
```

### 桌面与 Agent，200 项

```powershell
.venv/Scripts/python -m pytest -q tests/test_desktop_thinking.py tests/test_desktop_stream_animation.py tests/test_stream_port.py tests/test_agent_reliability_boundaries.py tests/test_agent_permission.py tests/test_agent_progress.py tests/test_audit_serial_tools.py tests/test_long_run_reliability_fixes.py tests/test_agent_maturity.py
```

### 执行、恢复和超时，213 项

```powershell
.venv/Scripts/python -m pytest -q tests/test_explicit_steps.py tests/test_read_cache.py tests/test_extreme_audit_remediation.py tests/test_review_agent_hook_fixes.py tests/test_execution_reliability.py tests/test_desktop_session_cache.py tests/test_subagent.py::test_agent_tool_timeout_hands_over_to_background
```

### 流式核心、Qt 与执行边界扩测（516 项通过，3 项失败）

```powershell
.venv/Scripts/python -m pytest -q --tb=short tests/test_turn_hub.py tests/test_web_server.py tests/test_phase4_web_frontend.py tests/test_stream_retry.py tests/test_web_persist_error.py tests/test_audit_stream_events.py tests/test_desktop_thinking.py tests/test_desktop_stream_animation.py tests/test_stream_port.py tests/test_agent_reliability_boundaries.py tests/test_agent_permission.py tests/test_agent_progress.py tests/test_audit_serial_tools.py tests/test_long_run_reliability_fixes.py tests/test_agent_maturity.py tests/test_explicit_steps.py tests/test_read_cache.py tests/test_extreme_audit_remediation.py tests/test_review_agent_hook_fixes.py tests/test_execution_reliability.py tests/test_desktop_session_cache.py tests/test_subagent.py::test_agent_tool_timeout_hands_over_to_background tests/test_turn_presentation.py tests/test_stream_projection.py tests/test_public_progress_flow.py tests/test_inference_runtime.py tests/test_stream_paint.py
```

### Qt 扩测（242 项通过，2 项失败）

```powershell
.venv/Scripts/python -m pytest -q --tb=short tests/test_desktop_process.py tests/test_desktop_steering_segments.py tests/test_message_footer.py tests/test_desktop_steering.py tests/test_desktop_tools.py tests/test_desktop_approval.py tests/test_desktop_transcript_wheel.py tests/test_desktop_spinner.py tests/test_desktop_performance_stability.py tests/test_desktop_permissions.py tests/test_desktop_session_loader.py tests/test_desktop_compact_responsiveness.py
```

### 终端、回复与提示词（231 项通过）

```powershell
.venv/Scripts/python -m pytest -q --tb=short tests/test_tui_typewriter.py tests/test_tui_streaming.py tests/test_tui_steering.py tests/test_tui_tool_results.py tests/test_tui_settings.py tests/test_prompt_projection.py tests/test_reply_review.py tests/test_final_reply_fixes.py tests/test_prompt_pipeline.py
```

### 包含上述失败项的复测（426 项通过）

```powershell
.venv/Scripts/python -m pytest -q --tb=short tests/test_public_progress_flow.py tests/test_desktop_permissions.py tests/test_stream_port.py tests/test_stream_projection.py tests/test_phase4_web_frontend.py tests/test_prompt_projection.py tests/test_reply_review.py tests/test_web_server.py tests/test_turn_hub.py tests/test_turn_presentation.py tests/test_inference_runtime.py tests/test_desktop_thinking.py tests/test_desktop_session_cache.py tests/test_audit_stream_events.py tests/test_stream_retry.py tests/test_web_persist_error.py --junitxml=tmp/recheck.xml
```

### 规格修订及终端复测（327 项通过）

```powershell
.venv/Scripts/python -m pytest -q --tb=short tests/test_spec_check.py tests/test_stream_projection.py tests/test_turn_hub.py tests/test_phase4_web_frontend.py tests/test_web_persist_error.py tests/test_web_server.py tests/test_public_progress_flow.py tests/test_desktop_permissions.py tests/test_agent_maturity.py tests/test_reply_review.py tests/test_tui_typewriter.py tests/test_tui_streaming.py tests/test_final_reply_fixes.py tests/test_prompt_projection.py tests/test_prompt_pipeline.py tests/test_prompt_hardening.py
```

### 授权阶段调整后复测（220 项通过）

```powershell
.venv/Scripts/python -m pytest -q --tb=short tests/test_stream_projection.py tests/test_turn_hub.py tests/test_phase4_web_frontend.py tests/test_web_server.py tests/test_web_persist_error.py tests/test_stream_retry.py tests/test_turn_presentation.py tests/test_desktop_approval.py tests/test_desktop_steering_segments.py tests/test_public_progress_flow.py tests/test_agent_permission.py tests/test_spec_check.py tests/test_agent_progress.py tests/test_desktop_process.py tests/test_audit_stream_events.py tests/test_inference_runtime.py tests/test_desktop_stream_animation.py
```

## 浏览器微基准

在装有 Playwright 和 Chromium 的环境中运行。可通过 --js 传入自行留存的改前 app.js。脚本隔离了模型服务，不读写项目会话。

```powershell
.venv/Scripts/python scripts/benchmark_stream_ui.py
```

## 复现真实任务

在单独工作区复制 src/codepulse，使用测试会话与已配置的模型。保持原授权规则，不授权额外命令。以下场景需要真实服务，耗时和工具选择随模型而变。

1. 扫描结构，读取 agent/runner.py、agent/runner_stream.py 和 server/turn_hub.py，要求给出三句流式链路结论。记录 ready、首次正文、工具结束与 done。另一次在首个 start 帧后关闭响应读取，不调用取消，观察自动续订。
2. 在算例根目录创建 calc.py，内容为 `def add(a,b): return a-b`。在 check.py 中导入 add 并断言 `add(5,2)==7`。要求先复现，再修复并追加负数相加测试，重跑 `python check.py`。核对脚本、退出码、运行记录与独立验收。
3. 先读 missing-839.py，再读 calc.py 和 check.py，明确禁止执行命令。另一次让模型逐一检查 agent 下文件，在工具运行中点击停止。各次都在结束后重新打开历史。
4. 在 agent 选 runner_stream、runner_tools、runner_phases、runner 和 types，在 server 选 app、turn_hub、terminal、__init__ 和 __main__，在 session 选 controller、lease、backends、list 和 load。每个 .py 文件只读前 80 行，分组写职责、文件和行号，限 300 字。对照执行账本中 15 条 read 和实际正文。

[返回审计报告](../stream-output-audit.md)
