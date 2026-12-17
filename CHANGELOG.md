# Changelog

All notable changes to CodePulse will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- 抽取无 GUI 依赖的公共诊断模块 `codepulse.doctor`，并在终端 TUI 接入 `/doctor [quick]` 与 CLI 接入 `codepulse doctor [--quick] [--project ...]`。
- 为 `codepulse` CLI 新增 `desktop` / `--desktop` 启动入口，与 TUI、`run`、`automation` 收敛到统一命令行。
- 新增仓库符号地图工具能力 `repo_map`（`find(repo_map=true)`）及符号引用分类检索 `search(symbols=true / references=true)`（`426b8d3`）。
- 桌面端模型级联选择器（含推理挡位子菜单）与右侧总览面板状态同步收口（`bc8ecad`），并内置 `Inter` 可变字体（`769c269`）。

### Changed
- 清理 13 个根级历史兼容转发文件（`document_*`、`comfyui_*`、`image_generation`、`game_assets`、`pdf_probe`、`presentation_validation`、`stream_widgets`），全仓调用统一收敛至 `codepulse.documents.*`、`codepulse.media.*` 与 `codepulse.desktop.chat.desktop_stream_widgets`。
- 精简仓库非核心冗杂：清理 97 个一次性 `preview_*`/`bench_*`/`diagnose_*`/`probe_*` 调试脚本、88 份过期过程审计文档/JSON 与未引用截图，以及 `evals/reports/` 历史评测快照。
- 完善 `agent.spec_check` 交付文件约束正则，补齐“写进 / 保存到 / write to / save as”等表达及目录前缀修饰语的识别，防止仅回复聊天不落盘。
- 强化无头守护进程模式（`codepulse run --daemon`）并发取消、交互式权限 RPC 与 `CoreSessionService` 边界解耦（`3297e66`、`7cc0722`）。
- 强化 Windows 嵌套 Job Object 进程树/UI 隔离沙箱（`5e5cf10`、`978e3cc`），并拆分桌面端组合根 `desktop_glass.py` 与六大职责子包。

### Fixed
- 修复设置浮窗与主窗主题不同步（浅色主窗 + 深色设置窗）：嵌入式设置页不再等待 Chromium View Transition 抓旧帧快照（实测阻塞 0.2~1.7s、偶发不回调），改为同步提交新主题并立即放行主窗揭示动画，同时忽略 Chromium 自身 `prefers-color-scheme` 变化，深浅档只跟随宿主下发。
- 修复桌面端点击「设置」卡顿：WebEngine 设置窗关闭后隐藏缓存复用，并在启动后闲时预热，重开不再重建 250KB 页面、重新加载 28MB 字体与阻塞主线程挂载渲染表面。
- 修复设置窗重开闪烁：关闭时隐藏页预重置成干净通用页（清搜索词/弹层/抽屉/MCP 过滤/滚动），重开状态未变则跳过整页同步、变了则等 JS 回执再上屏；背板改为等设置窗真正上屏（Qt 绘制 + 页面就绪 + DWM 合成）后再淡入压暗，不再先黑屏再出面板；预热时以 `WA_DontShowOnScreen` 离屏挂载 WebEngine 表面，真实首开 `show()` 从 ~100-150ms 降到 ~20ms。
- 修复桌面端空白会话 / 窄窗状态下输入卡宽度、侧栏默认宽度、Markdown 列表项与代码块边界混判，以及未落盘实时会话 `_live_meta` 缺少 `model/provider` 字段的问题。

## [0.1.0] - Initial Development Line

### Added
- 通用 AI Agent ReAct 循环、三层权限引擎、上下文九段式压缩、FileHistory 检查点回滚（`/rewind`）与执行账本续做（`ExecutionJournal`）。
- PySide6 毛玻璃桌面端工作台与 Textual 终端 TUI、16 个结构化 Git 工具、文档/PDF/OCR/Excel 工具链、Playwright + APScheduler 后台自动化及 MCP / Skill / Hook / SubAgent / Team / Worktree 体系。
- 本地与 Django SSO 账号服务（`account/`、`services/auth/`）以及垂类能力 MCP 外置服务（`mcp_servers/`）。
