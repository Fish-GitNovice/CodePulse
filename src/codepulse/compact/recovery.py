"""Recovery attachment included after compact summaries."""

from __future__ import annotations

from datetime import datetime, timezone

from .const import CHARS_PER_TOKEN, FILE_SNAPSHOT_TOKEN_LIMIT, RECENT_FILE_LIMIT
from .state import RecoveryState
from ..secret_guard import redact


def build_recovery_attachment(state: RecoveryState, tool_defs: list[dict[str, object]]) -> str:
    sections: list[str] = []
    files = state.recent_files(RECENT_FILE_LIMIT)
    if files:
        rendered = ["## 最近读取的文件"]
        char_limit = int(FILE_SNAPSHOT_TOKEN_LIMIT * CHARS_PER_TOKEN)
        for item in files:
            content, _ = redact(item.content)
            if len(content) > char_limit:
                content = content[:char_limit].rstrip() + "\n(content truncated)"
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
