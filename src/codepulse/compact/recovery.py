"""Recovery attachment included after compact summaries."""

from __future__ import annotations

from datetime import datetime, timezone

from .const import FILE_SNAPSHOT_TOKEN_LIMIT, RECENT_FILE_LIMIT
from ..conversation import text_units
from .state import RecoveryState
from ..secret_guard import redact


def _snapshot_text(content: str) -> str:
    text, _ = redact(content)
    if text_units(text) <= FILE_SNAPSHOT_TOKEN_LIMIT:
        return text
    marker = "\n(content truncated)"
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if text_units(text[:mid] + marker) <= FILE_SNAPSHOT_TOKEN_LIMIT:
            low = mid
        else:
            high = mid - 1
    return text[:low].rstrip() + marker


def build_recovery_attachment(state: RecoveryState, tool_defs: list[dict[str, object]]) -> str:
    sections: list[str] = []
    files = state.recent_files(RECENT_FILE_LIMIT)
    if files:
        rendered = ["## 最近读取的文件"]
        for item in files:
            content = _snapshot_text(item.content)
            stamp = datetime.fromtimestamp(item.read_at, timezone.utc).astimezone().isoformat(timespec="seconds")
            rendered.append(f"### {item.path}（{stamp}）\n```text\n{content}\n```")
        sections.append("\n".join(rendered))
    if tool_defs:
        rendered = ["## 当前可用工具"]
        rendered.append('工具名称：' + '、'.join(str(tool['name']) for tool in tool_defs))
        rendered.append('参数与权限以本次请求的工具定义为准；此清单仅记录压缩时的能力，不授予访问权限。')
        sections.append("\n".join(rendered))
    from .summary_prompt import BOUNDARY_NOTICE

    sections.append(f"## 边界提示\n{BOUNDARY_NOTICE}")
    return "\n\n".join(sections)
