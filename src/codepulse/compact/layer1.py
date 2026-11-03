"""Stable spill-to-disk replacement for oversized tool results."""

from __future__ import annotations

from dataclasses import replace
from collections import Counter
from functools import lru_cache
from pathlib import Path
import hashlib
import json
import re

from ..llm import Message, ToolResultBlock
from .const import MESSAGE_RESULT_CHARS, PREVIEW_HEAD_CHARS, PREVIEW_TAIL_CHARS, PREVIEW_LINE_LIMIT, SINGLE_RESULT_CHARS
from .state import SessionRuntime


REPEAT_MIN_CHARS = 8_192
REPEAT_READ_TOOLS = frozenset({'read', 'search', 'find', 'web_fetch', 'browser_snapshot'})


def _result_digest(name: str, arguments: str, content: str) -> bytes:
    identity = json.dumps([name, arguments, content], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(identity.encode('utf-8')).digest()


_cached_digest = lru_cache(maxsize=64)(_result_digest)


def _repeat_references(messages: list[Message]) -> dict[str, str]:
    """Reference identical successful reads, retaining the first full evidence.

    Recompute from the current history so compaction cannot leave a dangling
    reference. New messages never change decisions for the earlier prefix.
    Writes, errors, images and ambiguous call IDs retain their original data.
    """
    calls = [call for message in messages for call in message.tool_uses]
    call_counts = Counter(call.tool_use_id for call in calls)
    result_counts = Counter(block.tool_use_id for message in messages for block in message.tool_results)
    by_id = {call.tool_use_id: call for call in calls}
    seen: dict[bytes, str] = {}
    references: dict[str, str] = {}
    for message in messages:
        for block in message.tool_results:
            call = by_id.get(block.tool_use_id)
            if (call is None or call.name not in REPEAT_READ_TOOLS or block.is_error or block.image is not None
                    or call_counts[block.tool_use_id] != 1 or result_counts[block.tool_use_id] != 1
                    or len(block.content) < REPEAT_MIN_CHARS):
                continue
            arguments = json.dumps(call.input, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            # Cache immutable values, never mutable message identities or IDs.
            # Bound both entry count and retained text; oversized reads bypass it.
            digest = _cached_digest if len(block.content) + len(arguments) <= 50_000 else _result_digest
            fingerprint = digest(call.name, arguments, block.content)
            previous = seen.setdefault(fingerprint, block.tool_use_id)
            if previous != block.tool_use_id:
                references[block.tool_use_id] = (
                    '[重复工具结果] 本次调用成功，内容与前面的工具调用 '
                    + json.dumps(previous, ensure_ascii=False)
                    + ' 完全相同。请参考前面的结果；若该结果已落盘，可读取其中的完整内容路径。'
                )
    return references


def deduplicate_results(messages: list[Message]) -> list[Message]:
    """Request-only projection; never persist references or summarize them.

    The first occurrence remains in the same payload. Compaction and recovery
    continue using the full offloaded history, so keeping a recent duplicate
    cannot lose its evidence when an earlier occurrence is summarized away.
    """
    references = _repeat_references(messages)
    if not references:
        return messages
    return [replace(message, tool_results=[
                replace(block, content=references[block.tool_use_id])
                if block.tool_use_id in references else block for block in message.tool_results])
            if any(block.tool_use_id in references for block in message.tool_results) else message
            for message in messages]


def _preview_head_tail(content: str) -> str:
    """Bound both ends of logs: the final status often follows the noisy body."""
    if len(content) <= PREVIEW_HEAD_CHARS + PREVIEW_TAIL_CHARS and len(content.splitlines()) <= PREVIEW_LINE_LIMIT:
        return content
    separator = '\n[…中间内容已省略，完整原文见归档…]\n'
    head = content[:PREVIEW_HEAD_CHARS]
    cut = head.rfind('\n')
    if cut > PREVIEW_HEAD_CHARS // 2:
        head = head[:cut]
    tail = content[-PREVIEW_TAIL_CHARS:]
    start = tail.find('\n')
    if 0 <= start < PREVIEW_TAIL_CHARS // 2:
        tail = tail[start + 1:]
    head_lines = PREVIEW_LINE_LIMIT * 4 // 5
    tail_lines = PREVIEW_LINE_LIMIT - head_lines - 1
    head = ''.join(head.splitlines(keepends=True)[:head_lines]).rstrip('\r\n')
    tail = ''.join(tail.splitlines(keepends=True)[-tail_lines:]).rstrip('\r\n')
    return head + separator + tail


def _result_path(directory: Path, tool_use_id: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", tool_use_id).strip("._") or "tool-result"
    # A digest prevents collisions between IDs such as a/b and a_b.
    return directory / (name if name == tool_use_id else f"{name}-{hashlib.sha256(tool_use_id.encode()).hexdigest()[:12]}")


def _spill(content: str, tool_use_id: str, runtime: SessionRuntime) -> str | None:
    try:
        path = _result_path(runtime.tool_results_dir, tool_use_id)
        if '<persisted-output>' in content and f'完整内容已保存到：{path}' in content.splitlines():
            return None
        try:
            with path.open("xb") as handle:
                handle.write(content.encode("utf-8"))
        except FileExistsError:
            # A resumed process must not point a new preview at different bytes.
            if path.read_bytes() != content.encode("utf-8"):
                return None
        preview = _preview_head_tail(content)
        return (
            f"<persisted-output>\n原始内容：{len(content)} 字符。\n"
            f"完整内容已保存到：{path}\n\n首尾预览（正文最多 {PREVIEW_LINE_LIMIT} 行，首 {PREVIEW_HEAD_CHARS} / 尾 {PREVIEW_TAIL_CHARS} 字符）：\n"
            f"{preview}\n\n如需完整内容，请使用 read 的 offset/limit 分段读取该路径。\n</persisted-output>"
        )
    except OSError:
        return None


def offload_and_snip(messages: list[Message], runtime: SessionRuntime) -> tuple[list[Message], int]:
    """Read-only projection: clone only messages/blocks whose content changes.

    Unchanged protocol items, signatures and images are shared, never mutated.
    A consumer that edits other fields must first copy them, as with messages().
    """
    result = list(messages)
    ledger = runtime.replacements
    spilled = 0
    with ledger.lock:
        for message_index, message in enumerate(messages):
            if not message.tool_results:
                continue
            blocks = list(message.tool_results)
            candidates: list[tuple[int, int, ToolResultBlock]] = []
            total = 0
            for block_index, block in enumerate(message.tool_results):
                if block.tool_use_id in ledger.seen_ids:
                    cached = ledger.replacements.get(block.tool_use_id)
                    if cached is not None and cached != block.content:
                        blocks[block_index] = replace(block, content=cached)
                    total += len(blocks[block_index].content)
                    continue
                size = len(block.content)
                total += size
                candidates.append((size, block_index, block))
            candidates.sort(key=lambda item: item[0], reverse=True)
            for size, block_index, block in candidates:
                if size <= SINGLE_RESULT_CHARS and total <= MESSAGE_RESULT_CHARS:
                    ledger.seen_ids.add(block.tool_use_id)
                    continue
                replacement = _spill(block.content, block.tool_use_id, runtime)
                if replacement is None:
                    continue
                blocks[block_index] = replace(block, content=replacement)
                ledger.replacements[block.tool_use_id] = replacement
                ledger.seen_ids.add(block.tool_use_id)
                total += len(replacement) - size
                spilled += 1
            if any(old is not new for old, new in zip(message.tool_results, blocks)):
                result[message_index] = replace(message, tool_results=blocks)
    return result, spilled
