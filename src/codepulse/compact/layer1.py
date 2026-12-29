"""Stable spill-to-disk replacement for oversized tool results."""

from __future__ import annotations

from dataclasses import replace
from collections import Counter
from functools import lru_cache
from pathlib import Path
import hashlib
import json
import re
from typing import Any, TYPE_CHECKING

from ..llm import Message, ToolResultBlock, ToolUseBlock
from ..mutations import atomic_write_bytes, win_long_path
from .const import MESSAGE_RESULT_CHARS, PREVIEW_HEAD_CHARS, PREVIEW_TAIL_CHARS, PREVIEW_LINE_LIMIT, SINGLE_RESULT_CHARS
from .state import ReplacementState, SessionRuntime

if TYPE_CHECKING:
    from ..conversation import Conversation


# Medium reads can recur in every subsequent model request. Keep short
# results verbatim and never replace a body with a larger reference.
REPEAT_MIN_CHARS = 1_024
REPEAT_READ_TOOLS = frozenset({'read', 'search', 'find', 'web_fetch', 'browser_snapshot'})
_SAFE_READ_ONLY_TOOLS = REPEAT_READ_TOOLS | frozenset({
    'read_image', 'read_document_image', 'validate_file',
    'git_status', 'git_diff', 'git_log', 'git_show', 'git_branches', 'git_remotes',
    'discover_tools',
})
_MIDDLE_ERROR_RE = re.compile(
    r'(?:Traceback\s*\(most recent call last\)|(?:^|\b)(?:[A-Z]\w*Error|Exception|FATAL|FAILED|FAIL|panic)\s*[:\]]|(?:^|\s)(?:CRITICAL|ERROR|FATAL)\s+\S|"is_error"\s*:\s*true)',
    re.I,
)
# 归档回读的护栏：读的是 tool-results/ 里已经落盘的那份，再归档一次就是"归档的归档"，
# 每轮都把上一份的预览再放大一次——长链任务里这条循环会自己把自己喂到窗口上限。
# 所以回读内容不再写新归档，只按固定窗口内联，并在重复到阈值后只回指针。
ARCHIVE_REREAD_CHARS = 8_000
ARCHIVE_REREAD_LIMIT = 3
ARCHIVE_READ_TOOLS = frozenset({'read', 'search'})
# 历史里的 write 正文：超过这个长度的写入成功后只留路径和长度，最近两次保持原样。
WRITE_ELIDE_MIN_CHARS = 1_200
WRITE_ELIDE_KEEP_RECENT = 2
# 历史里的 edit 大段 diff 参数：成功落盘后旧替换块不必每轮重复发送，最近 3 次保留原文。
EDIT_ELIDE_MIN_CHARS = 1_600
EDIT_ELIDE_KEEP_RECENT = 3
# 历史里的工具返回截图（read_image / terminal_screenshot 等）：
# 当前活跃轮次保留最多 8 张（方便同轮桌面+窄屏+多状态对照），更早轮次的旧版截图在请求投影中
# 剥离 base64（仅保留最近 2 张跨轮上下文与文本路径指针，永不删用户自带参考图 Message.images）。
TOOL_IMAGE_KEEP_RECENT = 2
CURRENT_TURN_IMAGE_KEEP = 8
# 双水位单向锁存阈值：低水位以下保持历史图片原样不破坏 prompt cache，
# 触发高水位或上下文压力时批量清理并把被省略的 tool_use_id 锁存进 ReplacementState。
IMAGE_ELIDE_TRIGGER_COUNT = 6
IMAGE_ELIDE_TRIGGER_BYTES = 12 * 1024 * 1024


def _is_targeted_archive_read(call: ToolUseBlock | None) -> bool:
    """带 offset/limit 的 read 或正则 search 属于定向读取，不能被整段重读限制误伤。"""
    if call is None:
        return False
    if call.name == 'search':
        return True
    if call.name == 'read' and isinstance(call.input, dict):
        return 'offset' in call.input or 'limit' in call.input
    return False


def _archive_target(call: ToolUseBlock | None, root: Path, project: Path) -> Path | None:
    """这段结果读的是不是会话自己的归档文件。"""
    if call is None or call.name not in ARCHIVE_READ_TOOLS:
        return None
    raw = (call.input or {}).get('path')
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = project / candidate
        candidate = candidate.resolve()
        candidate.relative_to(Path(root).resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    return candidate


def _persisted_archive_path(block: ToolResultBlock) -> Path | None:
    if block.archive_path:
        return Path(block.archive_path)
    if '<persisted-output>' not in block.content:
        return None
    for line in block.content.splitlines():
        if line.startswith('完整内容已保存到：'):
            raw = line.split('完整内容已保存到：', 1)[1].strip()
            return Path(raw) if raw else None
    return None


def _verify_archive_file(path: Path, expected_hash: str = '') -> bool:
    """校验归档文件真实存在、可读且内容哈希匹配。"""
    try:
        target = win_long_path(path)
        if not target.is_file():
            return False
        raw = target.read_bytes()
        if not raw:
            return False
        if expected_hash:
            return hashlib.sha256(raw).hexdigest() == expected_hash
        raw.decode('utf-8')
        return True
    except (OSError, UnicodeDecodeError):
        return False


def _archive_excerpt(
    content: str,
    path: Path,
    attempt: int,
    *,
    targeted: bool = False,
    limit_chars: int = ARCHIVE_REREAD_CHARS,
) -> str:
    cap = max(1_024, int(limit_chars or ARCHIVE_REREAD_CHARS))
    if targeted:
        window = content[:cap].rstrip()
        suffix = '' if len(content) <= cap else (
            f"\n[…单次定向读取返回过长，已截取前 {cap} 字符；共 {len(content):,} 字符。"
            f"请缩小 read 的 limit 分段继续查看 {path}。]")
        return (
            f"<persisted-output>\n本次定向读取归档 {path} 的片段，不再生成新的归档副本。\n"
            f"{window}{suffix}\n</persisted-output>"
        )
    if attempt >= ARCHIVE_REREAD_LIMIT:
        return (
            f"<persisted-output>\n这是对归档文件 {path} 的第 {attempt} 次读取，已停止回传正文。\n"
            "同一份归档反复整段读取不会得到新信息：请按需要的行号用 read 的 offset/limit 定向读取，"
            "或直接从片段里引用已确认的那几行。\n</persisted-output>"
        )
    window = content[:cap].rstrip()
    suffix = '' if len(content) <= cap else (
        f"\n[…本次只回传前 {cap} 字符；共 {len(content):,} 字符。"
        f"剩余部分用 read 的 offset/limit 按行定向读取，不要整段重读。]")
    return (
        f"<persisted-output>\n本次读取的是会话归档 {path} 的片段（第 {attempt} 次），"
        "不再生成新的归档副本。\n"
        f"{window}{suffix}\n</persisted-output>"
    )


def _result_digest(
    name: str,
    arguments: str,
    content_hash: str,
    env_key: str = '',
    data_version: str = '',
    mutation_epoch: tuple[int, int] = (0, 0),
) -> bytes:
    identity = json.dumps(
        [name, arguments, env_key, data_version, list(mutation_epoch), content_hash],
        ensure_ascii=False,
        separators=(',', ':'),
    )
    return hashlib.sha256(identity.encode('utf-8')).digest()


def _content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


_cached_content_hash = lru_cache(maxsize=64)(_content_sha256)
_large_cached_content_hash = lru_cache(maxsize=16)(_content_sha256)


def _norm_target_path(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ''
    return raw.strip().replace('\\', '/').lower()


def _repeat_references(messages: list[Message], *, runtime: SessionRuntime | None = None) -> dict[str, str]:
    """Reference identical successful reads, retaining the first full evidence.

    Recompute from the current history so compaction cannot leave a dangling
    reference. New messages never change decisions for the earlier prefix.
    Writes, errors, images and ambiguous call IDs retain their original data.
    When the first evidence was spilled to disk, verify the persisted archive
    is readable and valid before folding duplicates.
    """
    calls = [call for message in messages for call in message.tool_uses]
    call_counts = Counter(call.tool_use_id for call in calls)
    result_counts = Counter(block.tool_use_id for message in messages for block in message.tool_results)
    by_id = {call.tool_use_id: call for call in calls}
    seen: dict[bytes, tuple[str, ToolResultBlock]] = {}
    references: dict[str, str] = {}
    archived: dict[str, tuple[Path, str]] = {}
    sources: dict[str, str] = {}
    global_epoch = 0
    path_epochs: Counter[str] = Counter()
    default_env = str(runtime.root) if runtime is not None else ''
    for message in messages:
        for call in message.tool_uses:
            if call.name not in _SAFE_READ_ONLY_TOOLS and not call.name.startswith('git_'):
                inp = call.input if isinstance(call.input, dict) else {}
                target = _norm_target_path(inp.get('path') or inp.get('file_path'))
                if call.name in {'write', 'edit', 'apply_patch'} and target:
                    path_epochs[target] += 1
                else:
                    global_epoch += 1
            elif call.name.startswith('git_') and call.name not in _SAFE_READ_ONLY_TOOLS:
                global_epoch += 1
        for block in message.tool_results:
            result_call = by_id.get(block.tool_use_id)
            if (result_call is None or result_call.name not in REPEAT_READ_TOOLS or block.is_error or block.image is not None
                    or call_counts[block.tool_use_id] != 1 or result_counts[block.tool_use_id] != 1):
                continue
            if '<persisted-output>' in block.content and (
                '已停止回传正文' in block.content or '本次只回传前' in block.content
            ):
                continue
            if not block.raw_hash and len(block.content) < REPEAT_MIN_CHARS:
                continue
            if block.raw_hash:
                content_hash = block.raw_hash
            elif len(block.content) <= 50_000:
                content_hash = _cached_content_hash(block.content)
            elif len(block.content) <= 512_000:
                content_hash = _large_cached_content_hash(block.content)
            else:
                content_hash = _content_sha256(block.content)
            arguments = json.dumps(result_call.input, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            inp = result_call.input if isinstance(result_call.input, dict) else {}
            target = _norm_target_path(inp.get('path') or inp.get('file_path'))
            mutation_epoch = (global_epoch, path_epochs.get(target, 0) if target else 0)
            env_key = block.env_key or default_env
            fingerprint = _result_digest(
                result_call.name,
                arguments,
                content_hash,
                env_key=env_key,
                data_version=block.data_version,
                mutation_epoch=mutation_epoch,
            )
            previous_id, previous_block = seen.setdefault(fingerprint, (block.tool_use_id, block))
            if previous_id != block.tool_use_id:
                arch_path = _persisted_archive_path(previous_block)
                if arch_path is not None:
                    expected = previous_block.raw_hash
                    if not expected and runtime is not None:
                        expected = runtime.replacements.archive_hashes.get(str(arch_path), '')
                    archived[previous_id] = (arch_path, expected)
                    sources[block.tool_use_id] = previous_id
                reference = (
                    '[重复工具结果] 本次调用成功，内容与前面的工具调用 '
                    + json.dumps(previous_id, ensure_ascii=False)
                    + ' 完全相同。请参考前面的结果；若该结果已落盘，可读取其中的完整内容路径。'
                )
                # Character count bounds the original UTF-8 size from below,
                # avoiding a second encoding of potentially huge results.
                if len(reference.encode('utf-8')) < len(block.content):
                    references[block.tool_use_id] = reference
    # Decide the entire group against one verified source at the end of this
    # projection. Nothing survives into the next request, even for equal mtimes.
    if archived:
        invalid = {source for source, (path, expected) in archived.items()
                   if not _verify_archive_file(path, expected)}
        for tool_id, source in sources.items():
            if source in invalid:
                references.pop(tool_id, None)
    return references


def deduplicate_results(messages: list[Message], *, runtime: SessionRuntime | None = None) -> list[Message]:
    """Request-only projection; never persist references or summarize them.

    The first occurrence remains in the same payload. Compaction and recovery
    continue using the full offloaded history, so keeping a recent duplicate
    cannot lose its evidence when an earlier occurrence is summarized away.
    """
    references = _repeat_references(messages, runtime=runtime)
    if not references:
        return messages
    return [replace(message, tool_results=[
                replace(block, content=references[block.tool_use_id])
                if block.tool_use_id in references else block for block in message.tool_results])
            if any(block.tool_use_id in references for block in message.tool_results) else message
            for message in messages]


def _preview_head_tail(content: str) -> str:
    """Bound both ends of logs while reporting exact omitted line numbers for targeted reads."""
    total_lines = content.count('\n') + (1 if content and not content.endswith('\n') else 0)
    if len(content) <= PREVIEW_HEAD_CHARS + PREVIEW_TAIL_CHARS and total_lines <= PREVIEW_LINE_LIMIT:
        return content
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
    head_seq = head.splitlines(keepends=True)[:head_lines]
    tail_seq = tail.splitlines(keepends=True)[-tail_lines:]
    head = ''.join(head_seq).rstrip('\r\n')
    tail = ''.join(tail_seq).rstrip('\r\n')
    shown_head = len(head_seq)
    shown_tail = len(tail_seq)
    omitted_start = shown_head + 1
    omitted_end = total_lines - shown_tail
    if total_lines > 0 and omitted_start <= omitted_end:
        separator = (
            f'\n[…共 {total_lines:,} 行，已省略第 {omitted_start:,}–{omitted_end:,} 行；'
            f'完整原文见归档，可用 search 检索或 read(offset={omitted_start}, limit=...) 分段查看…]\n'
        )
    else:
        separator = '\n[…中间内容已省略，完整原文见归档…]\n'
    return head + separator + tail


def _result_path(directory: Path, tool_use_id: str) -> Path:
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", tool_use_id).strip("._") or "tool-result"
    # Bound the component and distinguish IDs on case-insensitive filesystems.
    reserved = re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", name.split(".")[0], re.I)
    if name != tool_use_id or len(name) > 120 or name != name.lower() or reserved:
        digest = hashlib.sha256(tool_use_id.encode()).hexdigest()[:16]
        name = f"~{name[:100]}-{digest}"
    return directory / name


def _existing_archive_digest(path: Path | None, root: Path | None, expected: str) -> str:
    if not path or not root:
        return ""
    try:
        if not path.resolve().is_relative_to(root.resolve()):
            return ""
        raw = win_long_path(path).read_bytes()
        if not raw:
            return ""
        digest = hashlib.sha256(raw).hexdigest()
        return digest if not expected or expected == digest else ""
    except (OSError, ValueError, RuntimeError):
        return ""


def _extract_middle_error_excerpt(content: str, preview: str) -> str:
    """从被省略的中间段落提取少量高信号关键错误行，避免关键报错被吞掉。"""
    if content == preview:
        return ''
    # Either the character cap or the line cap can remove a diagnostic.
    # Search the original lines and exclude those still visible in the preview.
    hits: list[str] = []
    seen_lines: set[str] = set()
    budget = 800
    used = 0
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line in seen_lines:
            continue
        match = _MIDDLE_ERROR_RE.search(line)
        if match and line not in preview:
            start = max(0, match.start() - 40)
            clipped = ('…' if start else '') + line[start:start + 200] + ('…' if len(line) > start + 200 else '')
            if used + len(clipped) + 1 > budget or len(hits) >= 6:
                break
            seen_lines.add(line)
            hits.append(clipped)
            used += len(clipped) + 1
    if not hits:
        return ''
    return '\n\n关键错误信息摘录：\n' + '\n'.join(hits)


def _spill(content: str, tool_use_id: str, runtime: SessionRuntime) -> tuple[str, str, str] | None:
    try:
        path = _result_path(runtime.tool_results_dir, tool_use_id)
        if '<persisted-output>' in content and f'完整内容已保存到：{path}' in content.splitlines():
            return None
        encoded = content.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        target = win_long_path(path)
        if target.exists() and target.read_bytes() != encoded:
            # A reused tool_use_id after compaction must spill to a distinct path
            # instead of returning None and leaving giant output un-truncated.
            path = _result_path(runtime.tool_results_dir, f"{tool_use_id}-{digest[:16]}")
            target = win_long_path(path)
            if target.exists() and target.read_bytes() != encoded:
                return None
        projection = 'archive_reused' if target.exists() else 'archive_preview'
        if projection == 'archive_preview' and not runtime.preview_only:
            atomic_write_bytes(path, encoded)
            projection = 'archive_created'
            verified = target.read_bytes()
            if hashlib.sha256(verified).hexdigest() != digest or verified != encoded:
                target.unlink(missing_ok=True)
                return None
        runtime.replacements.archive_hashes[str(path)] = digest
        preview = _preview_head_tail(content)
        middle_errors = _extract_middle_error_excerpt(content, preview)
        return (
            f"<persisted-output>\n原始内容：{len(content)} 字符。\n"
            f"完整内容已保存到：{path}\n\n首尾预览（正文最多 {PREVIEW_LINE_LIMIT} 行，首 {PREVIEW_HEAD_CHARS} / 尾 {PREVIEW_TAIL_CHARS} 字符）：\n"
            f"{preview}{middle_errors}\n\n如需完整内容，请使用 search 检索关键词或用 read 的 offset/limit 分段读取该路径。\n</persisted-output>",
            str(path), projection,
        )
    except OSError:
        # 归档写入失败（如磁盘满/权限受限）时不毒化 seen_ids，保留原文以便恢复后重试（BUG-04）。
        return None


def offload_and_snip(
    messages: list[Message],
    runtime: SessionRuntime,
    *,
    elide_mutations: bool = True,
    image_pressure: bool = False,
    single_limit: int | None = None,
    message_limit: int | None = None,
    input_budget: int | None = None,
    rescan_kept: bool = False,
) -> tuple[list[Message], int]:
    """Read-only projection: clone only messages/blocks whose content changes.

    The count is changed blocks, including inline excerpts and reused files.
    The replacement ledger separates those from newly created archives.
    Unchanged protocol items, signatures and images are shared, never mutated.
    A consumer that edits other fields must first copy them, as with messages().
    """
    from ..conversation import text_units

    # Keep the existing character caps for disk and UI stability. Also enforce
    # actual input headroom after reserving output, accounting for dense CJK/JSON.
    unit_cap = max(1, input_budget // 2) if input_budget is not None else None
    batch_cap = max(1, input_budget * 3 // 4) if input_budget is not None else None
    result = list(messages)
    ledger = runtime.replacements
    spilled = 0
    runtime_single = int(getattr(runtime, 'single_result_chars', SINGLE_RESULT_CHARS) or SINGLE_RESULT_CHARS)
    runtime_message = int(getattr(runtime, 'message_result_chars', MESSAGE_RESULT_CHARS) or MESSAGE_RESULT_CHARS)
    reread_limit = max(1_024, min(ARCHIVE_REREAD_CHARS, int(getattr(runtime, 'archive_reread_chars', ARCHIVE_REREAD_CHARS) or ARCHIVE_REREAD_CHARS)))
    single_limit = min(runtime_single, int(single_limit)) if single_limit and single_limit > 0 else runtime_single
    message_limit = min(runtime_message, int(message_limit)) if message_limit and message_limit > 0 else runtime_message
    try:
        archive_root: Path | None = runtime.tool_results_dir
    except OSError:
        # 落盘目录建不起来（只读盘、被占位文件挡住）时不影响主流程：
        # 回读识别退化成普通落盘，_spill 自己会放弃并保留原文。
        archive_root = None
    by_id = {call.tool_use_id: call for message in messages for call in message.tool_uses}
    archive_reads = ledger.archive_reads
    with ledger.lock:
        for message_index, message in enumerate(messages):
            if not message.tool_results:
                continue
            blocks = list(message.tool_results)
            candidates: list[tuple[int, int, ToolResultBlock]] = []
            measure = batch_cap is not None and sum(len(b.content) for b in blocks) > (unit_cap or 0)
            units = [text_units(b.content) for b in blocks] if measure else []
            total_units = sum(units)
            total = 0
            for block_index, block in enumerate(message.tool_results):
                if block.tool_use_id in ledger.seen_ids:
                    cached = ledger.replacements.get(block.tool_use_id)
                    if cached is not None and cached != block.content:
                        meta = ledger.replacement_meta.get(block.tool_use_id, ('', ''))
                        blocks[block_index] = replace(block, content=cached, raw_hash=meta[0], archive_path=meta[1])
                        if measure:
                            total_units += text_units(cached) - units[block_index]
                        total += len(blocks[block_index].content)
                        continue
                    if not rescan_kept or cached is not None:
                        total += len(blocks[block_index].content)
                        continue
                size = len(block.content)
                total += size
                candidates.append((size, block_index, block))
            candidates.sort(key=lambda item: item[0], reverse=True)
            for size, block_index, block in candidates:
                over_units = (measure and unit_cap is not None and batch_cap is not None
                              and (units[block_index] > unit_cap or total_units > batch_cap))
                # Below all three limits ordinary, targeted and full archive
                # reads take the same path. Avoid resolving both paths while
                # holding the ledger lock when that decision cannot change.
                if not over_units and size <= single_limit and total <= message_limit and size <= reread_limit:
                    ledger.seen_ids.add(block.tool_use_id)
                    continue
                call = by_id.get(block.tool_use_id)
                archive = _archive_target(call, archive_root, runtime.root) if archive_root else None
                spilled_path = ''
                projection = 'inline_excerpt'
                replacement: str | None = None
                if archive is not None:
                    if _is_targeted_archive_read(call):
                        # A bounded slice is already a targeted projection. Preserve
                        # its middle unless a real window or message budget binds.
                        target_limit = single_limit if reread_limit == ARCHIVE_REREAD_CHARS else min(single_limit, reread_limit)
                        if not over_units and size <= target_limit and total <= message_limit:
                            ledger.seen_ids.add(block.tool_use_id)
                            continue
                        # 定向读取超大窗口时仅做本次内联截断，不计入整段重读禁读计数。
                        replacement = _archive_excerpt(block.content, archive, 1, targeted=True, limit_chars=reread_limit)
                    elif size > reread_limit or over_units:
                        # 整段回读归档：内联截断，不再落新归档（否则每轮都会产生新文件和新预览）。
                        archive_reads[str(archive)] += 1
                        replacement = _archive_excerpt(block.content, archive, archive_reads[str(archive)], limit_chars=reread_limit)
                    else:
                        ledger.seen_ids.add(block.tool_use_id)
                        continue
                elif not over_units and size <= single_limit and total <= message_limit:
                    ledger.seen_ids.add(block.tool_use_id)
                    continue
                else:
                    existing_archive = Path(block.archive_path) if block.archive_path else None
                    digest = _existing_archive_digest(existing_archive, archive_root, block.raw_hash)
                    if digest:
                        preview = _preview_head_tail(block.content)
                        middle_errors = _extract_middle_error_excerpt(block.content, preview)
                        replacement = (
                            f"<persisted-output>\n原始内容：{len(block.content)} 字符（完整原文见已归档文件）。\n"
                            f"完整内容已保存到：{existing_archive}\n\n首尾预览（正文最多 {PREVIEW_LINE_LIMIT} 行，首 {PREVIEW_HEAD_CHARS} / 尾 {PREVIEW_TAIL_CHARS} 字符）：\n"
                            f"{preview}{middle_errors}\n\n如需完整内容，请使用 read 的 offset/limit 分段读取该路径。\n</persisted-output>"
                        )
                        projection = 'archive_reused'
                        spilled_path = str(existing_archive)
                        ledger.archive_hashes[spilled_path] = digest
                    else:
                        spilled_item = _spill(block.content, block.tool_use_id, runtime)
                        if spilled_item is not None:
                            replacement, spilled_path, projection = spilled_item
                if replacement is None:
                    continue
                if len(replacement) >= size:
                    ledger.seen_ids.add(block.tool_use_id)
                    continue
                raw_hash = ledger.archive_hashes.get(spilled_path, '') if spilled_path else ''
                blocks[block_index] = replace(block, content=replacement, raw_hash=raw_hash, archive_path=spilled_path)
                ledger.replacements[block.tool_use_id] = replacement
                if spilled_path:
                    ledger.replacement_meta[block.tool_use_id] = (raw_hash, spilled_path)
                ledger.seen_ids.add(block.tool_use_id)
                total += len(replacement) - size
                if measure:
                    total_units += text_units(replacement) - units[block_index]
                ledger.projection_counts[projection] += 1
                spilled += 1
            if any(old is not new for old, new in zip(message.tool_results, blocks)):
                result[message_index] = replace(message, tool_results=blocks)
        if elide_mutations:
            result = _elide_write_payloads(result, cache=ledger.elided_messages)
            result = _elide_edit_payloads(result, cache=ledger.elided_messages)
        result = _elide_stale_tool_images(result, ledger=ledger, pressure=image_pressure)
    return result, spilled


def meter_history(conversation: Conversation, runtime: SessionRuntime | None, *, threshold: int = 0) -> list[Message] | None:
    """Read-only estimate for clients. Never write archives or verify files on the UI thread."""
    if runtime is None or not conversation.history:
        return None
    ledger = runtime.replacements
    with ledger.lock:
        previews = dict(ledger.replacements)
        elide = ledger.mutations_elided
        latched_images = frozenset(ledger.elided_image_ids)
    if threshold and conversation.estimate_tokens() >= threshold // 2:
        elide = True
    single_limit = getattr(runtime, 'single_result_chars', SINGLE_RESULT_CHARS)
    message_limit = getattr(runtime, 'message_result_chars', MESSAGE_RESULT_CHARS)
    projected = conversation.messages()
    for idx, msg in enumerate(projected):
        if not msg.tool_results:
            continue
        blocks = list(msg.tool_results)
        total = sum(len(b.content) for b in blocks)
        for pos, block in sorted(enumerate(blocks), key=lambda pair: -len(pair[1].content)):
            preview = previews.get(block.tool_use_id)
            if preview is None and (len(block.content) > single_limit or total > message_limit):
                # A legacy archive may not have an in-memory replacement ledger.
                # Estimate the bounded text only, without marking a spill successful.
                preview = _preview_head_tail(block.content)
            if preview is not None and preview != block.content:
                blocks[pos] = replace(block, content=preview)
                total += len(preview) - len(block.content)
        if any(a is not b for a, b in zip(blocks, msg.tool_results)):
            projected[idx] = replace(msg, tool_results=blocks)
    if elide:
        projected = _elide_edit_payloads(_elide_write_payloads(projected))
    projected = _elide_stale_tool_images(projected, latched_ids=latched_images, pressure=elide)
    if all(a is b for a, b in zip(projected, conversation.history)):
        return None
    return projected


def _write_placeholder(call: ToolUseBlock, size: int) -> str:
    call_input = call.input if isinstance(call.input, dict) else {}
    path = call_input.get('path') or call_input.get('file_path') or ''
    return (f'[已写入 {size:,} 字符到 {path or "目标文件"}；正文已落盘，'
            '这里不再重发。需要核对原文时用 read/offset 读取该文件。]')


def _elide_write_payloads(
    messages: list[Message],
    *,
    cache: dict[tuple[int, str, tuple[tuple[str, str], ...]], tuple[Any, Any]] | None = None,
) -> list[Message]:
    """把历史里已经成功的 write 参数正文换成占位符。

    ``write`` 的 tool_use 参数里带着整份文件内容，成功落盘后这段内容会在之后
    每一次请求里被重发一次——长链任务里它是历史膨胀的主要来源（改一次文件就
    多几千 token，而且永不消失）。文件在磁盘上，需要时 read 就有，所以这里只
    保留路径和长度。最近 WRITE_ELIDE_KEEP_RECENT 次写入保持原样：模型往往还要
    拿刚写的版本做增量修改。
    """
    results = {block.tool_use_id: block for message in messages for block in message.tool_results}
    targets: list[tuple[int, int, int]] = []
    for message_index, message in enumerate(messages):
        for call_index, call in enumerate(message.tool_uses):
            if call.name != 'write':
                continue
            tool_result = results.get(call.tool_use_id)
            if tool_result is None or tool_result.is_error:
                continue
            if not isinstance(call.input, dict):
                continue
            content = call.input.get('content')
            if not isinstance(content, str) or len(content) <= WRITE_ELIDE_MIN_CHARS:
                continue
            targets.append((message_index, call_index, len(content)))
    if len(targets) <= WRITE_ELIDE_KEEP_RECENT:
        return messages
    keep = set(range(len(targets) - WRITE_ELIDE_KEEP_RECENT, len(targets)))
    edits: dict[int, dict[int, str]] = {}
    for position, (message_index, call_index, size) in enumerate(targets):
        if position in keep:
            continue
        edits.setdefault(message_index, {})[call_index] = _write_placeholder(
            messages[message_index].tool_uses[call_index], size)
    if not edits:
        return messages
    result = list(messages)
    for message_index, replacements in edits.items():
        message = messages[message_index]
        cache_key = (
            id(message),
            'write',
            tuple((message.tool_uses[ci].tool_use_id, ph) for ci, ph in sorted(replacements.items())),
        )
        cached_pair = cache.get(cache_key) if cache is not None else None
        if cached_pair is not None and cached_pair[0] is message:
            result[message_index] = cached_pair[1]
            continue
        calls = [_with_elided_input(call, replacements[call_index]) if call_index in replacements else call
                 for call_index, call in enumerate(message.tool_uses)]
        items = [_with_elided_item(item, message.tool_uses, replacements) for item in message.response_items]
        elided_msg = replace(message, tool_uses=calls, response_items=items)
        if cache is not None:
            if len(cache) >= 512:
                cache.pop(next(iter(cache)))
            cache[cache_key] = (message, elided_msg)
        result[message_index] = elided_msg
    return result


def _with_elided_input(call: ToolUseBlock, placeholder: str) -> ToolUseBlock:
    # raw_arguments 优先于 input 被序列化；不清空它，占位符根本不会生效。
    base = call.input if isinstance(call.input, dict) else {}
    return replace(call, input={**base, 'content': placeholder}, raw_arguments=None)


def _with_elided_item(item: dict[str, Any], calls: list[ToolUseBlock], replacements: dict[int, str]) -> dict[str, Any]:
    """OpenAI Responses 协议直接回放 response_items，参数也要同步替换。"""
    if not isinstance(item, dict) or item.get('type') != 'function_call':
        return item
    for call_index, call in enumerate(calls):
        if call_index in replacements and item.get('call_id') == call.tool_use_id:
            base = call.input if isinstance(call.input, dict) else {}
            return {**item, 'arguments': json.dumps(
                {**base, 'content': replacements[call_index]}, ensure_ascii=False)}
    return item


def _edit_placeholder(label: str, size: int, path: str) -> str:
    return f'[已应用的 edit {label}，共 {size:,} 字符（{path or "目标文件"}）；完整内容已在磁盘上，这里不再重发。]'


def _elide_edit_payloads(
    messages: list[Message],
    *,
    cache: dict[tuple[int, str, tuple[tuple[str, str], ...]], tuple[Any, Any]] | None = None,
) -> list[Message]:
    """把历史里较早的大段成功 edit 参数（old_string/new_string 或 edits）换成紧凑占位符。"""
    results = {block.tool_use_id: block for message in messages for block in message.tool_results}
    targets: list[tuple[int, int, str, int, int, bool]] = []
    for message_index, message in enumerate(messages):
        for call_index, call in enumerate(message.tool_uses):
            if call.name != 'edit':
                continue
            tool_result = results.get(call.tool_use_id)
            if tool_result is None or tool_result.is_error or not isinstance(call.input, dict):
                continue
            path = str(call.input.get('path') or call.input.get('file_path') or '')
            batch = call.input.get('edits')
            if isinstance(batch, list) and batch:
                valid = [item for item in batch if isinstance(item, dict)]
                old_len = sum(len(item['old_string']) for item in valid if isinstance(item.get('old_string'), str))
                new_len = sum(len(item['new_string']) for item in valid if isinstance(item.get('new_string'), str))
                is_batch = True
            else:
                old_s = call.input.get('old_string')
                new_s = call.input.get('new_string')
                if not isinstance(old_s, str) or not isinstance(new_s, str):
                    continue
                old_len, new_len = len(old_s), len(new_s)
                is_batch = False
            if old_len + new_len <= EDIT_ELIDE_MIN_CHARS:
                continue
            targets.append((message_index, call_index, path, old_len, new_len, is_batch))
    if len(targets) <= EDIT_ELIDE_KEEP_RECENT:
        return messages
    keep = set(range(len(targets) - EDIT_ELIDE_KEEP_RECENT, len(targets)))
    edits: dict[int, dict[int, dict[str, Any]]] = {}
    for position, (message_index, call_index, path, old_len, new_len, is_batch) in enumerate(targets):
        if position in keep:
            continue
        if is_batch:
            edits.setdefault(message_index, {})[call_index] = {
                'edits': [{
                    'old_string': _edit_placeholder('old_string', old_len, path),
                    'new_string': _edit_placeholder('new_string', new_len, path),
                }],
            }
        else:
            edits.setdefault(message_index, {})[call_index] = {
                'old_string': _edit_placeholder('old_string', old_len, path),
                'new_string': _edit_placeholder('new_string', new_len, path),
            }
    if not edits:
        return messages
    result = list(messages)
    for message_index, replacements in edits.items():
        message = messages[message_index]
        cache_key = (
            id(message),
            'edit',
            tuple(
                (message.tool_uses[ci].tool_use_id, json.dumps(rep, sort_keys=True, ensure_ascii=False))
                for ci, rep in sorted(replacements.items())
            ),
        )
        cached_pair = cache.get(cache_key) if cache is not None else None
        if cached_pair is not None and cached_pair[0] is message:
            result[message_index] = cached_pair[1]
            continue
        calls = [
            replace(call, input={**(call.input if isinstance(call.input, dict) else {}), **replacements[call_index]}, raw_arguments=None)
            if call_index in replacements else call
            for call_index, call in enumerate(message.tool_uses)
        ]
        items = []
        for item in message.response_items:
            if isinstance(item, dict) and item.get('type') == 'function_call':
                replaced_item = item
                for call_index, call in enumerate(message.tool_uses):
                    if call_index in replacements and item.get('call_id') == call.tool_use_id:
                        base = call.input if isinstance(call.input, dict) else {}
                        replaced_item = {**item, 'arguments': json.dumps({**base, **replacements[call_index]}, ensure_ascii=False)}
                        break
                items.append(replaced_item)
            else:
                items.append(item)
        elided_msg = replace(message, tool_uses=calls, response_items=items)
        if cache is not None:
            if len(cache) >= 512:
                cache.pop(next(iter(cache)))
            cache[cache_key] = (message, elided_msg)
        result[message_index] = elided_msg
    return result


_REF_IMAGE_PATH = re.compile(r'(?:^|[\\/._-])(?:ref|reference|orig|original|target|mockup)(?:$|[\\/._-])', re.I)
_REF_IMAGE_PIN_MAX = 2


def _elide_stale_tool_images(
    messages: list[Message],
    *,
    ledger: ReplacementState | None = None,
    latched_ids: frozenset[str] = frozenset(),
    pressure: bool = False,
) -> list[Message]:
    """在请求投影中按双水位单向锁存策略剥离较早轮次的工具返回图片像素。

    - 已锁存进 ``ledger.elided_image_ids`` 的旧截图永远保持已省略状态（单向锁存，不来回抖动）；
    - 低压力且未越过高水位（总活图 <= IMAGE_ELIDE_TRIGGER_COUNT、总 base64 字节 <= IMAGE_ELIDE_TRIGGER_BYTES、
      当前轮 <= CURRENT_TURN_IMAGE_KEEP 且历史轮 <= TOOL_IMAGE_KEEP_RECENT）时，
      不新改写任何历史消息，以保持 KV prompt cache 稳定命中；
    - 越过高水位或处于上下文压力态时，批量清理旧截图（保留当前轮最多 CURRENT_TURN_IMAGE_KEEP 张、
      钉住最多 2 张参考图、并保留最近 1 张上一轮对比图），同时把新省略的 ``tool_use_id`` 写回锁存集合；
    - 用户直接附带的参考图（Message.images）始终保留；已存储的 conv.history 永不被修改。
    """
    last_user_index = -1
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if msg.role == 'user' and not msg.tool_results and not getattr(msg, 'team_notification', False):
            last_user_index = idx
            break
    by_id = {call.tool_use_id: call for message in messages for call in message.tool_uses}
    existing_latched: set[str] | frozenset[str] = (
        ledger.elided_image_ids if ledger is not None else latched_ids
    )
    drop: set[tuple[int, int]] = set()
    current_locs: list[tuple[int, int]] = []
    earlier_locs: list[tuple[int, int]] = []
    pinned_refs: list[tuple[int, int]] = []
    live_bytes = 0
    for message_index, message in enumerate(messages):
        for block_index, block in enumerate(message.tool_results):
            if block.image is not None and not block.is_error:
                loc = (message_index, block_index)
                if block.tool_use_id and block.tool_use_id in existing_latched:
                    drop.add(loc)
                    continue
                live_bytes += len(block.image.data)
                if message_index > last_user_index:
                    current_locs.append(loc)
                    call = by_id.get(block.tool_use_id)
                    path = str((call.input or {}).get('path', '') if (call and isinstance(call.input, dict)) else '')
                    if path and _REF_IMAGE_PATH.search(path):
                        pinned_refs.append(loc)
                else:
                    earlier_locs.append(loc)
    live_count = len(current_locs) + len(earlier_locs)
    trigger = (
        pressure
        or live_count > IMAGE_ELIDE_TRIGGER_COUNT
        or live_bytes > IMAGE_ELIDE_TRIGGER_BYTES
        or len(current_locs) > CURRENT_TURN_IMAGE_KEEP
        or len(earlier_locs) > TOOL_IMAGE_KEEP_RECENT
    )
    newly_dropped: set[tuple[int, int]] = set()
    if trigger:
        if len(current_locs) > CURRENT_TURN_IMAGE_KEEP:
            keep_set = set(pinned_refs[-_REF_IMAGE_PIN_MAX:])
            for loc in reversed(current_locs):
                if len(keep_set) >= CURRENT_TURN_IMAGE_KEEP:
                    break
                keep_set.add(loc)
            newly_dropped.update(loc for loc in current_locs if loc not in keep_set)
        # 保留最近 1 张上一轮截图用于相邻轮“改前/改后”直观对照（当前轮图不多于 4 张时），
        # 更早轮次的历史截图在触发水位后批量剥离 base64 改留路径指针并单向锁存。
        earlier_keep = 1 if (earlier_locs and len(current_locs) <= 4) else max(0, TOOL_IMAGE_KEEP_RECENT - len(current_locs))
        if not current_locs:
            earlier_keep = TOOL_IMAGE_KEEP_RECENT
        if len(earlier_locs) > earlier_keep:
            newly_dropped.update(earlier_locs[:len(earlier_locs) - earlier_keep])
        drop.update(newly_dropped)
        if ledger is not None and newly_dropped:
            for mi, bi in newly_dropped:
                tid = messages[mi].tool_results[bi].tool_use_id
                if tid:
                    ledger.elided_image_ids.add(tid)
            ledger.image_elide_watermark = max(ledger.image_elide_watermark, last_user_index + 1)
    if not drop:
        return messages
    result = list(messages)
    for message_index, message in enumerate(messages):
        if not any((message_index, bi) in drop for bi in range(len(message.tool_results))):
            continue
        blocks = list(message.tool_results)
        for block_index, block in enumerate(blocks):
            if (message_index, block_index) not in drop:
                continue
            call = by_id.get(block.tool_use_id)
            path = (call.input or {}).get('path', '') if (call and isinstance(call.input, dict)) else ''
            note = (f'\n[较早工具截图像素已省略以节省上下文；原文件位于 {path}，如需对照可重新调用 read_image。]'
                    if path else '\n[较早工具截图像素已省略以节省上下文；如需对照可重新读取原文件。]')
            content = block.content if note.strip() in block.content else (block.content + note)
            blocks[block_index] = replace(block, content=content, image=None)
        result[message_index] = replace(message, tool_results=blocks)
    return result
