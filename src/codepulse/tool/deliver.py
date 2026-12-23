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
    description = ("把本轮真正交付给用户的成品文件登记为产物（界面会在产物面板中展示简介并支持直接预览/打开）。"
                   "只登记用户要的最终成果，如作业、报告、文档、生成的表格、可打开的网页/HTML5 游戏主入口（如按主题命名的 *.html 或独立子目录的 index.html；"
                   "同工作目录已有其他任务的无关 index.html 时不得覆盖，应使用独立文件名或子目录，含交互或视觉修改后的最终可预览入口）或用户明确要保存的文件；"
                   "严格按用户本轮明确要求的文件类型交付：若用户明确只要代码和图片等特定格式，仅登记这些目标文件，不要把为了渲染或截图而生成的中间 *.html 等未要求格式一并登记；"
                   "建议填写 summary（一句简洁中文，说明文件用途或主要内容）以便在产物面板中清晰介绍给用户；"
                   "登记时会在已有读取授权内自动重新打开文件检查格式与结构，返回检查证据及未检查项；"
                   "检查失败时先修复再交付，检查通过不代表事实、答案或完整排版正确。"
                   "一次任务可多次调用，每次一个文件。过程中的临时脚本、构建工具、测试截图、零散的 JS/CSS 子文件不要登记；"
                   "纯问答、后端/库代码小修等没有用户可打开成品的任务不调用。generate_image/generate_video 的产物会自动登记，无需再调用。")
    parameters = schema(
        ["path"],
        path="要交付给用户的成品文件路径",
        summary="可选：用一句简洁的中文介绍这个产出的用途或主要内容（建议 10–40 字），将展示在产物面板中",
    )
    requires_permission = False
    # 交付包含只读文件检查，但它描述的是写入成果；保持非 read_only，
    # 规划模式的只读工具清单就不会出现它——规划阶段不该宣布交付物。
    read_only = False
    timeout = 150

    async def _execute(self, args: dict[str, Any]) -> Result:
        from ..agent.context import current_caller
        from ..artifacts import capture_artifact_snapshot, record_workspace_deliverable
        from ..permission.rule import secret_file_name
        caller = current_caller()
        session_id = ""
        session_dir: Path | None = None
        if caller is not None:
            agent = caller[0]
            runtime = getattr(getattr(agent, "context_manager", None), "runtime", None)
            if runtime is not None:
                session_id = str(getattr(runtime, "session_id", "") or "")
                if session_id:
                    session_dir = getattr(runtime, "session_dir", None)
            if session_dir is None:
                fh = getattr(agent, "file_history", None)
                if fh is not None and getattr(fh, "directory", None) is not None:
                    session_dir = Path(fh.directory).parent

        def declare(cancelled: Event) -> Result:
            # 普通会话可只登记外部路径，隔离任务只允许当前工作树。
            raw = resolve_path(args["path"])
            if raw.startswith(("\\\\", "//")):
                return Result(f"不支持交付网络共享路径：{raw}", True, "invalid_arguments")
            candidate = Path(raw).expanduser()
            path = (candidate if candidate.is_absolute() else self.cwd / candidate).resolve()
            if self.sandbox.root_only and not self.sandbox.contains(path):
                return Result("隔离任务只允许交付当前 Worktree 内的文件", True, "worktree_boundary")
            # Declaring an outside artifact still grants no read access.
            if str(path).startswith(("\\\\", "//")):
                return Result("不支持交付网络共享路径", True, "invalid_arguments")
            can_validate = self.sandbox.contains(str(path)) and not secret_file_name(str(path))
            unverified_reason = '当前读取授权不允许校验内容，仅登记路径；需授权后另行校验'
            if caller is not None:
                # The engine is authoritative for approved outside paths too:
                # full access, exact file rules and session grants must not be
                # discarded by an additional project-only sandbox check.
                # Without a caller, retain the sandbox-only fallback.
                agent = caller[0]
                tool_enabled = (agent.registry.get('validate_file') is not None
                                and agent._tool_allowed('validate_file')
                                and (agent.tool_filter is None or agent.tool_filter('validate_file')))
                if not tool_enabled:
                    can_validate = False
                    unverified_reason = 'validate_file 工具未启用或不在当前允许范围内，仅登记路径；需启用该工具后另行校验'
                else:
                    can_validate = agent.permission_engine.check('validate_file', {'path': str(path)}).effect == 'allow'
            if can_validate or caller is None:
                if not path.exists():
                    return Result(f"文件不存在，无法交付：{path}", True, "file_not_found")
                if not path.is_file():
                    return Result(f"交付的必须是文件，不是目录：{path}", True, "not_a_file")
            if not can_validate:
                report = {'status': 'unverified', 'path': str(path),
                          'not_checked': [unverified_reason]}
            else:
                from ..documents.document_validation import validate_file
                from ..verification import file_verification
                raw_report = validate_file(path, cancelled)
                report = file_verification(raw_report)
            payload: dict[str, Any] = {'path': str(path), 'verification': report}
            raw_summary = args.get('summary')
            if isinstance(raw_summary, str):
                summary = ' '.join(raw_summary.split()).strip()[:160]
                if summary:
                    payload['summary'] = summary
            snapshot = capture_artifact_snapshot(path, session_dir) if (can_validate and session_dir is not None) else None
            if snapshot is not None:
                payload['snapshot'] = snapshot.to_dict()
            if can_validate and session_id:
                record_workspace_deliverable(
                    self.cwd,
                    path,
                    session_id,
                    sha256=snapshot.sha256 if snapshot is not None else "",
                )
            failed = report['status'] == 'failed'
            return Result(json.dumps(payload, ensure_ascii=False),
                          failed, 'verification_failed' if failed else 'ok', verification=report)
        return await _background(declare)
