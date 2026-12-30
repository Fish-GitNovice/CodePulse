"""Optional built-in guidance. Never rewrite message text or external policies."""
from __future__ import annotations

from ..harness_profile import harness_profile
from ..work_updates import UPDATE_INTERVAL
from .projection import is_builtin_system_prompt


def show_catalog(denied_tools) -> bool:
    # A temporary tool-loading decision is not a denial. Keep discoverable skills.
    return "load_skill" not in (denied_tools or ())


def cache_friendly(agent) -> bool:
    return (getattr(agent.provider, "cache_guided_instructions", False) is True
            and harness_profile() == "slim" and is_builtin_system_prompt(agent.system))


def routine_policy_present(agent, updates) -> bool:
    # The built-in prefix already includes UPDATE_RULE. User cadence takes priority.
    return (cache_friendly(agent) and not updates.quiet and not updates.detailed
            and updates.interval == UPDATE_INTERVAL)


def routine_batch(registry, messages) -> bool:
    """The normal cadence also covers completed, read-only extension calls."""
    if builtin_batch(registry, messages):
        return True
    if len(messages) < 2 or not messages[-1].tool_results:
        return False
    calls = messages[-2].tool_uses
    results = messages[-1].tool_results
    return bool(calls and len(calls) == len(results)
                and {c.tool_use_id for c in calls} == {r.tool_use_id for r in results}
                and all(not r.is_error and r.content and not r.archive_path for r in results)
                and all(getattr(registry.get(c.name), "read_only", False) is True for c in calls))


def builtin_batch(registry, messages) -> bool:
    # External tools can require their own progress and receipt conventions.
    for message in reversed(messages):
        if message.tool_uses:
            return all(registry.is_builtin_tool(call.name) for call in message.tool_uses)
        if not message.tool_results:
            break
    return False


def read_reuse_hint(names) -> str:
    if "read" not in names:
        return ""
    return "验收可直接对照上下文中完整、仍有效的原文与产物。缺失、截断、可能变化或用户要求时按需复读。"


def visible_writes_only(report, messages) -> bool:
    """Omit only redundant target lists, never failed or missing evidence."""
    pending = report.get("unverified_operations")
    if (not pending or report.get("failed_operations") or report.get("unverified_artifacts")
            or report.get("checks") or report.get("ui_quality", {}).get("status") == "partial"):
        return False
    if any(op["tool"] not in {"write", "edit", "apply_patch"} for op in pending):
        return False
    needed = {op["tool_id"] for op in pending}
    if not all(needed):
        return False
    seen = set()
    for message in reversed(messages):
        if message.role == "user" and not message.tool_results:
            break
        for result in message.tool_results:
            if not result.is_error and not result.archive_path:
                seen.add(result.tool_use_id)
        for call in message.tool_uses:
            if call.tool_use_id in seen and call.input:
                needed.discard(call.tool_use_id)
        if not needed:
            return True
    return False


WRITE_CHECK = ("待核对事实见本轮文件修改回执。写入和读回仅证明落盘，仍须按用户要求核验最终版本的内容和功能。"
               "无关成功不能代替验收，无法核验时说明具体目标和限制，不得声称全部完成。")

# These conditional rules are stable across the turn. Only the matching,
# redundant reminder may be omitted after inspecting the projected history.
WRITE_POLICY = "文件写入回执只证明落盘，仍须按用户要求验收最终内容和功能，未核验项如实说明。"
MISSING_POLICY = "读取失败不算取得内容。保留缺失事实，按用户要求处理备用来源，未解决的缺口须说明。"


def write_policy(names):
    return WRITE_POLICY if names & {"edit", "write", "apply_patch"} else ""


def missing_policy(names):
    return MISSING_POLICY if "read" in names else ""


def batch_policy(names):
    if "read" in names and names & {"write", "edit", "apply_patch"}:
        return ("跨文件重构时，已确定且相互独立的多个文件修改可在同一响应分别调用，不必逐文件等待。"
                "独立读取同理。每项单独授权，有依赖、需确认或用户指定顺序时逐步执行。")
    return ""


def guidance(agent, names):
    """Keep one rule per concern without adding new instructions at turn boundaries."""
    if not cache_friendly(agent):
        return read_reuse_hint(names)
    return " ".join(filter(None, (read_reuse_hint(names), write_policy(names),
                                 missing_policy(names), batch_policy(names))))


def can_use_policy(report, messages, names, goal):
    """Only cover visible, correlated calls. Never change the tracker itself."""
    writes = report.get("unverified_operations", ())
    failures = report.get("failed_operations", ())
    if not (writes or failures) or report.get("checks") or report.get("unverified_artifacts"):
        return False
    if report.get("ui_quality", {}).get("status") == "partial":
        return False
    # A user-specified missing input is an explicit deliverable constraint.
    # Keep its detailed warning even when the tool error is still visible.
    if failures:
        from pathlib import Path
        if not goal or any(Path(op["target"]).name.casefold() in goal.casefold() for op in failures):
            return False
    if writes and not write_policy(names):
        return False
    if failures and not missing_policy(names):
        return False
    if any(op["tool"] != "read" or op["code"] != "file_not_found" or not op.get("read_only")
           for op in failures):
        return False
    if any(op["tool"] not in {"write", "edit", "apply_patch"} for op in writes):
        return False
    required = {op["tool_id"]: op["tool"] for op in (*writes, *failures)}
    if not all(required) or not set(required.values()) <= names:
        return False
    seen = set()
    for msg in reversed(messages):
        if msg.role == "user" and not msg.tool_results:
            break
        for result in msg.tool_results:
            name = required.get(result.tool_use_id)
            if (name and result.content and not result.archive_path and not result.raw_hash
                    and result.is_error == (name == "read")
                    and (name != "read" or "file_not_found" in result.content)):
                seen.add(result.tool_use_id)
        for call in msg.tool_uses:
            if (call.tool_use_id in seen and required.get(call.tool_use_id) == call.name
                    and call.input and (call.name != "read" or call.input.get("path"))):
                required.pop(call.tool_use_id)
        if not required:
            return True
    return False


def visible_failure_receipts(report, messages, names, goal, registry, exposed=None):
    """Only omit redundant lists for visible, recoverable result pairs."""
    import json

    failures = report.get("failed_operations", ())
    if (not failures or report.get("checks") or report.get("unverified_artifacts")
            or report.get("operation_counts", {}).get("blocked")
            or report.get("ui_quality", {}).get("status") == "partial"
            or not write_policy(names)):
        return False
    if report.get("unverified_operations"):
        writes = dict(report, failed_operations=())
        if not can_use_policy(writes, messages, names, goal):
            return False
    pending = {op["tool_id"]: op for op in failures}
    if len(pending) != len(failures) or not all(pending):
        return False
    seen = set()
    for msg in reversed(messages):
        if msg.role == "user" and not msg.tool_results:
            break
        for r in msg.tool_results:
            op = pending.get(r.tool_use_id)
            if not op:
                continue
            if not r.is_error or r.archive_path or r.raw_hash or not r.content or len(r.content) > 32768:
                return False
            name = op["tool"]
            if exposed is not None and name not in exposed:
                return False
            try:
                data = json.loads(r.content)
                if data["is_error"] is not True or data["code"] != op["code"] or not data["content"]:
                    return False
                if name == "edit" and name in names and op["code"] == "match_count":
                    pass
                elif (op["code"] == "ok" and op.get("read_only") and not registry.is_builtin_tool(name)
                      and getattr(registry.get(name), "read_only", False) is True
                      and json.loads(data["content"])["passed"] is False):
                    pass
                else:
                    return False
            except (ValueError, TypeError, KeyError, RecursionError):
                return False
            seen.add(r.tool_use_id)
        for call in msg.tool_uses:
            if call.tool_use_id in seen and call.tool_use_id in pending:
                op = pending.pop(call.tool_use_id)
                if call.name != op["tool"] or (call.name == "edit" and not call.input.get("path")):
                    return False
        if not pending:
            return True
    return False
