"""Recovery attachment included after compact summaries."""

from __future__ import annotations

from datetime import datetime, timezone
import json

from .const import CHARS_PER_TOKEN, FILE_SNAPSHOT_TOKEN_LIMIT, RECENT_FILE_LIMIT
from .state import RecoveryState


def build_recovery_attachment(state: RecoveryState, tool_defs: list[dict]) -> str:
    sections: list[str] = []
    files = state.recent_files(RECENT_FILE_LIMIT)
    if files:
        rendered = ["## 最近读取的文件"]
        char_limit = int(FILE_SNAPSHOT_TOKEN_LIMIT * CHARS_PER_TOKEN)
        for item in files:
            content = item.content
            if len(content) > char_limit:
                content = content[:char_limit].rstrip() + "\n(content truncated)"
            stamp = datetime.fromtimestamp(item.read_at, timezone.utc).astimezone().isoformat(timespec="seconds")
            rendered.append(f"### {item.path}（{stamp}）\n```text\n{content}\n```")
        sections.append("\n".join(rendered))
    if tool_defs:
        rendered = ["## 当前可用工具"]
        rendered.append(json.dumps(tool_defs, ensure_ascii=False, indent=2))
        sections.append("\n".join(rendered))
    from .summary_prompt import BOUNDARY_NOTICE

    sections.append(f"## 边界提示\n{BOUNDARY_NOTICE}")
    return "\n\n".join(sections)
