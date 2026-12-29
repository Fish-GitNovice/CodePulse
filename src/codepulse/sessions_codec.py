"""JSONL archive codec, replay state machine, metadata, and sidecar stats."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO, TypeVar, cast

from . import session_cache
from .conversation import Conversation
from .llm import ImageBlock, Message, ThinkingBlock, ToolResultBlock, ToolUseBlock
from .mutations import atomic_write, file_lock, win_long_path
from .secret_guard import redact

_LOG = logging.getLogger(__name__)
_T = TypeVar("_T")


def _sessions_symbol(name: str, fallback: _T) -> _T:
    """Resolve monkeypatched attributes from :mod:`codepulse.sessions` when loaded."""
    mod = sys.modules.get("codepulse.sessions")
    if mod is not None and name in mod.__dict__:
        return cast(_T, mod.__dict__[name])
    return fallback


TITLE_MAX_CHARS = 80

PREVIEW_MAX_CHARS = 320

PLACEHOLDER_TITLES = frozenset({"未命名会话", "新任务", "新会话"})

@dataclass
class SessionMeta:
    """列表页展示用的会话摘要（不含消息体）。"""

    session_id: str
    title: str
    updated_at: float
    message_count: int
    model: str
    provider: str
    size_bytes: int = 0
    explicitly_created: bool = False
    # Latest assistant prose, kept short for the sidebar's hover preview.
    preview: str = ""
    needs_recovery: bool = False

def _preview_text(content: str) -> str:
    """Flatten assistant markdown into a quiet one-paragraph card preview."""
    text = redact(content or "")[0]
    text = re.sub(r"(?ms)^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[ \t]*$|\Z)", " ", text)
    text = re.sub(r"```.*?```|~~~.*?~~~", " ", text, flags=re.S)
    code_spans: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        code_spans.append(match.group(2))
        return f"\ue010{len(code_spans) - 1}\ue011"

    text = re.sub(r"(`+)([^`\n]+?)\1", _stash_code, text)
    text = re.sub(r"!\[[^\]]*\]\((?:[^()\\]|\\.|(?:\([^()]*\)))*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\((?:[^()\\]|\\.|(?:\([^()]*\)))*\)", r"\1", text)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|>+[ \t]?)", "", text)
    text = re.sub(r"\*{1,3}|~~", "", text)
    text = re.sub(r"(?<![A-Za-z0-9])__(.+?)__(?![A-Za-z0-9])", r"\1", text)
    text = re.sub(r"(?<![A-Za-z0-9])_([^_\s][^_]*?)_(?![A-Za-z0-9])", r"\1", text)
    if code_spans:
        text = re.sub(
            r"\ue010(\d+)\ue011",
            lambda m: code_spans[int(m.group(1))] if int(m.group(1)) < len(code_spans) else m.group(0),
            text,
        )
    text = " ".join(text.split())
    if len(text) > PREVIEW_MAX_CHARS:
        text = text[:PREVIEW_MAX_CHARS].rstrip() + "…"
    return text

def _last_assistant_preview(messages: list[Message]) -> str:
    for message in reversed(messages):
        if message.role == "assistant" and message.content.strip():
            return _preview_text(message.content)
    return ""

@lru_cache(maxsize=1024)
def _read_title_override_cached(path_str: str, fingerprint: tuple[int, int, int]) -> str | None:
    try:
        title = json.loads(win_long_path(path_str).read_text(encoding="utf-8")).get("title")
    except (OSError, UnicodeError, ValueError, AttributeError):
        return None
    return title if isinstance(title, str) and title.strip() else None

def _read_title_override(path: Path) -> str | None:
    if win_long_path(path).is_symlink():
        return None
    fp = _stat_fingerprint(path)
    if fp is None:
        return None
    return _read_title_override_cached(str(path), fp)

def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """metadata 落盘走共享原子写（随机临时名 + fsync + 共享冲突重试）。"""
    # atomic_write imported at module level

    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=1))

def _valid_message(record: dict[str, Any]) -> Message:
    record = dict(record)
    if record.get("role") == "tool":
        record["role"] = "user"
        if "tool_results" not in record and record.get("tool_use_id"):
            record["tool_results"] = [{"tool_use_id": record["tool_use_id"], "content": record.get("content", ""), "is_error": record.get("is_error", False)}]
        record["content"] = ""
    message = _message_from_dict(record)
    if message.role not in {"user", "assistant"} or not isinstance(message.content, str):
        raise ValueError("invalid message")
    if not (message.content.strip() or message.attachment_context or message.images
            or message.tool_uses or message.tool_results or message.thinking_blocks
            or message.response_items or message.turn_status == 'needs_input'):
        raise ValueError("empty message")
    return message

def rebuild_from_session(messages: list[Message]) -> list[Message]:
    """Retain only complete tool chains, dropping orphaned results and incomplete tails."""
    result: list[Message] = []
    pending: set[str] = set()
    last_valid = 0
    for message in messages:
        if message.tool_results:
            ids = {r.tool_use_id for r in message.tool_results}
            if not ids <= pending:
                continue
            pending -= ids
        elif pending:
            break
        if message.tool_uses:
            use_ids = [u.tool_use_id for u in message.tool_uses]
            if not all(use_ids) or len(use_ids) != len(set(use_ids)):
                break
            pending.update(use_ids)
        result.append(message)
        if not pending:
            last_valid = len(result)
    return result[:last_valid]

_DEFERRED_CACHE_LOCAL = threading.local()

@contextmanager
def defer_cache_writes(pending: list[Any] | None = None) -> Iterator[list[Any]]:
    """Collect replay cache writes on this thread instead of blocking archive load."""
    prev_defer = getattr(_DEFERRED_CACHE_LOCAL, "defer", False)
    prev_pending = getattr(_DEFERRED_CACHE_LOCAL, "pending", None)
    target: list[Any] = [] if pending is None else pending
    _DEFERRED_CACHE_LOCAL.defer = True
    _DEFERRED_CACHE_LOCAL.pending = target
    try:
        yield target
    finally:
        _DEFERRED_CACHE_LOCAL.defer = prev_defer
        _DEFERRED_CACHE_LOCAL.pending = prev_pending

def flush_deferred_cache_writes(pending: list[Any]) -> None:
    """Persist replay cache entries collected under `defer_cache_writes`."""
    for store, session_id, path, replay, before in pending:
        try:
            if before is None or session_cache.fingerprint(path) != before:
                continue  # Never publish an old view against a newer archive.
            _store_replay(store, session_id, path, replay, before)
        except OSError:
            _LOG.debug("延后写入会话缓存失败", exc_info=True)

def _remember_loaded_meta(
    path: Path,
    session_id: str,
    archive_fp: tuple[int, int, int] | None,
    meta: SessionMeta,
) -> None:
    if archive_fp is None:
        return
    meta_fp = _stat_fingerprint(path.with_name("metadata.json"))
    cache_key = str(session_cache.cache_root() or "")
    key = (str(path), session_id)
    with _META_MEMO_LOCK:
        if len(_LOADED_META_CACHE) >= 256:
            _LOADED_META_CACHE.pop(next(iter(_LOADED_META_CACHE)))
        _LOADED_META_CACHE[key] = ((cache_key, archive_fp, meta_fp), meta)

def _recall_loaded_meta(path: Path, session_id: str, fingerprint: tuple[Any, ...]) -> SessionMeta | None:
    archive_fp = fingerprint[0] if isinstance(fingerprint, tuple) and fingerprint and isinstance(fingerprint[0], tuple) else fingerprint
    meta_fp = fingerprint[1] if isinstance(fingerprint, tuple) and len(fingerprint) >= 2 and isinstance(fingerprint[0], tuple) else _stat_fingerprint(path.with_name("metadata.json"))
    cache_key = str(session_cache.cache_root() or "")
    key = (str(path), session_id)
    with _META_MEMO_LOCK:
        entry = _LOADED_META_CACHE.get(key)
    if entry is None or entry[0] != (cache_key, archive_fp, meta_fp):
        return None
    meta = entry[1]
    return SessionMeta(
        meta.session_id,
        meta.title,
        meta.updated_at,
        meta.message_count,
        meta.model,
        meta.provider,
        meta.size_bytes,
        meta.explicitly_created,
        meta.preview,
        meta.needs_recovery,
    )

_CACHE_REWRITE_BYTES = 1024 * 1024

def _store_root(path: Path) -> str | None:
    """档案所属的会话存储根（已含客户端作用域），找不到就不缓存。

    路径形状是 <root>/.codepulse/sessions[/<client>]/<id>/conversation.jsonl，
    所以存储根要么是档案的上两级、要么是上三级。缓存键取这个目录而不是工程根：
    两个客户端在同一项目下各有存储根，缓存因此不会互相命中。
    """
    store = path.parent.parent
    if store.name == "sessions" and store.parent.name == ".codepulse":
        return str(store)
    if store.parent.name == "sessions" and store.parent.parent.name == ".codepulse":
        return str(store)
    return None

def _cached_replay(store: str, session_id: str, name: str, path: Path) -> tuple["_ArchiveReplay", bool] | None:
    hit = session_cache.read(store, session_id, name, path)
    if hit is None and name == session_cache.STATE:
        hit = session_cache.read(store, session_id, session_cache.STATE_COMPACT, path)
    if hit is None:
        return None
    try:
        replay = _ArchiveReplay.from_cache(hit.payload, keep_messages=(name == session_cache.STATE))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    replay.offset = hit.offset
    return replay, hit.exact

_MAX_STATE_CACHE_BYTES = 2 * 1024 * 1024

_MAX_COMPACT_STATE_CACHE_BYTES = 16 * 1024 * 1024

_META_MEMO_LOCK = threading.Lock()

_LOADED_META_CACHE: dict[tuple[str, str], tuple[tuple[str, tuple[int, int, int], tuple[int, int, int] | None], SessionMeta]] = {}

def _replay_state_exceeds_cache_limit(
    replay: "_ArchiveReplay",
    limit: int | None = None,
) -> bool:
    if limit is None:
        limit = _sessions_symbol('_MAX_STATE_CACHE_BYTES', _MAX_STATE_CACHE_BYTES)
    total = 0
    for seq in (replay.messages, replay.result_tail):
        for m in seq:
            total += len(m.content) + len(m.attachment_context or "") + 160
            for tu in m.tool_uses:
                raw_len = len(tu.raw_arguments) if tu.raw_arguments else 0
                if raw_len:
                    total += raw_len * 2
                elif isinstance(tu.input, dict):
                    total += sum(len(v) for v in tu.input.values() if isinstance(v, str)) * 2
                elif isinstance(tu.input, str):
                    total += len(tu.input) * 2
                total += 120
            for tr in m.tool_results:
                total += len(tr.content) + (len(tr.image.data) if tr.image and tr.image.data else 0) + 80
            for im in m.images:
                total += len(im.data) + 80
            for tb in m.thinking_blocks:
                total += len(tb.thinking) + len(tb.signature or "") + 40
            if m.response_items:
                total += len(m.response_items) * 256
            if total > limit:
                return True
    return False

def _compact_state_exceeds_budget(replay: "_ArchiveReplay", compact_limit: int) -> bool:
    """Fast pre-check so incompressible image-heavy sessions do not burn seconds in zlib only to be discarded."""
    incompressible = 0
    for seq in (replay.messages, replay.result_tail):
        for m in seq:
            for im in m.images:
                if im.data:
                    incompressible += len(im.data)
            for tr in m.tool_results:
                if tr.image and tr.image.data:
                    incompressible += len(tr.image.data)
            # Base64 PNG/JPEG shrinks at most ~4:3 under zlib; beyond budget it can never fit compact_limit.
            if incompressible * 3 // 4 >= compact_limit:
                return True
    return False

def _store_replay(store: str, session_id: str, path: Path, replay: "_ArchiveReplay",
                  fingerprint_before: Any = None) -> None:
    position = session_cache.position(path, replay.offset, fingerprint_before=fingerprint_before)
    if position is None:
        return
    if replay.keep_messages:
        compact_limit = _sessions_symbol('_MAX_COMPACT_STATE_CACHE_BYTES', _MAX_COMPACT_STATE_CACHE_BYTES)
        if not _replay_state_exceeds_cache_limit(replay):
            session_cache.write(store, session_id, session_cache.STATE,
                                replay.cache_payload(position, with_messages=True), position)
        elif _sessions_symbol('_MAX_STATE_CACHE_BYTES', _MAX_STATE_CACHE_BYTES) >= 4096 and not _compact_state_exceeds_budget(replay, compact_limit):
            session_cache.write(store, session_id, session_cache.STATE_COMPACT,
                                replay.cache_payload(position, with_messages=True), position,
                                max_bytes=compact_limit)
    session_cache.write(store, session_id, session_cache.META,
                        replay.cache_payload(position, with_messages=False), position)

_REPLACE_MARKERS = (b'"compact"', b'"compact_boundary"', b'"snapshot"')

_REVERSE_SCAN_CHUNK = 512 * 1024

def _read_line_from(handle: BinaryIO, pos: int) -> tuple[int, bytes]:
    """Return ``(line_start, line_bytes)`` for the JSONL line containing ``pos``."""
    chunk_start = pos
    while chunk_start > 0:
        read_start = max(0, chunk_start - _REVERSE_SCAN_CHUNK)
        handle.seek(read_start)
        piece = handle.read(chunk_start - read_start)
        rel = piece.rfind(b"\n")
        if rel != -1:
            line_start = read_start + rel + 1
            break
        chunk_start = read_start
    else:
        line_start = 0
    handle.seek(line_start)
    return line_start, handle.readline()

def _find_last_replace_pos(handle: BinaryIO, size: int, min_pos: int) -> int:
    """Scan backwards from EOF in buffered chunks for the final replace boundary."""
    end = size
    tail_overlap = 64
    while end > min_pos:
        start = max(min_pos, end - _REVERSE_SCAN_CHUNK)
        read_end = min(size, end + tail_overlap)
        handle.seek(start)
        block = handle.read(read_end - start)
        search_limit = len(block)
        next_end = start
        while search_limit > 0:
            best_rel = -1
            for marker in _REPLACE_MARKERS:
                idx = block.rfind(marker, 0, search_limit)
                if idx > best_rel:
                    best_rel = idx
            if best_rel == -1:
                break
            nl_before = block.rfind(b"\n", 0, best_rel)
            if nl_before != -1:
                line_start = start + nl_before + 1
                handle.seek(line_start)
                raw = handle.readline()
            elif start > 0:
                line_start, raw = _read_line_from(handle, start + best_rel)
            else:
                line_start = 0
                handle.seek(0)
                raw = handle.readline()
            if line_start >= min_pos:
                try:
                    rec = json.loads(raw.decode("utf-8", errors="replace"))
                    if isinstance(rec, dict) and rec.get("type") in {"compact", "compact_boundary", "snapshot"}:
                        return line_start
                except (ValueError, TypeError):
                    _LOG.debug("反向扫描替换标记时忽略损坏 JSONL 行", exc_info=True)
            if nl_before <= 0:
                next_end = min(next_end, line_start) if line_start > min_pos else min_pos
                break
            search_limit = nl_before
        end = next_end
    return -1

class _ArchiveReplay:
    """把一份 JSONL 档案流式回放成可缓存、可续读的状态。

    `_load_jsonl`（完整列表）与 `_scan_jsonl_meta`（只算摘要）各自有一份逐行循环，
    口径必须一字不差：列表条数 = 恢复后条数，标题口径相同。这里把口径收成一份，
    `messages`/`result_tail`/`pending` 与 `rebuild_from_session` 的状态机完全对应
    （`messages == result[:last_valid]`），`keep_messages=False` 只记数不存消息。

    状态可以整体存进磁盘缓存（`cache_payload`），下次只回放「偏移之后」的尾部
    （`feed_file`）。追加式档案只在尾部增长，续读与整档回放的等价性正是由此而来。
    """

    def __init__(self, *, keep_messages: bool = True) -> None:
        self.keep_messages = keep_messages
        self._reset()

    def _reset(self) -> None:
        self.messages: list[Message] = []
        self.result_tail: list[Message] = []
        self.count = 0
        self.last_valid = 0
        self.pending: set[str] = set()
        self.stopped = False
        self.saved_title: str | None = None
        self.fallback_title: str | None = None
        self.active_title: str | None = None
        self._preview = ""
        self._preview_content: str | None = None
        self.pending_preview: str | None = None
        self.original_seen = False
        self.updated = 0.0
        self.model = ""
        self.provider = ""
        self.explicitly_created = False
        self.offset = 0
        self.last_replace_pos: int | None = None
        self._known_replace_pos: int | None = None
        self._known_replace_upto: int = 0
        self.unit_entries: list[tuple[int, tuple[int, int, int, int]]] | None = None
        self.unit_source: Conversation | None = None

    def feed_file(self, path: Path, offset: int = 0) -> int:
        """二进制逐行读取：偏移是真实字节位置，续读才能精确对位。

        二进制解码（`errors="replace"`）与原先文本模式对合法 JSONL 完全一致；
        按 b"\\n" 切行不会做换行翻译，偏移也就不会漂。"""
        consumed = offset
        with win_long_path(path).open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if offset == 0 and size >= 256 * 1024:
                prefix_raws: list[bytes] = []
                prefix_user_seen = False
                prefix_end = 0
                prefix_limit = 32 * 1024
                for raw in handle:
                    prefix_raws.append(raw)
                    prefix_end += len(raw)
                    if not prefix_user_seen and (b'"role": "user"' in raw or b'"role":"user"' in raw):
                        try:
                            rec = json.loads(raw.decode("utf-8", errors="replace"))
                            if isinstance(rec, dict) and rec.get("role") == "user" and str(rec.get("content", "")).strip():
                                prefix_user_seen = True
                        except (ValueError, TypeError):
                            pass
                    if prefix_end >= 64 * 1024 or (prefix_end >= prefix_limit and prefix_user_seen):
                        break
                known_replace_pos = self._known_replace_pos
                known_replace_upto = self._known_replace_upto
                if known_replace_pos is not None and known_replace_upto >= size:
                    last_replace_pos = known_replace_pos
                elif known_replace_pos is not None and known_replace_upto > prefix_end:
                    tail_replace = _find_last_replace_pos(handle, size, known_replace_upto)
                    last_replace_pos = tail_replace if tail_replace > 0 else known_replace_pos
                else:
                    last_replace_pos = _find_last_replace_pos(handle, size, prefix_end)
                self.last_replace_pos = last_replace_pos
                if last_replace_pos > 0:
                    for raw in prefix_raws:
                        self.feed(raw)
                    # 快路径跳过中间大消息体，但仍轻扫中间区间的元数据/重命名标题/首条用户消息，
                    # 保证与全量回放的标题、模型、provider、explicitly_created 完全一致。
                    if prefix_end < last_replace_pos:
                        handle.seek(prefix_end)
                        skipped_pos = prefix_end
                        while skipped_pos < last_replace_pos:
                            raw = handle.readline()
                            if not raw:
                                break
                            skipped_pos += len(raw)
                            self._feed_skipped_meta(raw)
                    handle.seek(last_replace_pos)
                    raw = handle.readline()
                    if self.feed(raw):
                        consumed = last_replace_pos + len(raw)
                        for raw in handle:
                            consumed += len(raw)
                            self.feed(raw)
                        self.offset = consumed
                        return consumed
                    # A syntactically valid marker can contain a malformed
                    # message. Nothing before it may be discarded in that case.
                    self._reset()
                    self.last_replace_pos = -1
                for raw in prefix_raws:
                    self.feed(raw)
                consumed = prefix_end
                handle.seek(prefix_end)
            else:
                handle.seek(offset)
            for raw in handle:
                consumed += len(raw)
                self.feed(raw)
        self.offset = consumed
        return consumed

    def _feed_skipped_meta(self, raw: bytes) -> None:
        """从大文件快路径跳过的中间行中轻量提取元信息，不构造完整消息列表。"""
        want_user = not self.original_seen
        if (
            b'"metadata"' not in raw
            and b'"snapshot"' not in raw
            and b'"model"' not in raw
            and b'"provider"' not in raw
            and not (want_user and (b'"role": "user"' in raw or b'"role":"user"' in raw))
        ):
            return
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(record, dict):
                return
            kind = record.get("type")
            if kind == "metadata" and record.get("explicitly_created") is True:
                self.explicitly_created = True
            raw_ts = record.get("ts")
            timestamp = float(raw_ts) if raw_ts is not None else 0.0
            if math.isfinite(timestamp) and timestamp > 0:
                self.updated = max(self.updated, timestamp)
            if kind == "snapshot" and isinstance(record.get("title"), str):
                raw_title = record["title"]
                self.saved_title = raw_title
                if raw_title in PLACEHOLDER_TITLES:
                    self.fallback_title = None
            elif want_user and kind not in {"metadata", "compact", "compact_boundary", "snapshot"}:
                if record.get("role") == "user":
                    message = _sessions_symbol('_valid_message', _valid_message)(record)
                    self._remember_original(message)
            self.model = record.get("model", "") or self.model
            self.provider = record.get("provider", "") or self.provider
        except (ValueError, TypeError, KeyError, AttributeError):
            return

    def feed(self, raw: bytes) -> bool:
        """Apply one record, reporting whether it actually replaced history."""
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(record, dict):
                return False
            if record.get("type") == "metadata" and record.get("explicitly_created") is True:
                self.explicitly_created = True
            raw_ts = record.get("ts")
            timestamp = float(raw_ts) if raw_ts is not None else 0.0
            if not math.isfinite(timestamp) or timestamp < 0:
                timestamp = 0.0
            kind = record.get("type")
            if kind in {"compact", "compact_boundary", "snapshot"}:
                entries = record.get("messages", [] if kind == "compact_boundary" else None)
                if not isinstance(entries, list):
                    return False
                validate = _sessions_symbol('_valid_message', _valid_message)
                replacement = [validate(item) for item in entries]
                # compact/snapshot 是"一批消息共用一条记录"的载体：旧版本压缩
                # 写出的 <context-summary> 没有 created_at，桌面端重放会把这行
                # 画成 "--:--"。与普通消息同口径，用记录 ts 给缺失者兜底。
                for item in replacement:
                    if item.created_at is None and timestamp > 0:
                        item.created_at = timestamp
                self._replace(replacement)
                if kind == "snapshot" and isinstance(record.get("title"), str):
                    raw_title = record["title"]
                    self.saved_title = raw_title
                    if raw_title in PLACEHOLDER_TITLES:
                        # 回滚到空会话会写入占位标题快照；清掉回滚前遗留的首句回退标题。
                        self.fallback_title = None
            elif kind == "metadata" and self.keep_messages and "patch" in record:
                index = record.get("index")
                patch = record["patch"]
                # A resumed controller sees only the verified prefix until all
                # tool results arrive. A patch to that prefix remains valid.
                count = record.get("count")
                if (isinstance(count, int) and count in (self.count, self.last_valid)
                        and isinstance(index, int) and 0 <= index < count
                        and isinstance(patch, dict) and patch.keys() <= {"turn_status", "turn_error", "completion_report"}
                        and isinstance(patch.get("turn_status", ""), str)
                        and isinstance(patch.get("turn_error", ""), str)
                        and isinstance(patch.get("completion_report", {}), dict)):
                    target = self.messages if index < self.last_valid else self.result_tail
                    pos = index if index < self.last_valid else index - self.last_valid
                    if pos < len(target) and target[pos].role == record.get("target_role"):
                        target[pos] = replace(target[pos], **patch)
            elif kind != "metadata":
                message = _sessions_symbol('_valid_message', _valid_message)(record)
                if message.created_at is None and timestamp > 0:
                    message.created_at = timestamp
                self._accept(message)
                self._remember_original(message)
            self.updated = max(self.updated, timestamp)
            self.model = record.get("model", "") or self.model
            self.provider = record.get("provider", "") or self.provider
            return kind in {"compact", "compact_boundary", "snapshot"}
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return False

    def _replace(self, replacement: list[Message]) -> None:
        self.messages = []
        self.unit_entries = None
        self.result_tail = []
        self.count = 0
        self.last_valid = 0
        self.pending = set()
        self.stopped = False
        self._preview = ""
        self._preview_content = None
        self.pending_preview = None
        self.active_title = None
        for message in replacement:
            self._accept(message)
        if not self.original_seen:
            for message in replacement:
                self._remember_original(message)

    def _accept(self, message: Message) -> None:
        """`rebuild_from_session` 的单步：孤儿结果跳过、断链即停、干净点记账。"""
        if self.stopped:
            return
        if message.tool_results:
            ids = {result.tool_use_id for result in message.tool_results}
            if not ids <= self.pending:
                return
            self.pending -= ids
        elif self.pending:
            self.stopped = True
            return
        if message.tool_uses:
            use_ids = [call.tool_use_id for call in message.tool_uses]
            if not all(use_ids) or len(use_ids) != len(set(use_ids)):
                self.stopped = True
                return
            self.pending.update(use_ids)
        self.count += 1
        if self.active_title is None:
            candidate = _title_candidate(message)
            if candidate:
                self.active_title = candidate
        if message.role == "assistant" and message.content.strip():
            # Most of a transcript is never shown in a hover card. Keep one
            # candidate by reference and format only the final committed one.
            if self.pending:
                self.pending_preview = _preview_text(message.content)
            else:
                self._preview_content = message.content
                self.pending_preview = None
        if self.keep_messages:
            self.result_tail.append(message)
        if not self.pending:
            self.last_valid = self.count
            if self.pending_preview is not None:
                self._preview_content = None
                self._preview, self.pending_preview = self.pending_preview, None
            if self.keep_messages:
                self.unit_entries = None
                self.messages.extend(self.result_tail)
                self.result_tail.clear()

    @property
    def preview(self) -> str:
        if self._preview_content is not None:
            self._preview = _preview_text(self._preview_content)
            self._preview_content = None
        return self._preview

    def _remember_original(self, message: Message) -> None:
        """标题回退口径：原始流里第一条有正文的用户消息（`title_from_messages`）。"""
        self.original_seen = True
        if self.fallback_title is None:
            self.fallback_title = _title_candidate(message)

    # ── 结果 ────────────────────────────────────────────────────────────

    def meta(self, path: Path, session_id: str) -> SessionMeta:
        stat = win_long_path(path).stat()
        saved = self.saved_title if self.saved_title not in PLACEHOLDER_TITLES else None
        title = (_read_title_override(path.with_name("metadata.json"))
                 or saved
                 or self.fallback_title
                 or self.active_title
                 or "未命名会话")
        return SessionMeta(session_id, title, self.updated or stat.st_mtime, self.last_valid,
                           self.model, self.provider, stat.st_size, self.explicitly_created,
                           self.preview, bool(self.pending or self.stopped))

    # ── 缓存往返 ────────────────────────────────────────────────────────

    def detach_for_cache(self) -> None:
        # Conversation appends and patches its list in place while the desktop
        # worker is queued. Keep cache entries paired with the original offset.
        self.messages = list(self.messages)

    def cache_payload(self, position: dict[str, Any], *, with_messages: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "position": position,
            "count": self.count,
            "last_valid": self.last_valid,
            "pending": sorted(self.pending),
            "stopped": self.stopped,
            "saved_title": self.saved_title,
            "fallback_title": self.fallback_title,
            "active_title": self.active_title,
            "original_seen": self.original_seen,
            "updated": self.updated,
            "model": self.model,
            "provider": self.provider,
            "explicitly_created": self.explicitly_created,
            "preview": self.preview,
            "pending_preview": self.pending_preview,
            **({"replace_pos": self.last_replace_pos} if self.last_replace_pos is not None else {}),
        }
        if with_messages:
            # 磁盘缓存一律 JSON（见 session_cache）：Message 用同一对序列化函数往返；
            # 缓存负载省略重复的 tool_calls 副本（_message_from_dict 从 tool_uses 读取）。
            payload["messages"] = [_message_to_dict(m, include_tool_calls=False) for m in self.messages]
            payload["result_tail"] = [_message_to_dict(m, include_tool_calls=False) for m in self.result_tail]
            unit_source = self.unit_source
            if unit_source is not None and not self.result_tail:
                # Desktop loads already warmed the live token estimates. A
                # deferred write must neither recompute them nor attach estimates
                # for a newer, equally sized conversation.
                if unit_source.history is self.messages:
                    unit_source.units()
                exported = unit_source._export_unit_cache(expected=self.messages)
                if exported is not None and len(exported) == len(self.messages):
                    payload["unit_entries"] = exported
                self.unit_source = None
        return payload

    @classmethod
    def from_cache(cls, payload: dict[str, Any], *, keep_messages: bool = True) -> "_ArchiveReplay":
        replay = cls(keep_messages=keep_messages)
        if keep_messages:
            # 命中路径不做逐条校验（写入前就是合法 Message，读取侧已过
            # format/schema/前缀摘要三道校验），只做纯反序列化。
            replay.messages = [_message_from_dict(item) for item in payload["messages"]]
            replay.result_tail = [_message_from_dict(item) for item in payload["result_tail"]]
            raw_units = payload.get("unit_entries")
            if isinstance(raw_units, list) and len(raw_units) == len(replay.messages):
                parsed_units: list[tuple[int, tuple[int, int, int, int]]] = []
                valid_units = True
                for item in raw_units:
                    if not isinstance(item, list) or len(item) != 5:
                        valid_units = False
                        break
                    try:
                        parsed_units.append((int(item[0]), (int(item[1]), int(item[2]), int(item[3]), int(item[4]))))
                    except (TypeError, ValueError):
                        valid_units = False
                        break
                if valid_units:
                    replay.unit_entries = parsed_units
        replay.count = int(payload["count"])
        replay.last_valid = int(payload["last_valid"])
        if not 0 <= replay.last_valid <= replay.count or (keep_messages and (
            len(replay.messages) != replay.last_valid
            or len(replay.result_tail) != replay.count - replay.last_valid
        )):
            raise ValueError("会话缓存消息计数不一致")
        replay.pending = set(payload["pending"])
        replay.stopped = bool(payload["stopped"])
        replay.saved_title = payload["saved_title"]
        replay.fallback_title = payload["fallback_title"]
        replay.active_title = payload.get("active_title")
        replay.original_seen = bool(payload["original_seen"])
        replay.updated = float(payload["updated"])
        replay.model = payload["model"] or ""
        replay.provider = payload["provider"] or ""
        replay.explicitly_created = bool(payload["explicitly_created"])
        replay._preview = str(payload.get("preview", ""))
        pending_preview = payload.get("pending_preview")
        replay.pending_preview = pending_preview if isinstance(pending_preview, str) else None
        replay.offset = int(payload["position"]["offset"])
        return replay

def _title_text(content: str) -> str:
    """标题文本：先脱敏再折叠空白，截断由调用方做。

    标题会出现在侧栏、窗口标题、任务栏和截图里，是会话数据里最容易被
    "顺手看到"的一处。导出已经在脱敏了，标题不脱就前后不一致：导出的
    文件是干净的，屏幕上却挂着半截密钥。

    脱敏必须发生在截断之前——截断会把密钥切成形态规则认不出的残片，
    残片不会再被任何一道闸门拦下。
    """
    masked, _ = redact(content)
    cleaned = re.sub(r"(`+)([^`\n]+?)\1", r"\2", masked)
    return " ".join(cleaned.split())

def title_from_messages(messages: list[Message]) -> str:
    """取第一条有正文的用户消息做标题；脱敏后截断加省略号。"""
    for m in messages:
        if m.role == "user" and m.content.strip():
            text = _title_text(m.content)
            if len(text) > TITLE_MAX_CHARS:
                text = text[:TITLE_MAX_CHARS] + "…"
            return text
    return "未命名会话"

def _valid_usage(value: object) -> tuple[int, int, int, int] | None:
    """校验累计用量的四个计数；坏数据当作没有，不让它污染统计。

    老会话没有这份旁挂文件，读到就保持 (0, 0, 0, 0)——和修复前一致，不会凭空造数。
    """
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    out: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            return None
        out.append(item)
    return (out[0], out[1], out[2], out[3])

def _valid_count(value: object) -> int | None:
    """校验一个非负计数（压缩次数）；布尔、负数和别的类型都当没有。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value

USAGE_FILE_NAME = "usage.json"

def read_usage(directory: str | Path, *, strict: bool = False) -> tuple[int, int, int, int]:
    """默认容忍统计文件损坏。预算计算可要求报告读取错误。"""
    stats = _read_stats(directory, strict=strict)
    usage = _valid_usage(stats.get("usage"))
    if strict and "usage" in stats and usage is None:
        raise ValueError("会话用量字段无效")
    return usage if usage is not None else (0, 0, 0, 0)

def read_compactions(directory: str | Path) -> int:
    """读会话目录记着的压缩次数；文件缺失、损坏或字段非法都当 0。"""
    value = _valid_count(_read_stats(directory).get("compactions"))
    return value if value is not None else 0

def read_last_input(directory: str | Path) -> int | None:
    """读会话目录记着的最近单步非缓存输入 token；缺失或非法返回 None。"""
    return _valid_count(_read_stats(directory).get("last_input"))

def write_usage(directory: str | Path, usage: object) -> None:
    """把累计用量写进旁挂文件（原子替换，读者永远看到完整 JSON）。"""
    clean = _valid_usage(tuple(usage) if isinstance(usage, (list, tuple)) else None)
    if clean is not None:
        _write_stats(directory, usage=list(clean))

def write_compactions(directory: str | Path, count: object) -> None:
    """把压缩次数写进旁挂文件，与累计用量共用一个文件、互不覆盖。"""
    clean = _valid_count(count)
    if clean is not None:
        _write_stats(directory, compactions=clean)

def _read_stats(directory: str | Path, *, strict: bool = False) -> dict[str, Any]:
    """旁挂统计原样读出来；不是合法对象就当空。"""
    try:
        payload = json.loads(win_long_path(Path(directory) / USAGE_FILE_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError):
        if strict:
            raise
        return {}
    if strict and not isinstance(payload, dict):
        raise ValueError("会话统计文件格式无效")
    return payload if isinstance(payload, dict) else {}

def _write_stats(
    directory: str | Path,
    *,
    usage: tuple[int, ...] | list[int] | None = None,
    compactions: int | None = None,
    last_input: int | None = None,
    context_anchor: dict[str, Any] | None = None,
) -> None:
    """合并写：只改调用方给的字段，其余保留。

    用量与压缩次数落在同一个旁挂文件里，各自独立更新。直接覆盖写会让「记用量」
    顺手把「压缩次数」抹成 0（反之亦然），所以先读旧内容再合。
    """
    path = Path(directory) / USAGE_FILE_NAME
    with file_lock(path):
        payload = _read_stats(directory)
        if usage is not None:
            payload["usage"] = list(usage)
        if compactions is not None:
            payload["compactions"] = compactions
        if last_input is not None:
            payload["last_input"] = last_input
        if context_anchor is not None:
            payload["context_anchor"] = context_anchor
        atomic_write(path,
                     json.dumps(payload, ensure_ascii=False) + "\n")

def _message_to_dict(m: Message, *, include_tool_calls: bool = True) -> dict[str, Any]:
    tool_uses = [
        {
            "tool_use_id": tu.tool_use_id,
            "name": tu.name,
            "input": tu.input,
            "raw_arguments": tu.raw_arguments,
        }
        for tu in m.tool_uses
    ]
    out: dict[str, Any] = {
        "role": m.role,
        "content": m.content,
        "tool_uses": tool_uses,
        "tool_results": [
            {
                "tool_use_id": tr.tool_use_id,
                "content": tr.content,
                "is_error": tr.is_error,
                **({"execution_status": tr.execution_status} if tr.execution_status else {}),
                **({"archive_path": tr.archive_path} if tr.archive_path else {}),
                **({"data_version": tr.data_version} if tr.data_version else {}),
                **({"env_key": tr.env_key} if tr.env_key else {}),
                **({"raw_hash": tr.raw_hash} if tr.raw_hash else {}),
                **({"image": {"media_type": tr.image.media_type, "data": tr.image.data, "name": tr.image.name}} if tr.image else {}),
            }
            for tr in m.tool_results
        ],
        "thinking_blocks": [
            {
                "thinking": tb.thinking,
                "signature": tb.signature,
                **(
                    {"duration_ms": tb.duration_ms}
                    if isinstance(tb.duration_ms, (int, float))
                    and not isinstance(tb.duration_ms, bool)
                    and math.isfinite(tb.duration_ms)
                    and tb.duration_ms > 0
                    else {}
                ),
            }
            for tb in m.thinking_blocks
        ],
        "response_items": m.response_items,
        **({"attachment_context": m.attachment_context} if m.attachment_context else {}),
        **({"turn_status": m.turn_status} if m.turn_status else {}),
        **({"turn_error": m.turn_error} if m.turn_error else {}),
        **({"completion_report": m.completion_report} if m.completion_report else {}),
        **({"steering_id": m.steering_id} if m.steering_id else {}),
        **({"execution_id": m.execution_id} if m.execution_id else {}),
        **({"images": [{"media_type": image.media_type, "data": image.data, "name": image.name} for image in m.images]} if m.images else {}),
        **({"created_at": m.created_at} if m.created_at is not None else {}),
    }
    if include_tool_calls:
        out["tool_calls"] = tool_uses
    return out

def _message_from_dict(d: dict[str, Any]) -> Message:
    stamp = d.get("created_at")
    stamp = float(stamp) if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp) and stamp > 0 else None
    return Message(
        role=d["role"],
        content=d.get("content", ""),
        tool_uses=[
            ToolUseBlock(
                tool_use_id=tu["tool_use_id"],
                name=tu["name"],
                input=tu.get("input", {}),
                raw_arguments=tu.get("raw_arguments"),
            )
            for tu in d.get("tool_uses", d.get("tool_calls", []))
        ],
        tool_results=[
            ToolResultBlock(
                tool_use_id=tr["tool_use_id"],
                content=tr.get("content", ""),
                is_error=tr.get("is_error", False),
                image=ImageBlock(**tr["image"]) if isinstance(tr.get("image"), dict) else None,
                execution_status=tr.get("execution_status", ""),
                raw_hash=tr.get("raw_hash", ""),
                data_version=tr.get("data_version", ""),
                env_key=tr.get("env_key", ""),
                archive_path=tr.get("archive_path", ""),
            )
            for tr in d.get("tool_results", [])
        ],
        thinking_blocks=[
            ThinkingBlock(
                thinking=tb["thinking"],
                signature=tb.get("signature", ""),
                duration_ms=(
                    float(tb["duration_ms"])
                    if isinstance(tb.get("duration_ms"), (int, float))
                    and not isinstance(tb.get("duration_ms"), bool)
                    and math.isfinite(tb["duration_ms"])
                    and tb["duration_ms"] > 0
                    else None
                ),
            )
            for tb in d.get("thinking_blocks", [])
        ],
        response_items=d.get("response_items", []),
        images=[ImageBlock(**image) for image in d.get("images", [])],
        attachment_context=d.get("attachment_context", ""),
        turn_status=d.get("turn_status", ""),
        turn_error=d.get("turn_error", ""),
        completion_report=d.get("completion_report", {}) if isinstance(d.get("completion_report"), dict) else {},
        steering_id=d.get('steering_id', '') if isinstance(d.get('steering_id'), str) else '',
        execution_id=d.get('execution_id', '') if isinstance(d.get('execution_id'), str) else '',
        created_at=stamp,
    )

def _messages_from_payload(records: object) -> list[Message]:
    """从 .json 会话的 messages 数组还原消息；坏条目跳过，不让单条坏数据炸掉恢复。"""
    if not isinstance(records, list):
        return []
    messages: list[Message] = []
    for d in records:
        try:
            if not isinstance(d, dict):
                continue
            messages.append(_sessions_symbol('_valid_message', _valid_message)(d))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return messages

def _legacy_messages(payload: dict[str, Any]) -> list[Message]:
    """旧版 .json 会话的消息体，口径与 JSONL 完全一致。

    两边都必须过 `_valid_message` + `rebuild_from_session`：坏条目跳过、孤儿工具
    结果剔除、未闭合的工具链截断。以前只有 `load_session` 这么做，`list_sessions`
    直接数原始条数，于是同一个 .json 会话在列表里和恢复后报的条数不一样。
    """
    return rebuild_from_session(_messages_from_payload(payload.get("messages", [])))

def _title_candidate(message: Message) -> str | None:
    if message.role != "user" or not message.content.strip():
        return None
    title = _title_text(message.content)
    return title[:TITLE_MAX_CHARS] + "…" if len(title) > TITLE_MAX_CHARS else title

def _stat_fingerprint(path: str | Path) -> tuple[int, int, int] | None:
    """Path-string fast path matching `_file_fingerprint` without extra Path construction."""
    try:
        # Listing supplies two absolute strings per session. Avoid constructing
        # Path and calling abspath twice per row. Fall back for relative, long
        # and potentially long UTF-16 paths (non-BMP characters use two units).
        if isinstance(path, str) and (
            os.name != "nt" or (
                len(path) < 240 and path[1:3] == ":\\" and
                (path.isascii() or len(path.encode("utf-16-le", "surrogatepass")) < 480)
            )
        ):
            stat_result = os.stat(path)
        else:
            stat_result = os.stat(win_long_path(path))
    except FileNotFoundError:
        return None
    return stat_result.st_mtime_ns, stat_result.st_ctime_ns, stat_result.st_size

def time_ago(timestamp: float) -> str:
    """相对时间文案：刚刚 / N 分钟前 / N 小时前 / 昨天 / N 天前。

    一分钟以内统一叫「刚刚」——秒级跳动在列表里只是噪音。
    """
    delta = max(0, int(time.time() - timestamp))
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    if delta < 172800:
        return "昨天"
    return f"{delta // 86400} 天前"
