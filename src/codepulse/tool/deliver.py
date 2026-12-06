"""交付声明：把本轮真正交给用户的成品文件登记为产物。

产物面板只展示用户要的东西，模型写出的中间脚本、被修改的源码不算——
「谁是产物」由这个显式声明决定，而不是「哪个工具写了文件」。
"""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event
from typing import Any

from .base import BaseTool, Result, schema
from .ctx import resolve_path
from .background import _background


class Deliver(BaseTool):
    name = "deliver"
    description = ("把本轮真正交付给用户的成品文件登记为产物（界面会把它作为产物卡片展示并可直接打开）。"
                   "只登记用户要的最终成果，如作业、报告、文档、生成的表格、可打开的网页/HTML5 游戏主入口（如 index.html，含交互或视觉修改后的最终可预览入口）或用户明确要保存的文件；"
                   "登记时会在已有读取授权内自动重新打开文件检查格式与结构，返回检查证据及未检查项；"
                   "检查失败时先修复再交付，检查通过不代表事实、答案或完整排版正确。"
                   "一次任务可多次调用，每次一个文件。过程中的临时脚本、构建工具、测试截图、零散的 JS/CSS 子文件不要登记；"
                   "纯问答、后端/库代码小修等没有用户可打开成品的任务不调用。generate_image/generate_video 的产物会自动登记，无需再调用。")
    parameters = schema(["path"], path="要交付给用户的成品文件路径")
    requires_permission = False
    # 交付包含只读文件检查，但它描述的是写入成果；保持非 read_only，
    # 规划模式的只读工具清单就不会出现它——规划阶段不该宣布交付物。
    read_only = False
    timeout = 150

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..agent.context import current_caller
        caller = current_caller()
        def declare(cancelled: Event) -> Result:
            # 不走沙箱：成品常在项目外（如桌面上的作业），登记也不受目录限制。
            raw = resolve_path(args["path"])
            if raw.startswith(("\\\\", "//")):
                return Result(f"不支持交付网络共享路径：{raw}", True, "invalid_arguments")
            candidate = Path(raw).expanduser()
            path = (candidate if candidate.is_absolute() else self.cwd / candidate).resolve()
            # Declaring an outside artifact still grants no read access.
            in_sandbox = self.sandbox.contains(str(path))
            can_validate = in_sandbox
            if caller is not None:
                # The engine is authoritative for approved outside paths too:
                # full access, exact file rules and session grants must not be
                # discarded by an additional project-only sandbox check.
                # Without a caller, retain the sandbox-only fallback.
                agent = caller[0]
                can_validate = (agent.registry.get('validate_file') is not None
                                and agent._tool_allowed('validate_file')
                                and (agent.tool_filter is None or agent.tool_filter('validate_file'))
                                and agent.permission_engine.check('validate_file', {'path': str(path)}).effect == 'allow')
            if caller is not None and not in_sandbox and not can_validate:
                report = {'status': 'unverified', 'path': str(path),
                          'not_checked': ['当前工具或读取授权不允许校验内容，仅登记路径；需授权后另行校验']}
            else:
                if not path.exists():
                    return Result(f"文件不存在，无法交付：{path}", True, "file_not_found")
                if not path.is_file():
                    return Result(f"交付的必须是文件，不是目录：{path}", True, "not_a_file")
                if not can_validate:
                    report = {'status': 'unverified', 'path': str(path),
                              'not_checked': ['当前工具或读取授权不允许校验内容，仅登记路径；需授权后另行校验']}
                else:
                    from ..documents.document_validation import validate_file
                    from ..verification import file_verification
                    raw_report = validate_file(path, cancelled)
                    report = file_verification(raw_report)
            failed = report['status'] == 'failed'
            return Result(json.dumps({'path': str(path), 'verification': report}, ensure_ascii=False),
                          failed, 'verification_failed' if failed else 'ok', verification=report)
        return await _background(declare)
