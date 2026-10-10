"""Stable spill-to-disk replacement for oversized tool results."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import hashlib
import re

from ..llm import Message
from .const import MESSAGE_RESULT_LIMIT, PREVIEW_BYTE_LIMIT, PREVIEW_LINE_LIMIT, SINGLE_RESULT_LIMIT
from .state import SessionRuntime


def _preview_head(content: str) -> str:
    lines = "\n".join(content.splitlines()[:PREVIEW_LINE_LIMIT])
    return lines.encode("utf-8")[:PREVIEW_BYTE_LIMIT].decode("utf-8", errors="ignore")


def _result_path(directory: Path, tool_use_id: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", tool_use_id).strip("._") or "tool-result"
    # A digest prevents collisions between IDs such as a/b and a_b.
    return directory / (name if name == tool_use_id else f"{name}-{hashlib.sha256(tool_use_id.encode()).hexdigest()[:12]}")


def _spill(content: str, tool_use_id: str, runtime: SessionRuntime) -> str | None:
    try:
        path = _result_path(runtime.tool_results_dir, tool_use_id)
        try:
            with path.open("xb") as handle:
                handle.write(content.encode("utf-8"))
        except FileExistsError:
            # A resumed process must not point a new preview at different bytes.
            if path.read_bytes() != content.encode("utf-8"):
                return None
        preview = _preview_head(content)
        return (
            f"<persisted-output>\n原始内容：{len(content.encode('utf-8'))} 字节。\n"
            f"完整内容已保存到：{path}\n\n预览（最多前 {PREVIEW_LINE_LIMIT} 行 / {PREVIEW_BYTE_LIMIT} 字节）：\n"
            f"{preview}\n\n如需完整内容，请使用 read_file 读取该路径。\n</persisted-output>"
        )
    except OSError:
        return None


def offload_and_snip(messages: list[Message], runtime: SessionRuntime) -> tuple[list[Message], int]:
    result = deepcopy(messages)
    ledger = runtime.replacements
    spilled = 0
    with ledger.lock:
        for message in result:
            if not message.tool_results:
                continue
            candidates: list[tuple[int, object]] = []
            total = 0
            for block in message.tool_results:
                if block.tool_use_id in ledger.seen_ids:
                    cached = ledger.replacements.get(block.tool_use_id)
                    if cached is not None:
                        block.content = cached
                    continue
                size = len(block.content.encode("utf-8"))
                total += size
                candidates.append((size, block))
            candidates.sort(key=lambda item: item[0], reverse=True)
            for size, block in candidates:
                if size <= SINGLE_RESULT_LIMIT and total <= MESSAGE_RESULT_LIMIT:
                    ledger.seen_ids.add(block.tool_use_id)
                    continue
                replacement = _spill(block.content, block.tool_use_id, runtime)
                if replacement is None:
                    continue
                block.content = replacement
                ledger.replacements[block.tool_use_id] = replacement
                ledger.seen_ids.add(block.tool_use_id)
                total -= size
                spilled += 1
    return result, spilled
