"""Per-turn presentation state. Never mutate the event, model history or execution journal."""
from __future__ import annotations

from collections import Counter
import json
import re
from typing import Any

_ACTIONS = {
    "read": ("inspect", "读取文件"), "read_image": ("inspect", "查看图片"),
    "find": ("inspect", "查找文件"), "search": ("inspect", "搜索内容"),
    "edit": ("change", "编辑文件"), "write": ("change", "写入文件"),
    "apply_patch": ("change", "应用补丁"), "run": ("command", "运行命令"),
    "web_search": ("research", "搜索网页"), "web_fetch": ("research", "读取网页"),
    "verify_task": ("verify", "核对任务结果"), "update_plan": ("plan", "更新计划"),
}
_STAGES = {
    "inspect": ("正在检查项目文件", "文件检查"),
    "change": ("正在修改文件", "文件修改"),
    "command": ("正在运行命令", "命令执行"),
    "test": ("正在运行测试", "测试命令"),
    "verify": ("正在核对任务结果", "结果核对"),
    "research": ("正在查阅资料", "资料查阅"),
    "plan": ("正在更新计划", "计划更新"),
    "other": ("正在执行工具", "工具操作"),
}
_TEST = re.compile(
    r"^(?:python(?:3)? -m (?:pytest|unittest)|pytest|npm (?:run )?test|pnpm test|"
    r"cargo test|go test|python(?:3)? (?:check|test\w*)\.py)(?:\s+[^;&|<>\r\n]*)?$"
)


def opening(prompt: str) -> str:
    """Describe intent, without quoting user text or claiming any tool has run."""
    if re.search(r"测试|断言|\btests?\b", prompt, re.I) and re.search(r"修复|复现|修正|\bfix\b", prompt, re.I):
        return "我会先核对失败原因，再检查修改和复测结果。"
    if re.search(r"流式|流传输|\b(?:sse|streaming)\b", prompt, re.I):
        return "我会沿着流式输出的调用链，核对事件的产生、传输和展示。"
    if re.search(r"项目结构|扫描.{0,15}项目|目录结构", prompt):
        return "我会先看项目结构，再梳理关键模块之间的关系。"
    if re.search(r"修复|排查|复现|调试|\b(?:fix|debug)\b", prompt, re.I):
        return "我会先核对问题表现，再检查原因和验证方法。"
    if re.search(r"测试|覆盖|\btests?\b", prompt, re.I):
        return "我会先检查测试范围，再核对预期行为和实际结果。"
    if re.search(r"评价|评估|评审|审查|\b(?:review|evaluate|audit)\b", prompt, re.I) and re.search(r"项目|代码|仓库|\b(?:code|repo)\b", prompt, re.I):
        return "我会先看项目结构、核心代码和测试配置，再结合证据给出客观评价。"
    if re.search(r"项目|代码|文件|仓库|\b(?:code|repo|files?)\b", prompt, re.I):
        return "我会先梳理相关文件和调用关系，再整理结论。"
    return "我正在梳理任务要求和需要核对的信息。"


def action(name: str, args: dict) -> tuple[str, str]:
    if name == "run" and _TEST.fullmatch(str(args.get("command", "")).strip()):
        return "test", "运行测试"
    return _ACTIONS.get(name, ("other", name))


def command_exit(content: str) -> int | None:
    """An accepted nonzero command exit is not evidence that tests passed."""
    try:
        body = json.loads(content)
        if isinstance(body, dict) and "is_error" in body and "content" in body:
            body = json.loads(body["content"])
    except (TypeError, ValueError):
        return None
    code = body.get("exit_code") if isinstance(body, dict) else None
    return code if type(code) is int else None


def verification_hint(report: Any) -> str:
    """Only report coverage gaps documented by the independent evaluator."""
    if not isinstance(report, dict):
        return ""
    violations = report.get("spec_violations")
    if isinstance(violations, list) and violations:
        # Never paste a constraint/user prompt or retry instruction into the UI.
        limit = re.search(r"当前正文共 (\d+) 字，超过上限 (\d+)", str(violations[0]))
        if limit:
            return f"回答共 {limit[1]} 字，超过要求的 {limit[2]} 字。"
        return f"有 {len(violations)} 项交付要求未满足。"
    missing = report.get("unverified_operations")
    if isinstance(missing, list) and missing:
        return f"独立验收尚未覆盖 {len(missing)} 项操作。"
    failed = report.get("failed_operations")
    if isinstance(failed, list) and failed:
        return f"有 {len(failed)} 项操作未成功，可展开操作详情核对。"
    return ""


def receipt(tool: dict) -> str:
    status = tool.get("execution_status")
    result = tool.get("result")
    if result and result.get("code") in {"timeout", "cancelled"}:
        return result["code"]
    if status in ("interrupted", "cancelled", "uncertain", "not_applied"):
        return status
    if result is not None:
        return "failed" if result.get("is_error") or status == "failed" else "completed"
    if tool["phase"] == "end":
        return "interrupted"
    approval = tool.get("approval_status")
    if approval == "awaiting_approval":
        return "waiting"
    if approval in {"allow_once", "allow_session", "allow_always", "approved", "reuse", "legacy_broad_rule"}:
        return "running"
    if approval in {"denied", "expired", "unavailable"}:
        return "closing"
    return "running" if tool["phase"] == "start" else "requested"


PENDING = {"requested", "waiting", "running", "closing"}


class TurnPresentation:
    """One entry per call. Parallel calls close independently, in delivery order."""

    def __init__(self, prompt: str = ""):
        self.tools: dict[str, dict] = {}
        self.pending: dict[str, str] = {}
        self.waiting: set[str] = set()
        self.counts: Counter[str] = Counter()
        self.phase = ""
        self.phase_id = 0
        self.stage = opening(prompt)
        self.summary = ""
        self._last_kind = ""

    def observe(self, tool: dict) -> dict | None:
        key = tool["tool_id"]
        previous = self.tools.get(key, {})
        if previous and previous["status"] not in PENDING:
            return None
        item = {**previous, **tool}
        item["arguments"] = tool.get("arguments") or previous.get("arguments", {})
        status = receipt(tool)
        if previous.get("status") == "running" and status == "requested":
            return None
        kind, label = action(item["name"], item["arguments"])
        if item["name"] == "run" and item.get("result"):
            item["exit_code"] = command_exit(item["result"].get("content", ""))
            if kind == "test" and item["exit_code"] and status == "completed":
                status = "nonzero"
        item.update(status=status, label=label)
        if item == previous:
            return None
        self.tools[key] = item
        if status == "waiting":
            self.waiting.add(key)
        else:
            self.waiting.discard(key)
        if status in PENDING:
            self.pending[key] = kind
        else:
            self.pending.pop(key, None)
            self.counts[status] += 1
        current = next(iter(self.pending.values()), kind)
        if not self.pending:
            self._last_kind = kind
            total = self.counts.total()
            ok = self.counts["completed"]
            self.summary = f"已完成 {ok} 项操作" if ok else ""
            if total > ok:
                self.summary += ("，" if ok else "") + f"{total - ok} 项未确认成功"
            if kind == "test" and item.get("exit_code") is not None:
                exit_summary = f"测试命令退出码为 {item['exit_code']}"
                self.summary = exit_summary if total == 1 else f"{self.summary}，{exit_summary}"
            elif total == ok == 1:
                self.summary = f"{_STAGES[kind][1]}已完成"
            self.stage = self.summary + "，正在核对结果。"
            self.phase = ""
        else:
            if self.phase != current:
                self.phase = current
                self.phase_id += 1
            prefix = self.summary + "，" if self._last_kind != current and self.summary else ""
            if self.waiting:
                self.stage = "正在等待你的授权。"
            elif status == "closing":
                self.stage = "授权未通过，正在核对执行状态。"
            else:
                self.stage = prefix + _STAGES[current][0] + "。"
        item["phase_id"] = previous.get("phase_id", self.phase_id)
        return item


class WebTurn:
    """Projection at the SSE boundary, with an atomic in-flight snapshot for cursor eviction."""

    def __init__(self, prompt: str, prefix: tuple):
        self.prefix = prefix
        self.progress = TurnPresentation(prompt)
        self.text: list[str] = []
        self.notes: list[dict] = []
        self.meta: dict[str, Any] = {}
        self._ttft = False

    def project(self, raw: dict) -> dict:
        data = raw.copy()
        data.pop("thinking", None)
        data.pop("stream_elapsed_ms", None)
        data.pop("stream_output_tokens", None)
        if self._ttft:
            data.pop("ttft_ms", None)
        elif data.get("ttft_ms"):
            self._ttft = True
        if data.get("reset_text"):
            self.text.clear()
        if data.get("notice_kind") == "repair_retry":
            self.progress.stage = "正在按交付要求重新核对结果。"
            data["stage"] = self.progress.stage
        if data.get("text"):
            self.text.append(data["text"])
        if "tool" in data:
            item = self.progress.observe(data.pop("tool"))
            if item:
                if self.text and item["name"] != "ask_user":
                    data["seal_text"] = True
                    self.notes.append({"commentary": "".join(self.text)})
                    self.text.clear()
                data.update(tool=item, stage=self.progress.stage, phase_id=self.progress.phase_id)
        for key in ("outcome", "task_status", "plan", "error"):
            if key in data:
                self.meta[key] = data[key]
        if any(k in data for k in ("notice", "user_message", "compact", "retry")):
            self.notes.append({k: data[k] for k in (
                "notice", "notice_kind", "user_message", "steering_id", "compact", "retry"
            ) if k in data})
        return data

    def close_pending(self, history, *, cancelled: bool):
        """Prefer committed receipts over guesses if cancellation raced delivery."""
        if not self.progress.pending:
            return
        from .agent.runner_helpers import result_code_from_content
        receipts = {}
        for message in reversed(history):
            if message.role == "user" and not message.tool_results and not getattr(message, "steering_id", ""):
                break
            for block in message.tool_results:
                receipts.setdefault(block.tool_use_id, block)
        for key in list(self.progress.pending):
            block = receipts.get(key)
            terminal = {"tool_id": key, "phase": "end",
                        "execution_status": "cancelled" if cancelled else "interrupted"}
            if block:
                terminal.update(execution_status=block.execution_status, result={
                    "content": block.content, "is_error": block.is_error,
                    "code": result_code_from_content(block.content) if block.is_error else "ok",
                })
            item = self.progress.observe(terminal)
            if item:
                yield {"tool": item}

    def snapshot(self) -> dict:
        return {
            **self.meta, "stage": self.progress.stage, "phase_id": self.progress.phase_id,
            "tools": list(self.progress.tools.values()), "notes": self.notes,
            "text": "".join(self.text),
        }
