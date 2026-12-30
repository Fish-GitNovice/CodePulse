"""Optional local evidence for previously authorized, complete plain text reads."""
from __future__ import annotations

from ..tool.files import ReadFile


def source_versions(agent, conv, destination, write_id):
    """A change, missing body, disabled reader or uncertain permission means abstain."""
    if (conv is None or not agent._tool_allowed("read") or not agent.registry.is_builtin_tool("read")
            or (agent.tool_filter and not agent.tool_filter("read"))
            or getattr(getattr(agent, "hook_engine", None), "rules", None)):
        return ""
    reader = agent.registry.get("read")
    if not isinstance(reader, ReadFile):
        return ""
    sources = {}
    versions = {}
    for msg in reversed(conv.history[-80:]):
        if msg.role == "user" and not msg.tool_results:
            break
        for result in msg.tool_results:
            if (result.data_version and not result.archive_path and not result.raw_hash
                    and not result.is_error and result.content):
                versions[result.tool_use_id] = result.data_version
        for call in msg.tool_uses:
            if msg is conv.history[-1] and call.name == "write" and call.tool_use_id == write_id:
                continue
            if call.name in {"write", "edit", "apply_patch", "run"}:
                return ""
            if call.name != "read":
                continue
            path = call.input.get("path")
            version = versions.get(call.tool_use_id)
            if not version or not path or sources.setdefault(path, version) != version:
                return ""
        if len(sources) > 32:
            return ""
    else:
        return ""  # incomplete turn history
    if len(sources) < 2:
        return ""
    for path, version in sources.items():
        resolved = reader.path(path)
        if resolved == destination or not reader.sandbox.contains_resolved(resolved):
            return ""
        if agent.permission_engine.check("read", {"path": str(resolved)}).effect != "allow":
            return ""
        if not reader.matches_read_version(conv, path, version):
            return ""
    return (f"本次写入后逐个核对了本轮已完整读取的 {len(sources)} 个来源，"
            "文件内容摘要均与各自读取版本一致。可对照已有原文复核产物，此记录不证明业务正确。")


def version_note(agent, destination, write_id):
    from ..runtime_context import current_caller
    from ..prompt.request_hints import cache_friendly
    caller = current_caller()
    if caller is None or caller[0] is not agent:
        return ""
    try:
        if cache_friendly(agent):
            return source_versions(agent, caller[1], destination, write_id)
    except (OSError, TypeError, AttributeError, ValueError, RuntimeError):
        # Evidence is optional. Never retry a committed mutation for a failed probe.
        return ""
    return ""
