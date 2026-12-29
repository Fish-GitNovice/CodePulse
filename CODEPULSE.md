# CodePulse 项目工程约定

本文件供开发与 AI 协作时参考，约束仓库的架构边界与代码质量底线。

## 1. 核心架构分层

- **核心运行时（`src/codepulse/`）**：`agent/`（ReAct 主循环）、`tool/`（内置工具）、`permission/`（三层权限判定与 OS 沙箱）、`compact/`（上下文压缩）、`llm/`（模型适配）、`session/`（会话与生命周期）、`prompt/`（系统提示与动态提醒）。
- **交互入口**：PySide6 桌面端（`src/codepulse/desktop/` + `src/codepulse/glass/`）、Textual 终端端（`src/codepulse/tui/`）、CLI/无头服务（`cli.py`、`headless.py`、`server/`）。
- **外部扩展**：垂类能力统一走外部 MCP（`mcp_servers/`）或可独立安装的插件（`plugins/`），不侵入核心循环。

## 2. 安全与数据边界

- 所有工具调用必须经过 `PermissionEngine`（规则层 → 任务范围层 → 权限档位层），不可绕过。
- 凭据统一经 `secret_guard` 脱敏，配置解析失败显式报错，不在业务逻辑中静默 `except Exception: pass`。
- 严禁触碰或提交用户本地运行数据（`~/.codepulse/`、仓库内 `.codepulse/` 运行态产物、密钥与评测输出）。

## 3. 工程质量红线

1. **禁止对着评测题写正则或特判**：严禁将 `evals/` 中的特定题干、中文口语话术或单一测试场景硬编码进 `agent/`、`prompt/` 或本文件；提升评测表现只允许通过改进通用系统提示、工具契约与上下文管理实现。
2. **严控文件与函数复杂度**：新增或重构代码避免产生超长单文件（> 800 行）、超长函数（> 120 行）和新的多重 Mixin 继承；优先组合而非继承。
3. **控制包体积与仓库卫生**：不在主仓提交未引用字体、视频壁纸或大体积二进制测试产物；提交保持小步、原子、可回溯，提交前需通过 `ruff check` 与 `scripts/check_types.py`。
