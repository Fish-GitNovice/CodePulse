"""统一 JSONL 会话存储，兼容早期 JSON 存档。

存储位置跟项目走，并按**客户端作用域**分开：

* 终端（TUI）：<cwd>/.codepulse/sessions/<id>/conversation.jsonl
* 桌面端：<cwd>/.codepulse/sessions/desktop/<id>/conversation.jsonl

两端曾经共用同一个目录，于是同一个项目里「终端聊过的记录」会直接出现在桌面端的
「最近」列表里（反之亦然）——一边的会话历史污染另一边的列表。分域之后两端的
会话记录互不可见：桌面端的列表只由桌面端写出的档案组成，终端 `/resume` 同理。

终端沿用历史路径（`sessions/` 根）而不是改到 `sessions/terminal/`，是为了让既有
档案原地可用、不做任何迁移；作用域出现之前写下的档案都归终端，桌面端从修复后
开始只看到自己写出的会话。

会话文件保存完整 Message 列表——含思考块签名（带工具调用的轮次必须原样回传，
见 llm/__init__.py 的 ThinkingBlock 注释），恢复后才能无缝续聊。

列表按 updated_at 从新到旧排序（对齐 Codex 会话中心的体验）；
单个文件损坏只跳过该条，不允许一颗坏文件拖垮整个列表。
"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import time
import uuid
import re
import shutil
import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO

_LOG = logging.getLogger(__name__)

from . import session_cache
from .conversation import Conversation
from .history_window import HISTORY_PAGE_CHARS, record_display_chars, record_render_overhead
from .llm import ImageBlock, Message, ThinkingBlock, ToolResultBlock, ToolUseBlock
from .secret_guard import redact

TITLE_MAX_CHARS = 80
PREVIEW_MAX_CHARS = 320

# 会话正文、工具输出、永久授权都是明文落盘（`sessions/`、`tasks/`、
# `permissions.local.yaml`）。项目放在同步盘里时，这些内容会连同密钥片段一起
# 上传到云端、同步到用户登录的每一台设备——这不是加密能解决的范围，而是
# "选错目录"的问题，所以只能提示。识别用目录名特征，误报的代价只是一句警告。
_SYNC_FOLDER_MARKERS = (
    ("onedrive", "OneDrive"),
    ("dropbox", "Dropbox"),
    ("google drive", "Google Drive"),
    ("googledrive", "Google Drive"),
    ("my drive", "Google Drive"),
    ("icloud drive", "iCloud Drive"),
    ("com~apple~clouddocs", "iCloud Drive"),
    ("nutstore", "坚果云"),
    ("坚果云", "坚果云"),
    ("yandex.disk", "Yandex.Disk"),
    ("pcloud", "pCloud"),
    ("synology drive", "Synology Drive"),
    ("box sync", "Box Sync"),
    ("seafile", "Seafile"),
)
_sync_warned: set[str] = set()


def sync_folder_warning(path: str | Path) -> str | None:
    """目录落在已知同步盘里时返回告警文案；否则 None。

    只用来提示，不改变写入行为：用户有权把项目放在任何地方，但应该知道
    「对话正文会同步出去」这件事。
    """
    text = str(path).replace("\\", "/").lower()
    for marker, product in _SYNC_FOLDER_MARKERS:
        if marker in text:
            return (f"该项目的会话记录位于 {product} 同步目录：对话正文、工具输出与"
                    "永久授权都是明文，会随之同步到云端与其它设备。建议改用本地目录。")
    return None


def _warn_sync_folder(path: Path) -> None:
    """每个目录只提示一次，避免每轮对话都往 stderr 刷同一句话。"""
    import sys

    key = os.path.normcase(str(path))
    if key in _sync_warned:
        return
    message = sync_folder_warning(path)
    if message is None:
        return
    _sync_warned.add(key)
    print(f"[session] warning: {message}", file=sys.stderr)


# 还没被第一条用户消息命名过的标题。空壳会话（「新任务」按钮刚建出来的那份）在
# 档案里就是这几个字，界面上分别显示成「新任务」「新会话」「未命名会话」。
PLACEHOLDER_TITLES = frozenset({"未命名会话", "新任务", "新会话"})

# ── 客户端作用域 ──────────────────────────────────────────────────────────
#
# 一个进程就是一个客户端，作用域在入口处设定一次（终端 `cli.main` / TUI 的
# `CodePulseApp.__init__` 设 terminal，桌面端 `desktop_glass.main` /
# `SilverDesktopApp.__init__` 设 desktop）。所有路径函数都从
# `sessions_dir()` 取根，因此**不必逐个调用点传参**；需要显式区分时
# （测试、迁移工具）可以给 `client=` 传值。
CLIENT_TERMINAL = "terminal"
CLIENT_DESKTOP = "desktop"
CLIENTS = (CLIENT_TERMINAL, CLIENT_DESKTOP)

# 作用域要能跨进程传递：团队功能会用 `python -m codepulse --teammate` 起子进程
# （tmux / iTerm2 pane），那条路径不会经过 `cli.main` 里的 set_client。子进程
# 继承这个环境变量，即使没人显式设定也不会回落到终端。
CLIENT_ENV = "CODEPULSE_CLIENT"


def _initial_client() -> str:
    raw = os.environ.get(CLIENT_ENV, "").strip()
    return raw if raw in CLIENTS else CLIENT_TERMINAL


_client = _initial_client()


def normalize_client(client: str | None = None) -> str:
    """校验并归一化作用域名；未知值直接报错，避免拼出越界的目录名。"""
    name = _client if client is None else str(client)
    if name not in CLIENTS:
        raise ValueError(f"未知的客户端作用域：{name}")
    return name


def set_client(client: str) -> str:
    """设定本进程所属的客户端；必须在读取任何会话路径之前调用。"""
    global _client
    _client = normalize_client(client)
    return _client


def current_client() -> str:
    return _client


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


def _preview_text(content: str) -> str:
    """Flatten assistant markdown into a quiet one-paragraph card preview."""
    text = content or ""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"[*_#>]+", "", text)
    text = " ".join(text.split())
    if len(text) > PREVIEW_MAX_CHARS:
        text = text[:PREVIEW_MAX_CHARS].rstrip() + "…"
    return text


def _last_assistant_preview(messages: list[Message]) -> str:
    for message in reversed(messages):
        if message.role == "assistant" and message.content.strip():
            return _preview_text(message.content)
    return ""


def sessions_dir(cwd: str | Path, client: str | None = None) -> Path:
    """本客户端的会话存储根：<cwd>/.codepulse/sessions[/<client>]。

    终端沿用 `sessions/`（历史档案原地可用），桌面端落在 `sessions/desktop/`。
    两端的根互不包含（只共享 `sessions/` 这一层父目录），因此一边的
    `*/conversation.jsonl` 扫描永远看不到另一边的档案。
    """
    root = Path(cwd) / ".codepulse" / "sessions"
    name = normalize_client(client)
    return root if name == CLIENT_TERMINAL else root / name


def new_session_id() -> str:
    """时间戳前缀 + UUID：文件名按创建时间排序，并避免新任务 ID 碰撞。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex}"


def _is_reparse_or_symlink(path: Path) -> bool:
    return path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path))


def get_session_file_path(cwd: str | Path, session_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        raise ValueError("无效的会话 ID")
    directory = sessions_dir(str(cwd)).resolve()
    session_dir = directory / session_id
    path = session_dir / "conversation.jsonl"
    if _is_reparse_or_symlink(session_dir) or _is_reparse_or_symlink(path) or not path.resolve().is_relative_to(directory):
        raise ValueError("会话路径超出项目范围")
    return path


def _session_json_path(cwd: str | Path, session_id: str) -> Path:
    """旧版单文件会话 <sessions>/<id>.json 的路径，校验规则与会话目录一致。

    save/load/delete 三个入口都必须经过这里：session_id 若含 ../ 之类字符，
    会在拼接路径前被拒绝，而不是写出或读到项目之外。
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        raise ValueError("无效的会话 ID")
    directory = sessions_dir(str(cwd)).resolve()
    path = directory / f"{session_id}.json"
    if _is_reparse_or_symlink(path) or not path.resolve().is_relative_to(directory):
        raise ValueError("会话路径超出项目范围")
    return path


def _legacy_json_beside(archive: Path, session_id: str) -> Path | None:
    """<store>/<id>.json：与会话目录同级的早期单文件档案。

    只按档案路径推导（不接 cwd），列表页因此不必知道工程根就能找到历史备份；
    ID 形状不合法时返回 None，让调用方跳过而不是拼出越界路径。
    """
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session_id):
        return None
    return archive.parent.parent / f"{session_id}.json"


def _title_metadata_path(cwd: str | Path, session_id: str) -> Path:
    """JSONL sessions keep their editable title beside the append-only log."""
    session_file = get_session_file_path(cwd, session_id)
    path = session_file.with_name("metadata.json")
    if path.is_symlink() and not path.resolve().is_relative_to(session_file.parent):
        raise ValueError("会话路径超出项目范围")
    return path


@lru_cache(maxsize=1024)
def _read_title_override_cached(path_str: str, fingerprint: tuple[int, int, int]) -> str | None:
    try:
        title = json.loads(Path(path_str).read_text(encoding="utf-8")).get("title")
    except (OSError, UnicodeError, ValueError, AttributeError):
        return None
    return title if isinstance(title, str) and title.strip() else None


def _read_title_override(path: Path) -> str | None:
    if path.is_symlink():
        return None
    fp = _stat_fingerprint(path)
    if fp is None:
        return None
    return _read_title_override_cached(str(path), fp)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """metadata 落盘走共享原子写（随机临时名 + fsync + 共享冲突重试）。"""
    from .mutations import atomic_write

    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=1))


class Writer:
    """Append-only, fsynced records; one complete replacement is one JSONL record."""

    def __init__(self, cwd: str | Path, session_id: str | None = None, *, model: str = "", provider: str = "") -> None:
        # Public API accepts a session directory; the app's legacy
        # integration accepts (project_root, session_id).
        if session_id is None:
            self.path = Path(cwd).expanduser().resolve() / "conversation.jsonl"
            self.session_id = self.path.parent.name
        else:
            self.path = get_session_file_path(cwd, session_id)
            self.session_id = session_id
        # Migration happens before opening the writer. Keep the legacy file as
        # a backup, but seed the log from it if it contains the newest history.
        legacy = None
        if session_id is not None:
            legacy_path = _session_json_path(cwd, session_id)
            if legacy_path.exists():
                try:
                    legacy = _load_legacy(legacy_path, session_id)
                except (OSError, ValueError, TypeError):
                    if not self.path.exists():
                        raise
                if legacy is not None and self.path.exists() and _load_jsonl(self.path, session_id, cache_write=False)[0].updated_at >= legacy[0].updated_at:
                    legacy = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _warn_sync_folder(self.path.parent)
        self._lock = threading.RLock()
        self._dirty_sync = False
        self.had_records = False
        #: 上一次写进旁挂文件的累计用量，用来去重（见 `save_usage`）。
        self._recorded_usage: tuple[int, int, int, int] | None = None
        #: 上一次写进旁挂文件的压缩次数，同样用来去重。
        self._recorded_compactions: int | None = None
        self._file = self.path.open("ab")
        try:
            self._init_after_open(model, provider)
        except BaseException:
            # open 之后的初始化还会做磁盘/缓存 IO：失败时句柄必须还回去，
            # 否则 Windows 上这个 conversation.jsonl 会一直被锁着删不掉。
            self.close()
            raise
        if legacy is not None:
            metadata, conversation = legacy
            self.had_records = True
            try:
                self._write({"type": "snapshot", "messages": [_message_to_dict(m) for m in conversation.messages()],
                             "title": metadata.title, "model": metadata.model, "provider": metadata.provider},
                            timestamp=max(time.time(), metadata.updated_at + .000001))
            except BaseException:
                self.close()
                raise

    def _init_after_open(self, model: str, provider: str) -> None:
        self.model, self.provider = model, provider
        size = self.path.stat().st_size
        self.had_records = bool(size)
        stored = _load_jsonl_meta_only(self.path, self.session_id) if size else None
        stats = _read_stats(self.path.parent)
        self._recorded_usage = _valid_usage(stats.get("usage"))
        self._recorded_compactions = _valid_count(stats.get("compactions")) or 0
        self._recorded_last_input = _valid_count(stats.get("last_input"))
        self._timestamp_floor = stored.updated_at if stored is not None else 0.0
        self._recorded_model = stored.model if stored is not None else ""
        self._recorded_provider = stored.provider if stored is not None else ""
        self._explicitly_created = stored.explicitly_created if stored is not None else False
        # A truncated crash tail must not consume the first record appended on resume.
        if size:
            with self.path.open("rb") as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    self._file.write(b"\n")
                    self._file.flush()
                    os.fsync(self._file.fileno())

    def _write(self, record: dict[str, Any], *, timestamp: float | None = None, sync: bool = True) -> None:
        with self._lock:
            if self._file.closed:
                return
            stamp = max(time.time() if timestamp is None else timestamp, self._timestamp_floor + .000001)
            record = {"model": self.model, "provider": self.provider, **record, "ts": stamp}
            self._file.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
            # Flush Python/stdio buffer to OS cache immediately so concurrent
            # readers see every appended record; defer costly NTFS fsync on hot
            # streaming appends until flush()/replace_all()/save()/close().
            self._file.flush()
            self._dirty_sync = True
            if sync:
                os.fsync(self._file.fileno())
                self._dirty_sync = False
            self._timestamp_floor = stamp
            self._recorded_model = record.get("model", "") or self._recorded_model
            self._recorded_provider = record.get("provider", "") or self._recorded_provider

    def append(self, message: Message, model: str | None = None, is_first: bool = False, *, sync: bool = False) -> None:
        if model is not None:
            self.model = model
        record = _message_to_dict(message)
        self._write(record, sync=sync)

    def replace_all(self, messages: list[Message]) -> None:
        # Unlike marker + N writes, a crash cannot restore a half-written replacement.
        self._write({"type": "compact", "messages": [_message_to_dict(m) for m in messages]})

    def snapshot(self, messages: list[Message], title: str) -> None:
        """One durable record replaces the view without truncating the log."""
        self._write({"type": "snapshot", "messages": [_message_to_dict(m) for m in messages], "title": title})

    def save_metadata(self) -> None:
        if ((self.model and self.model != self._recorded_model)
                or (self.provider and self.provider != self._recorded_provider)):
            self._write({"type": "metadata"})

    def save_usage(self, usage: object) -> None:
        """记下本会话累计用量，跨重启还原上下文卡片底部的缓存区。

        服务端上报的输入/缓存 token 本地算不出来，以前只活在窗口内存里，重开
        旧会话就归零，卡片便少掉整块「缓存复用 / 非缓存输入」。写到同目录的
        旁挂文件而不是档案里，避免每次统计更新都改变档案指纹。值没变就不写。
        """
        clean = _valid_usage(tuple(usage) if isinstance(usage, (list, tuple)) else None)
        if clean is None or clean == self._recorded_usage:
            return
        try:
            write_usage(self.path.parent, clean)
        except OSError:
            return  # 统计写不进去不该影响对话本身。
        self._recorded_usage = clean

    def save_compactions(self, count: object) -> None:
        """记下本会话的压缩次数，跨重启还原卡片标题右侧的「已压缩 N 次」。

        次数由压缩真正替换历史时累加（见 `ContextManager.acompact`），这里只负责
        落盘。和用量共用一个旁挂文件、按字段合并写，值没变就不写。
        """
        clean = _valid_count(count)
        if clean is None or clean == self._recorded_compactions:
            return
        try:
            write_compactions(self.path.parent, clean)
        except OSError:
            return  # 统计写不进去不该影响对话本身。
        self._recorded_compactions = clean

    def save_stats(self, *, usage: object = None, compactions: object = None, last_input: object = None) -> None:
        """一次原子写同时更新用量、最近单步非缓存输入与压缩次数，避免多次读盘与 fsync。"""
        clean_usage = _valid_usage(tuple(usage) if isinstance(usage, (list, tuple)) else None) if usage is not None else None
        clean_comp = _valid_count(compactions) if compactions is not None else None
        clean_last = _valid_count(last_input) if last_input is not None else None
        write_u = clean_usage if (clean_usage is not None and clean_usage != self._recorded_usage) else None
        write_c = clean_comp if (clean_comp is not None and clean_comp != self._recorded_compactions) else None
        write_l = clean_last if (clean_last is not None and clean_last != getattr(self, "_recorded_last_input", None)) else None
        if write_u is None and write_c is None and write_l is None:
            return
        try:
            _write_stats(self.path.parent, usage=write_u, compactions=write_c, last_input=write_l)
        except OSError:
            return
        if write_u is not None:
            self._recorded_usage = write_u
        if write_c is not None:
            self._recorded_compactions = write_c
        if write_l is not None:
            self._recorded_last_input = write_l

    def mark_created(self) -> None:
        """Keep a deliberately created empty chat visible without fake messages."""
        if not self._explicitly_created:
            self._write({"type": "metadata", "explicitly_created": True})
            self._explicitly_created = True

    def flush(self) -> None:
        with self._lock:
            if self._file.closed:
                return
            self._file.flush()
            if self._dirty_sync:
                os.fsync(self._file.fileno())
                self._dirty_sync = False

    def close(self) -> None:
        with self._lock:
            if not self._file.closed:
                try:
                    if self._dirty_sync:
                        self._file.flush()
                        os.fsync(self._file.fileno())
                        self._dirty_sync = False
                finally:
                    self._file.close()

    def __enter__(self) -> "Writer":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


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
    )


def _load_jsonl(path: Path, session_id: str, *, cache_write: bool = True) -> tuple[SessionMeta, Conversation]:
    """按 JSONL 恢复会话；磁盘缓存命中时只解析「上次之后」的尾部。

    缓存（`session_cache`）只影响速度，不影响口径：完整解析与增量解析必须得到
    同一份结果，校验不过就整档重读。`cache_write=False` 供 Writer 初始化这类
    「只要摘要、且跑在界面线程」的调用方使用，避免把大档案的缓存写进交互路径。
    """
    defer = bool(getattr(_DEFERRED_CACHE_LOCAL, "defer", False))
    pending = getattr(_DEFERRED_CACHE_LOCAL, "pending", None)
    store = _store_root(path)
    cached = _cached_replay(store, session_id, session_cache.STATE, path) if store is not None else None
    if cached is not None:
        replay, exact = cached
        if not exact:
            start = replay.offset
            before = session_cache.fingerprint(path)
            replay.feed_file(path, start)
            conv = Conversation(replay.messages)
            replay.unit_source = conv
            # 每次打开都重写大缓存会拖慢命中路径；只有尾部攒到一定量才回写，
            # 平时的重复打开只是重放这点新增记录。
            if cache_write and replay.offset - start >= _CACHE_REWRITE_BYTES and store is not None:
                if defer and pending is not None:
                    pending.append((store, session_id, path, replay, before))
                else:
                    _store_replay(store, session_id, path, replay, before)
        else:
            before = session_cache.fingerprint(path)
            conv = Conversation(replay.messages)
            if replay.unit_entries is not None:
                conv._hydrate_unit_cache(replay.unit_entries)
        meta = replay.meta(path, session_id)
        _remember_loaded_meta(path, session_id, session_cache.fingerprint(path) or before, meta)
        return meta, conv
    before = session_cache.fingerprint(path)
    replay = _ArchiveReplay()
    if store is not None:
        meta_hit = session_cache.read(store, session_id, session_cache.META, path)
        if meta_hit is not None and "replace_pos" in meta_hit.payload:
            raw_rpos = meta_hit.payload.get("replace_pos")
            if isinstance(raw_rpos, int):
                replay._known_replace_pos = raw_rpos
                replay._known_replace_upto = meta_hit.offset
    replay.feed_file(path)
    conv = Conversation(replay.messages)
    replay.unit_source = conv
    if store is not None and cache_write:
        if defer and pending is not None:
            pending.append((store, session_id, path, replay, before))
        else:
            _store_replay(store, session_id, path, replay, before)
    meta = replay.meta(path, session_id)
    _remember_loaded_meta(path, session_id, session_cache.fingerprint(path) or before, meta)
    return meta, conv


# 尾部攒到这个字节数才回写磁盘缓存：小追加不值得每次打开都重写大缓存。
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
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    replay.offset = hit.offset
    return replay, hit.exact


# Beyond this estimated post-compact state size, JSONL reverse-scan replay is
# faster than writing/re-parsing a huge `state.json` blob on the GIL, while
# META still caches the session summary in <1ms.
_MAX_STATE_CACHE_BYTES = 2 * 1024 * 1024
_MAX_COMPACT_STATE_CACHE_BYTES = 16 * 1024 * 1024
_META_MEMO_LOCK = threading.Lock()
_LOADED_META_CACHE: dict[tuple[str, str], tuple[tuple[str, tuple[int, int, int], tuple[int, int, int] | None], SessionMeta]] = {}


def _replay_state_exceeds_cache_limit(
    replay: "_ArchiveReplay",
    limit: int | None = None,
) -> bool:
    if limit is None:
        limit = _MAX_STATE_CACHE_BYTES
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
        compact_limit = _MAX_COMPACT_STATE_CACHE_BYTES
        if not _replay_state_exceeds_cache_limit(replay):
            session_cache.write(store, session_id, session_cache.STATE,
                                replay.cache_payload(position, with_messages=True), position)
        elif _MAX_STATE_CACHE_BYTES >= 4096 and not _compact_state_exceeds_budget(replay, compact_limit):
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
        self.messages: list[Message] = []
        self.result_tail: list[Message] = []
        self.count = 0
        self.last_valid = 0
        self.pending: set[str] = set()
        self.stopped = False
        self.saved_title: str | None = None
        self.fallback_title: str | None = None
        self.preview = ""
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
        with path.open("rb") as handle:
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
                    handle.seek(last_replace_pos)
                    consumed = last_replace_pos
                    for raw in handle:
                        consumed += len(raw)
                        self.feed(raw)
                    self.offset = consumed
                    return consumed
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

    def feed(self, raw: bytes) -> None:
        try:
            record = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(record, dict):
                return
            if record.get("type") == "metadata" and record.get("explicitly_created") is True:
                self.explicitly_created = True
            raw_ts = record.get("ts")
            timestamp = float(raw_ts) if raw_ts is not None else 0.0
            if not math.isfinite(timestamp) or timestamp < 0:
                timestamp = 0.0
            kind = record.get("type")
            if kind in {"compact", "compact_boundary", "snapshot"}:
                replacement = [_valid_message(item) for item in record["messages"]] if "messages" in record else []
                # compact/snapshot 是"一批消息共用一条记录"的载体：旧版本压缩
                # 写出的 <context-summary> 没有 created_at，桌面端重放会把这行
                # 画成 "--:--"。与普通消息同口径，用记录 ts 给缺失者兜底。
                for item in replacement:
                    if item.created_at is None and timestamp > 0:
                        item.created_at = timestamp
                self._replace(replacement)
                if kind == "snapshot" and isinstance(record.get("title"), str):
                    self.saved_title = record["title"]
            elif kind != "metadata":
                message = _valid_message(record)
                if message.created_at is None and timestamp > 0:
                    message.created_at = timestamp
                self._accept(message)
                self._remember_original(message)
            self.updated = max(self.updated, timestamp)
            self.model = record.get("model", "") or self.model
            self.provider = record.get("provider", "") or self.provider
        except (ValueError, TypeError, KeyError, AttributeError):
            return

    def _replace(self, replacement: list[Message]) -> None:
        self.messages = []
        self.result_tail = []
        self.count = 0
        self.last_valid = 0
        self.pending = set()
        self.stopped = False
        self.preview = ""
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
        if message.role == "assistant" and message.content.strip():
            self.preview = _preview_text(message.content)
        if self.keep_messages:
            self.result_tail.append(message)
        if not self.pending:
            self.last_valid = self.count
            if self.keep_messages:
                self.messages.extend(self.result_tail)
                self.result_tail.clear()

    def _remember_original(self, message: Message) -> None:
        """标题回退口径：原始流里第一条有正文的用户消息（`title_from_messages`）。"""
        self.original_seen = True
        if self.fallback_title is None:
            self.fallback_title = _title_candidate(message)

    # ── 结果 ────────────────────────────────────────────────────────────

    def meta(self, path: Path, session_id: str) -> SessionMeta:
        stat = path.stat()
        title = (_read_title_override(path.with_name("metadata.json")) or self.saved_title
                 or self.fallback_title or "未命名会话")
        return SessionMeta(session_id, title, self.updated or stat.st_mtime, self.last_valid,
                           self.model, self.provider, stat.st_size, self.explicitly_created,
                           self.preview)

    # ── 缓存往返 ────────────────────────────────────────────────────────

    def cache_payload(self, position: dict[str, Any], *, with_messages: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "position": position,
            "count": self.count,
            "last_valid": self.last_valid,
            "pending": sorted(self.pending),
            "stopped": self.stopped,
            "saved_title": self.saved_title,
            "fallback_title": self.fallback_title,
            "original_seen": self.original_seen,
            "updated": self.updated,
            "model": self.model,
            "provider": self.provider,
            "explicitly_created": self.explicitly_created,
            "preview": self.preview,
            **({"replace_pos": self.last_replace_pos} if self.last_replace_pos is not None else {}),
        }
        if with_messages:
            # 磁盘缓存一律 JSON（见 session_cache）：Message 用同一对序列化函数往返；
            # 缓存负载省略重复的 tool_calls 副本（_message_from_dict 从 tool_uses 读取）。
            payload["messages"] = [_message_to_dict(m, include_tool_calls=False) for m in self.messages]
            payload["result_tail"] = [_message_to_dict(m, include_tool_calls=False) for m in self.result_tail]
            unit_source = self.unit_source
            if unit_source is not None and not self.result_tail:
                unit_source.units()
                exported = unit_source._export_unit_cache()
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
        replay.pending = set(payload["pending"])
        replay.stopped = bool(payload["stopped"])
        replay.saved_title = payload["saved_title"]
        replay.fallback_title = payload["fallback_title"]
        replay.original_seen = bool(payload["original_seen"])
        replay.updated = float(payload["updated"])
        replay.model = payload["model"] or ""
        replay.provider = payload["provider"] or ""
        replay.explicitly_created = bool(payload["explicitly_created"])
        replay.preview = str(payload.get("preview", ""))
        replay.offset = int(payload["position"]["offset"])
        return replay


def clean_expired_sessions(cwd: str | Path, *, max_age_days: int = 30, current_session: str | None = None) -> list[str]:
    """Clean inactive generated sessions; retain legacy IDs and recently resumed sessions."""
    directory = sessions_dir(str(cwd))
    removed: list[str] = []
    if not directory.exists():
        return removed
    for entry in directory.iterdir():
        if entry.name == current_session or not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4,32}", entry.name) or not entry.is_dir() or entry.is_symlink():
            continue
        try:
            created = time.mktime(time.strptime(entry.name[:15], "%Y%m%d-%H%M%S"))
            archive = entry / "conversation.jsonl"
            modified = archive.stat().st_mtime if archive.exists() else entry.stat().st_mtime
            if time.time() - max(created, modified) <= max_age_days * 86400:
                continue
            if not entry.resolve().is_relative_to(directory.resolve()):
                continue
            shutil.rmtree(entry)
            session_cache.forget(str(directory), entry.name)
            removed.append(entry.name)
        except (OSError, ValueError):
            continue
    return removed


def _title_text(content: str) -> str:
    """标题文本：先脱敏再折叠空白，截断由调用方做。

    标题会出现在侧栏、窗口标题、任务栏和截图里，是会话数据里最容易被
    "顺手看到"的一处。导出已经在脱敏了，标题不脱就前后不一致：导出的
    文件是干净的，屏幕上却挂着半截密钥。

    脱敏必须发生在截断之前——截断会把密钥切成形态规则认不出的残片，
    残片不会再被任何一道闸门拦下。
    """
    masked, _ = redact(content)
    return " ".join(masked.split())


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


#: 累计用量旁挂文件。放在会话目录里、但**不写进** conversation.jsonl：
#: 档案版本指纹同时用来判断「切回会话时能不能复用展开态」，往里加记录会让
#: 每次统计更新都把缓存判成过期。
USAGE_FILE_NAME = "usage.json"


def read_usage(directory: str | Path) -> tuple[int, int, int, int]:
    """读会话目录记着的累计用量；文件缺失或损坏都回 (0, 0, 0, 0)。"""
    usage = _valid_usage(_read_stats(directory).get("usage"))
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


def _read_stats(directory: str | Path) -> dict[str, Any]:
    """旁挂统计原样读出来；不是合法对象就当空。"""
    try:
        payload = json.loads((Path(directory) / USAGE_FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_stats(
    directory: str | Path,
    *,
    usage: tuple[int, ...] | list[int] | None = None,
    compactions: int | None = None,
    last_input: int | None = None,
) -> None:
    """合并写：只改调用方给的字段，其余保留。

    用量与压缩次数落在同一个旁挂文件里，各自独立更新。直接覆盖写会让「记用量」
    顺手把「压缩次数」抹成 0（反之亦然），所以先读旧内容再合。
    """
    from .mutations import atomic_write
    payload = _read_stats(directory)
    if usage is not None:
        payload["usage"] = list(usage)
    if compactions is not None:
        payload["compactions"] = compactions
    if last_input is not None:
        payload["last_input"] = last_input
    atomic_write(Path(directory) / USAGE_FILE_NAME,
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
                **({"image": {"media_type": tr.image.media_type, "data": tr.image.data, "name": tr.image.name}} if tr.image else {}),
            }
            for tr in m.tool_results
        ],
        "thinking_blocks": [
            {"thinking": tb.thinking, "signature": tb.signature}
            for tb in m.thinking_blocks
        ],
        "response_items": m.response_items,
        **({"attachment_context": m.attachment_context} if m.attachment_context else {}),
        **({"turn_status": m.turn_status} if m.turn_status else {}),
        **({"turn_error": m.turn_error} if m.turn_error else {}),
        **({"completion_report": m.completion_report} if m.completion_report else {}),
        **({"steering_id": m.steering_id} if m.steering_id else {}),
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
            )
            for tr in d.get("tool_results", [])
        ],
        thinking_blocks=[
            ThinkingBlock(thinking=tb["thinking"], signature=tb.get("signature", ""))
            for tb in d.get("thinking_blocks", [])
        ],
        response_items=d.get("response_items", []),
        images=[ImageBlock(**image) for image in d.get("images", [])],
        attachment_context=d.get("attachment_context", ""),
        turn_status=d.get("turn_status", ""),
        turn_error=d.get("turn_error", ""),
        completion_report=d.get("completion_report", {}) if isinstance(d.get("completion_report"), dict) else {},
        steering_id=d.get('steering_id', '') if isinstance(d.get('steering_id'), str) else '',
        created_at=stamp,
    )


def save_session(
    cwd: str,
    session_id: str,
    conversation: Conversation,
    *,
    title: str | None = None,
    model: str = "",
    provider: str = "",
) -> SessionMeta:
    """Both clients commit to the same JSONL log; legacy JSON is read-only."""
    directory = sessions_dir(cwd)
    directory.mkdir(parents=True, exist_ok=True)
    messages = conversation.messages()
    path = _session_json_path(cwd, session_id)
    jsonl_path = get_session_file_path(cwd, session_id)
    saved_title = _read_title_override(_title_metadata_path(cwd, session_id))
    if title is None and path.exists():
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if saved_title is None and previous.get("custom_title") and isinstance(previous.get("title"), str):
                saved_title = previous["title"]
        except (OSError, ValueError, AttributeError):
            pass
    meta = SessionMeta(
        session_id=session_id,
        title=title if title is not None else saved_title if saved_title is not None else title_from_messages(messages),
        updated_at=time.time(),
        message_count=len(messages),
        model=model,
        provider=provider,
        preview=_last_assistant_preview(messages),
    )
    with Writer(cwd, session_id, model=model, provider=provider) as writer:
        if title is not None or saved_title is not None:
            _write_json_atomic(_title_metadata_path(cwd, session_id), {"title": meta.title})
        writer.snapshot(messages, meta.title)
        recorded_ts = writer._timestamp_floor
        recorded_model = writer._recorded_model
        recorded_provider = writer._recorded_provider
        explicitly_created = writer._explicitly_created
    store = _store_root(jsonl_path)
    if store is not None:
        try:
            file_size = jsonl_path.stat().st_size
            replay = _ArchiveReplay(keep_messages=True)
            replay.messages = list(messages)
            replay.count = len(messages)
            replay.last_valid = len(messages)
            replay.saved_title = meta.title
            replay.preview = meta.preview
            replay.updated = recorded_ts or meta.updated_at
            replay.model = recorded_model
            replay.provider = recorded_provider
            replay.explicitly_created = explicitly_created
            replay.offset = file_size
            _store_replay(store, session_id, jsonl_path, replay)
        except OSError:
            pass
    return SessionMeta(
        session_id=meta.session_id,
        title=meta.title,
        updated_at=recorded_ts or meta.updated_at,
        message_count=meta.message_count,
        model=recorded_model,
        provider=recorded_provider,
        preview=meta.preview,
        explicitly_created=explicitly_created,
    )


def rename_session(cwd: str | Path, session_id: str, title: str) -> str:
    title = " ".join(title.split())
    if not title or len(title) > TITLE_MAX_CHARS:
        raise ValueError(f"会话名称须为 1–{TITLE_MAX_CHARS} 个字符")
    jsonl_path = get_session_file_path(cwd, session_id)
    json_path = _session_json_path(cwd, session_id)
    if not jsonl_path.is_file() and not json_path.is_file():
        raise FileNotFoundError("会话不存在")
    if jsonl_path.is_file():
        _write_json_atomic(_title_metadata_path(cwd, session_id), {"title": title})
        with _META_MEMO_LOCK:
            _LOADED_META_CACHE.pop((str(jsonl_path), session_id), None)
    if json_path.is_file():
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("会话文件格式不正确")
        payload["title"] = title
        payload["custom_title"] = True
        _write_json_atomic(json_path, payload)
    return title


def record_session_model(cwd: str | Path, session_id: str, *, model: str, provider: str = "") -> bool:
    """把"这个会话用哪个模型"追加到档案里，不动消息体。

    模型选择是会话级的：切换下拉时立刻记下来，下次打开这个会话就能选回去，
    不必等到下一轮对话落盘。档案不存在时什么都不做——不能在磁盘上凭空造出
    一条空会话。返回是否真的写了。

    这里**不走 Writer**：它初始化时会把整份档案解析一遍（给 `_timestamp_floor`
    和 `_recorded_model` 用），而换模型是个点击动作，长会话上会被这份解析拖住。
    只读尾部一小段拿时间戳与当前模型就够，写入的内容和 Writer 的 metadata
    记录完全一致。
    """
    if not session_id:
        return False
    try:
        path = get_session_file_path(cwd, session_id)
    except ValueError:
        return False
    if not path.is_file():
        return False
    provider = provider or ""
    try:
        size = path.stat().st_size
        if not size:
            return False  # 空档案：等第一轮对话自己写，别留下没有消息的元数据。
        with path.open("rb") as handle:
            back = min(size, _MODEL_TAIL_BYTES)
            handle.seek(size - back)
            tail = handle.read().decode("utf-8", "replace")
    except OSError:
        return False
    lines = [line for line in tail.splitlines() if line.strip()]
    last = {}
    if lines:
        try:
            parsed = json.loads(lines[-1])
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            last = parsed
    if last.get("model") == model and (last.get("provider") or "") == provider:
        return False  # 档案里最后一条记的就是它，不必重复写。
    try:
        stamp = max(time.time(), float(last.get("ts") or 0) + .000001)
    except (TypeError, ValueError):
        stamp = time.time()
    record = {"model": model, "provider": provider, "type": "metadata", "ts": stamp}
    try:
        with path.open("ab") as handle:
            # 崩溃留下的半行先补个换行，否则新记录会和它粘成一条坏行。
            if tail and not tail.endswith("\n"):
                handle.write(b"\n")
            handle.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        return False
    return True


# 只读档案尾部这么多字节找最后一条记录：一条 metadata / 消息记录远小于它。
_MODEL_TAIL_BYTES = 64 * 1024


def export_session(cwd: str | Path, session_id: str, destination: str | Path, *, format: str = "markdown") -> Path:
    """Export a saved conversation in readable Markdown or lossless JSON.

    导出是会话离开本应用管辖范围的时刻：文件会被发给同事、放进工单、传到
    网盘。工具结果在进入历史时就已经脱敏，但**修复之前存下的历史**是明文，
    所以这里再过一遍，并把命中数写进文件本身——静默改写会让人以为原文如此。
    """
    meta, conversation = load_session(str(cwd), session_id)
    path = Path(destination)
    if format not in {"markdown", "json"}:
        raise ValueError("不支持的导出格式")
    # Never replace the underlying archive through the export dialog.
    if path.resolve().is_relative_to(sessions_dir(str(cwd)).resolve()):
        raise ValueError("请选择会话存储目录之外的导出位置")
    def _redact_json(value: Any) -> tuple[Any, int]:
        if isinstance(value, str):
            return redact(value)
        if isinstance(value, list):
            total = 0
            items = []
            for item in value:
                cleaned, count = _redact_json(item)
                items.append(cleaned)
                total += count
            return items, total
        if isinstance(value, dict):
            total = 0
            out = {}
            for key, item in value.items():
                cleaned, count = _redact_json(item)
                out[key] = cleaned
                total += count
            return out, total
        return value, 0

    hits = 0
    if format == "json":
        payload = {"id": session_id, "title": meta.title, "model": meta.model,
                   "provider": meta.provider,
                   "messages": [_message_to_dict(message) for message in conversation.messages()]}
        payload, hits = _redact_json(payload)
        if hits:
            payload["export_note"] = f"导出时已脱敏 {hits} 处疑似凭据；会话原始记录未改动。"
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    else:
        lines = [f"# {meta.title}", ""]
        for message in conversation.messages():
            if message.content.strip():
                lines.extend((f"## {'你' if message.role == 'user' else 'CodePulse'}", "", message.content, ""))
            for call in message.tool_uses:
                lines.extend((f"### 工具调用：{call.name}", "", "```json",
                              json.dumps(call.input, ensure_ascii=False, indent=2), "```", ""))
            for result in message.tool_results:
                lines.extend((f"### 工具结果：{result.tool_use_id}", "", "```text",
                              result.content, "```", ""))
        content = "\n".join(lines)
        content, hits = redact(content)
        if hits:
            note = f"导出时已脱敏 {hits} 处疑似凭据；会话原始记录未改动。"
            content = content.rstrip("\n") + f"\n\n> {note}\n"
    path.write_text(content, encoding="utf-8")
    if hits:
        import sys

        print(f"[session] warning: 导出时脱敏了 {hits} 处疑似凭据：{path}", file=sys.stderr)
    return path


def _messages_from_payload(records: object) -> list[Message]:
    """从 .json 会话的 messages 数组还原消息；坏条目跳过，不让单条坏数据炸掉恢复。"""
    if not isinstance(records, list):
        return []
    messages: list[Message] = []
    for d in records:
        try:
            if not isinstance(d, dict):
                continue
            messages.append(_valid_message(d))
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


def load_session(cwd: str, session_id: str) -> tuple[SessionMeta, Conversation]:
    """按 id 恢复会话。消息体完整还原，token 锚点置空（首轮估算稍偏，之后自校准）。"""
    jsonl_path = get_session_file_path(cwd, session_id)
    path = _session_json_path(cwd, session_id)
    meta, conversation = _read_session_archive(jsonl_path, path, session_id)
    # 累计用量是旁挂文件：老会话没有就保持 0，界面按「暂无缓存统计」处理。
    # 用 jsonl 的目录而不是旧版 `<id>.json` 的父目录——后者是 sessions 根。
    stats = _read_stats(jsonl_path.parent)
    usage = _valid_usage(stats.get("usage"))
    conversation.usage = usage if usage is not None else (0, 0, 0, 0)
    compactions = _valid_count(stats.get("compactions"))
    conversation.compactions = compactions if compactions is not None else 0
    conversation.last_input_tokens = _valid_count(stats.get("last_input"))
    archive_fp = _stat_fingerprint(jsonl_path)
    if archive_fp is not None:
        meta_fp = _stat_fingerprint(jsonl_path.with_name("metadata.json"))
        legacy_fp = _stat_fingerprint(path)
        mem_fp = (str(session_cache.cache_root() or ""), (archive_fp, meta_fp, legacy_fp))
        _remember_meta(cwd, session_id, replace(meta), mem_fp)
    return meta, conversation


def _read_session_archive(jsonl_path: Path, path: Path, session_id: str) -> tuple[SessionMeta, Conversation]:
    """JSONL 优先、旧版 .json 兜底：按更新时间取较新的那份。"""
    if jsonl_path.exists():
        current = _load_jsonl(jsonl_path, session_id)
        if path.exists():
            try:
                legacy = _load_legacy(path, session_id)
            except (OSError, ValueError, TypeError):
                _LOG.debug("读取旧版 JSON 会话兜底失败", exc_info=True)
            else:
                if legacy[0].updated_at > current[0].updated_at:
                    return legacy
        return current
    return _load_legacy(path, session_id)


def _load_legacy(path: Path, session_id: str) -> tuple[SessionMeta, Conversation]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("会话文件格式不正确")
    messages = _legacy_messages(payload)
    raw_ts = payload.get("updated_at")
    try:
        updated_at = float(raw_ts) if raw_ts is not None else 0.0
    except (TypeError, ValueError):
        updated_at = 0.0
    if not math.isfinite(updated_at) or updated_at < 0:
        updated_at = 0.0
    raw_title = payload.get("title")
    title = raw_title if isinstance(raw_title, str) and raw_title else "未命名会话"
    raw_id = payload.get("id")
    meta = SessionMeta(
        session_id=raw_id if isinstance(raw_id, str) and raw_id else session_id,
        title=title,
        updated_at=updated_at,
        message_count=len(messages),
        model=payload.get("model", "") if isinstance(payload.get("model"), str) else "",
        provider=payload.get("provider", "") if isinstance(payload.get("provider"), str) else "",
        preview=_last_assistant_preview(messages),
    )
    conversation = Conversation()
    conversation.history = messages
    legacy_usage = _valid_usage(payload.get("usage"))
    if legacy_usage is not None:
        conversation.usage = legacy_usage
    return meta, conversation


def _file_fingerprint(path: Path) -> tuple[int, int, int] | None:
    """A cheap cache key that changes when an archive or title sidecar changes."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _title_candidate(message: Message) -> str | None:
    if message.role != "user" or not message.content.strip():
        return None
    title = _title_text(message.content)
    return title[:TITLE_MAX_CHARS] + "…" if len(title) > TITLE_MAX_CHARS else title


# 首屏探针的读取窗口：从档案尾部倒着读，够首屏条数就停。
_PROBE_WINDOW_BYTES = 128 * 1024
# 倒着读的上限：尾部全是巨型记录时不再继续扩窗，按已读到的内容估计即可。
_PROBE_WINDOW_LIMIT = 8 * 1024 * 1024


def _probe_tail(path: Path, records: int, window: int) -> deque[Message]:
    """Newest messages found in the last ``window`` bytes of a JSONL archive.

    A snapshot/compact record replaces everything written before it, so the
    records that survive inside the window are the newest ones whether that
    replacement marker sits inside the window or before it.
    """
    size = path.stat().st_size
    start = max(0, size - window)
    with path.open("rb") as handle:
        handle.seek(start)
        blob = handle.read(size - start)
    lines = blob.split(b"\n")
    if start > 0:
        lines = lines[1:]  # The first piece is a partial line; the probe starts after it.
    tail: deque[Message] = deque(maxlen=records)
    for raw in lines:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict) or record.get("type") == "metadata":
            continue
        # 与 _ArchiveReplay.feed 同一口径：坏行跳过，不让探针比整档加载更脆。
        # （_valid_message 对非法/空消息是 raise，不是返回 None。）
        try:
            if record.get("type") in {"compact", "compact_boundary", "snapshot"}:
                tail.clear()
                replacement = record.get("messages")
                if isinstance(replacement, list):
                    for item in replacement:
                        tail.append(_valid_message(item))
                continue
            tail.append(_valid_message(record))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return tail


def first_screen_work(cwd: str | Path, session_id: str, *, records: int, structural: bool = False) -> int:
    """Estimate the render work a first page of the newest messages costs.

    The pager bounds the first screen by record count *and* by the shared
    character budget. Reproducing that same bound here is what makes this number
    equal to what the first screen will actually paint — a raw archive size
    cannot stand in for it, in either direction: a 21 MiB archive of one-line
    messages has a 12 K page, while a 177 KB archive whose newest record carries
    three 30 KB tool calls has a 90 K one.

    The archive is parsed record by record and only ``record_display_chars`` runs
    per message — no ``Conversation`` is built, no tool chain is validated. That
    keeps the probe cheap enough to run before every open.

    先读文件尾部：首屏画的是**最新**的那几条，更早的记录对"打开要多久"没有
    贡献。以前这里从头流式扫完整档，等于把即将在后台/内联执行的 `load_session`
    先预演一遍——一个 20 MB 的档案光探针就要几十毫秒，还跑在界面线程上。

    ``structural=True`` 时再加上首屏各条的 `record_render_overhead`（消息行、工具
    卡片、代码卡片、表格的建控件成本）。只供桌面端判断「要不要放后台」；
    分页切点与终端端口径仍是纯字符估算。
    """
    jsonl_path = get_session_file_path(str(cwd), session_id)
    if not jsonl_path.exists():
        # Legacy ``.json`` archives load whole; fall back to their size as a rough
        # proxy, since a single JSON document cannot be scanned incrementally.
        try:
            return _session_json_path(str(cwd), session_id).stat().st_size
        except OSError:
            return 0

    # Keep only the tail: a bounded deque holds the newest messages while the
    # window is grown backwards until it is full or the file runs out.
    tail: deque[Message] = deque(maxlen=records)
    window = _PROBE_WINDOW_BYTES
    while True:
        try:
            tail = _probe_tail(jsonl_path, records, window)
        except OSError:
            return 0
        if len(tail) >= records or window >= _PROBE_WINDOW_LIMIT:
            break
        if window >= jsonl_path.stat().st_size:
            break
        window *= 4
    # The count bound came from the deque; now apply the same character bound the
    # pager uses, walking the tail from newest to oldest.
    messages = list(tail)
    work, kept, overhead = 0, 0, 0
    for message in reversed(messages):
        cost = record_display_chars(message)
        if kept and work + cost > HISTORY_PAGE_CHARS:
            break
        work += cost
        kept += 1
        if structural:
            overhead += record_render_overhead(message)
    return work + overhead


def _load_jsonl_meta_only(path: Path, session_id: str) -> SessionMeta:
    """只读会话摘要元信息而不反序列化 Message 列表（供 Writer._init_after_open 复用）。"""
    store = _store_root(path)
    cached = _cached_replay(store, session_id, session_cache.META, path) if store is not None else None
    if cached is not None:
        replay, exact = cached
        if not exact:
            replay.feed_file(path, replay.offset)
        return replay.meta(path, session_id)
    replay = _ArchiveReplay(keep_messages=False)
    replay.feed_file(path)
    return replay.meta(path, session_id)


def _scan_jsonl_meta(path: Path, session_id: str) -> SessionMeta:
    """Read a listing summary without retaining the conversation, then cache it.

    A cold scan also lands in the on-disk meta cache, so the next process start
    lists this session without touching the archive again.
    """
    store = _store_root(path)
    before = session_cache.fingerprint(path)
    replay = _ArchiveReplay(keep_messages=False)
    replay.feed_file(path)
    if store is not None:
        _store_replay(store, session_id, path, replay, before)
    return replay.meta(path, session_id)


@lru_cache(maxsize=1024)
def _listed_jsonl_meta(archive: Path, session_id: str, fingerprint: tuple[Any, ...]) -> SessionMeta:
    # A listing needs only the summary. Reuse it until the archive, legacy
    # backup, or editable title changes; opening a session still loads afresh.
    #
    # 缓存键用**档案路径**而不是工程根：档案路径里带着客户端作用域，
    # 两个客户端在同一项目下的列表因此不会互相命中对方的摘要。
    store = _store_root(archive)
    current = _recall_loaded_meta(archive, session_id, fingerprint)
    if current is None:
        cached = _cached_replay(store, session_id, session_cache.META, archive) if store is not None else None
        if cached is not None:
            replay, exact = cached
            if not exact:
                start = replay.offset
                before = session_cache.fingerprint(archive)
                replay.feed_file(archive, start)
                if replay.offset - start >= _CACHE_REWRITE_BYTES and store is not None:
                    _store_replay(store, session_id, archive, replay, before)
            current = replay.meta(archive, session_id)
        else:
            current = _scan_jsonl_meta(archive, session_id)
    legacy_path = _legacy_json_beside(archive, session_id)
    if legacy_path is not None and legacy_path.exists():
        try:
            legacy = _load_legacy(legacy_path, session_id)[0]
        except (OSError, ValueError, TypeError):
            pass
        else:
            if legacy.updated_at > current.updated_at:
                return legacy
    return current


@lru_cache(maxsize=1024)
def _listed_legacy_meta(path: Path, fingerprint: tuple[int, int, int]) -> SessionMeta:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("会话文件格式不正确")
    messages = _legacy_messages(payload)
    raw_id = payload.get("id")
    session_id = raw_id if isinstance(raw_id, str) and raw_id else path.stem
    raw_title = payload.get("title")
    title = raw_title if isinstance(raw_title, str) and raw_title else "未命名会话"
    try:
        updated_at = float(payload.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0
    if not math.isfinite(updated_at) or updated_at < 0:
        updated_at = 0.0
    model_val = payload.get("model")
    provider_val = payload.get("provider")
    return SessionMeta(
        session_id=session_id,
        title=title,
        updated_at=updated_at,
        message_count=len(messages),
        model=model_val if isinstance(model_val, str) else "",
        provider=provider_val if isinstance(provider_val, str) else "",
        preview=_last_assistant_preview(messages),
    )


# Last full summary per session, keyed by ``(cwd, session_id)``.
#
# The listing cache above is keyed by the archive's *file fingerprint*, so it
# misses whenever the file changes — and the conversation that is open right now
# rewrites its archive on every message. Without this memory-backed copy the
# sidebar would re-scan that whole archive on each refresh, which is O(档案):
# measured 9.6 ms for 0.6 MiB, 93 ms for 29 MiB, 178 ms for 58.6 MiB.
#
# Only ``message_count`` and ``updated_at`` are refreshed from the live
# conversation (the only two fields an appended message can change); model,
# provider, size and ``explicitly_created`` keep the value the last real scan
# produced, so the sidebar reads exactly as it did before. The title is the one
# exception — see ``_live_title``.
_META_CACHE_LOCK = threading.RLock()
_LAST_META: dict[tuple[str, str], SessionMeta] = {}
_LAST_META_FINGERPRINT: dict[tuple[str, str], tuple[Any, ...]] = {}
_LAST_META_LIMIT = 4096


def _remember_meta(cwd: str, session_id: str, meta: SessionMeta, fingerprint: tuple[Any, ...] | None = None) -> SessionMeta:
    key = (str(cwd), session_id)
    with _META_CACHE_LOCK:
        _LAST_META.pop(key, None)
        _LAST_META[key] = meta
        if fingerprint is not None:
            _LAST_META_FINGERPRINT.pop(key, None)
            _LAST_META_FINGERPRINT[key] = fingerprint
        while len(_LAST_META) > _LAST_META_LIMIT:
            oldest = next(iter(_LAST_META))
            _LAST_META.pop(oldest, None)
            _LAST_META_FINGERPRINT.pop(oldest, None)
    return meta


def _get_remembered_meta(cwd: str, session_id: str, fingerprint: tuple[Any, ...] | None = None) -> SessionMeta | None:
    key = (str(cwd), session_id)
    with _META_CACHE_LOCK:
        meta = _LAST_META.get(key)
        if meta is None:
            return None
        if fingerprint is not None and _LAST_META_FINGERPRINT.get(key) != fingerprint:
            return None
        return meta


def _live_title(cwd: str, session_id: str, messages: list[Message], cached: str) -> str:
    """开着的会话，标题也必须跟着走。

    `_LAST_META` 只信任「上一次完整扫描」的标题，可空壳会话第一次被列出时档案里
    还没有任何消息，扫出来的就是「未命名会话」；此后它一直走 `live=` 分支，标题
    再也没有机会重算——用户发出第一条消息后，侧栏那一行就停在「未命名会话」，
    而顶栏早就显示成第一句话了。改名同理：override 写在 metadata.json 里，指纹
    缓存根本没机会去看它。
    """
    override = _read_title_override(_title_metadata_path(cwd, session_id))
    if override:
        return override
    if cached not in PLACEHOLDER_TITLES:
        return cached
    candidate = title_from_messages(messages)
    return candidate if candidate not in PLACEHOLDER_TITLES else cached


def _live_meta(cwd: str, session_id: str, messages: list[Message]) -> SessionMeta:
    """Summarise an open conversation without re-reading its archive."""
    meta = _get_remembered_meta(cwd, session_id)
    if meta is None:
        # Never listed before (rare): pay one scan, then reuse it from here on.
        path = get_session_file_path(str(cwd), session_id)
        meta = _scan_jsonl_meta(path, session_id)
    updated = max((float(m.created_at) for m in messages if m.created_at), default=0.0)
    preview = _last_assistant_preview(messages) or meta.preview
    return _remember_meta(cwd, session_id, replace(
        meta, title=_live_title(cwd, session_id, messages, meta.title),
        message_count=len(messages), updated_at=updated or meta.updated_at,
        preview=preview))


def _stat_fingerprint(path: str | Path) -> tuple[int, int, int] | None:
    """Path-string fast path matching `_file_fingerprint` without extra Path construction."""
    try:
        stat_result = os.stat(path)
    except FileNotFoundError:
        return None
    return stat_result.st_mtime_ns, stat_result.st_ctime_ns, stat_result.st_size


def _fast_jsonl_meta_preview(archive: Path, session_id: str, size: int) -> SessionMeta:
    """Read only head and tail slices of a large uncached archive for instant listing."""
    head_bytes = 16 * 1024
    tail_bytes = 8 * 1024
    replay = _ArchiveReplay(keep_messages=False)
    try:
        with archive.open("rb") as handle:
            first_line = handle.readline(256 * 1024)
            pos = handle.tell()
            if first_line:
                if first_line.endswith(b"\n"):
                    replay.feed(first_line)
                else:
                    # Single giant line (> 256 KiB): extract title without full parse.
                    match = re.search(rb'"content"\s*:\s*"([^"\\]{1,120})"', first_line)
                    if match:
                        replay.fallback_title = match.group(1).decode("utf-8", errors="replace")
                if pos < head_bytes and not replay.original_seen:
                    rest = handle.read(head_bytes - pos)
                    for raw in rest.splitlines():
                        replay.feed(raw)
                        if replay.original_seen and replay.explicitly_created:
                            break
                    pos = handle.tell()
            if size > pos:
                start = max(pos, size - tail_bytes)
                handle.seek(start)
                tail = handle.read(size - start)
                lines = tail.splitlines()
                if start > pos and lines:
                    lines = lines[1:]
                tail_lines = [raw for raw in lines if raw.strip()][-3:]
                for raw in tail_lines:
                    replay.feed(raw)
    except OSError:
        _LOG.debug("快速预览扫描大 JSONL 会话失败: %s", archive, exc_info=True)
    stat = archive.stat()
    title = (_read_title_override(archive.with_name("metadata.json")) or replay.saved_title
             or replay.fallback_title or "未命名会话")
    return SessionMeta(
        session_id,
        title,
        replay.updated or stat.st_mtime,
        max(1, replay.last_valid) if size > 0 else 0,
        replay.model,
        replay.provider,
        stat.st_size,
        replay.explicitly_created or bool(size),
        replay.preview,
    )


def _meta_from_cache_hit(
    store: str | None,
    archive: Path,
    session_id: str,
    hit: session_cache.Hit,
) -> SessionMeta | None:
    """Materialize ``SessionMeta`` from a pre-read cache ``Hit`` without re-reading disk."""
    try:
        replay = _ArchiveReplay.from_cache(hit.payload, keep_messages=False)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    replay.offset = hit.offset
    if not hit.exact:
        start = replay.offset
        before = session_cache.fingerprint(archive)
        replay.feed_file(archive, start)
        if replay.offset - start >= _CACHE_REWRITE_BYTES and store is not None:
            _store_replay(store, session_id, archive, replay, before)
    current = replay.meta(archive, session_id)
    legacy_path = _legacy_json_beside(archive, session_id)
    if legacy_path is not None and legacy_path.exists():
        try:
            legacy = _load_legacy(legacy_path, session_id)[0]
        except (OSError, ValueError, TypeError):
            pass
        else:
            if legacy.updated_at > current.updated_at:
                return legacy
    return current


def warm_jsonl_meta(cwd: str, archive: Path, session_id: str, fingerprint: tuple[Any, ...]) -> SessionMeta:
    """Warm on-disk metadata cache and in-memory fingerprint index in a worker thread."""
    meta = replace(_listed_jsonl_meta(archive, session_id, fingerprint))
    mem_fingerprint = (str(session_cache.cache_root() or ""), fingerprint)
    return _remember_meta(cwd, session_id, meta, mem_fingerprint)


def list_sessions(
    cwd: str,
    *,
    live: dict[str, list[Message]] | None = None,
    fast_uncached_bytes: int | None = None,
    deferred: list[tuple[Path, str, tuple[Any, ...]]] | None = None,
) -> list[SessionMeta]:
    """列出**本客户端**在当前项目下的会话，updated_at 从新到旧；坏文件静默跳过。

    ``live`` 是「此刻正开着的会话」的 {session_id: 内存中的消息}。这类会话的档案
    每写一条消息就变，指纹缓存必然落空——传入后改用内存摘要，避免每次刷新重扫
    整个档案（见 ``_LAST_META``）。

    只扫 ``sessions_dir(cwd)``：终端看 ``sessions/``，桌面端看
    ``sessions/desktop/``，两端的记录因此互不出现。
    """
    directory = sessions_dir(cwd)
    try:
        scanner = os.scandir(directory)
    except (FileNotFoundError, NotADirectoryError, OSError):
        return []
    session_dirs: list[tuple[str, str]] = []
    legacy_files: dict[str, tuple[str, tuple[int, int, int] | None]] = {}
    with scanner:
        for entry in scanner:
            name = entry.name
            try:
                entry_path = Path(entry.path)
                if _is_reparse_or_symlink(entry_path) or not entry_path.resolve().is_relative_to(directory):
                    continue
                if entry.is_dir(follow_symlinks=False) and re.fullmatch(r"[A-Za-z0-9_-]+", name):
                    session_dirs.append((name, entry.path))
                elif name.endswith(".json") and entry.is_file(follow_symlinks=False):
                    stem = name[:-5]
                    try:
                        st = entry.stat()
                        fp: tuple[int, int, int] | None = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                    except OSError:
                        fp = None
                    legacy_files[stem] = (entry.path, fp)
            except OSError:
                continue
    if not session_dirs and not legacy_files:
        return []
    store_root = _store_root(directory / "__" / "conversation.jsonl")
    cache_dir_key = str(session_cache.cache_root() or "")
    metas: list[SessionMeta] = []
    for session_id, dir_path in session_dirs:
        archive_str = os.path.join(dir_path, "conversation.jsonl")
        try:
            archive_fp = _stat_fingerprint(archive_str)
            if archive_fp is None:
                continue
            messages = live.get(session_id) if live else None
            meta_str = os.path.join(dir_path, "metadata.json")
            meta_fp: tuple[int, int, int] | None = None
            if messages is not None:
                meta = _live_meta(cwd, session_id, messages)
            else:
                meta_fp = _stat_fingerprint(meta_str)
                legacy_entry = legacy_files.get(session_id)
                legacy_fp = legacy_entry[1] if legacy_entry is not None else None
                fingerprint = (archive_fp, meta_fp, legacy_fp)
                mem_fingerprint = (cache_dir_key, fingerprint)
                remembered = _get_remembered_meta(cwd, session_id, mem_fingerprint)
                if remembered is not None:
                    meta = replace(remembered)
                else:
                    archive_path = Path(archive_str)
                    if fast_uncached_bytes is not None and archive_fp[2] >= fast_uncached_bytes:
                        hit = (
                            session_cache.read(store_root, session_id, session_cache.META, archive_path)
                            if store_root is not None
                            else None
                        )
                        if hit is None or (not hit.exact and (archive_fp[2] - hit.offset) >= fast_uncached_bytes):
                            meta = _fast_jsonl_meta_preview(archive_path, session_id, archive_fp[2])
                            if deferred is not None:
                                deferred.append((archive_path, session_id, fingerprint))
                        else:
                            built = _meta_from_cache_hit(store_root, archive_path, session_id, hit)
                            if built is None:
                                built = replace(_listed_jsonl_meta(archive_path, session_id, fingerprint))
                            meta = _remember_meta(cwd, session_id, built, mem_fingerprint)
                    else:
                        meta = _remember_meta(
                            cwd,
                            session_id,
                            replace(_listed_jsonl_meta(archive_path, session_id, fingerprint)),
                            mem_fingerprint,
                        )
            if meta.message_count or meta.explicitly_created or (
                (messages is not None or meta_fp is not None) and _read_title_override(Path(meta_str))
            ):
                metas.append(meta)
        except (OSError, ValueError):
            continue
    jsonl_ids = {m.session_id for m in metas}
    for stem, (legacy_path_str, legacy_fp_item) in legacy_files.items():
        if stem in jsonl_ids or legacy_fp_item is None:
            continue
        try:
            metas.append(replace(_listed_legacy_meta(Path(legacy_path_str), legacy_fp_item)))
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            continue
    metas.sort(key=lambda m: m.updated_at, reverse=True)
    return metas


# 删除一个会话目录要重试几次、间隔多久。目录里除了 conversation.jsonl 还有
# file-history/（检查点消息、备份），Windows 上任何一处被占用都会让整棵树删不掉。
DELETE_ATTEMPTS = 4
DELETE_BACKOFF = .05
_LOCK_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EBUSY, errno.ENOTEMPTY})
_WIN_LOCK_CODES = frozenset({5, 32, 33})  # ERROR_ACCESS_DENIED / SHARING_VIOLATION / LOCK_VIOLATION


def _is_share_conflict(exc: OSError) -> bool:
    return exc.errno in _LOCK_ERRNOS or getattr(exc, "winerror", None) in _WIN_LOCK_CODES


def _remove_tree(directory: Path) -> None:
    """递归删除会话目录；对**瞬时**占用退避重试，权限/占用一直存在则照常抛出。

    这里只兜「别处刚扫了一下」这一档：本进程自己握着的句柄不可能在这里解开，
    必须由持有者（``SessionController``/``Writer``）先关（见 ``delete_session``）。
    """
    for attempt in range(DELETE_ATTEMPTS):
        try:
            shutil.rmtree(directory)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt + 1 >= DELETE_ATTEMPTS or not _is_share_conflict(exc):
                raise
            time.sleep(DELETE_BACKOFF * (2 ** attempt))


def delete_session(cwd: str, session_id: str) -> bool:
    """删掉会话目录（含 file-history）与旧版单文件 ``<id>.json``。

    **调用方必须先放开自己手里的写句柄**：``Writer`` 用 ``open("ab")`` 常开
    ``conversation.jsonl``，Windows 不允许删除仍被打开的文件，``rmtree`` 会抛
    ``PermissionError [WinError 32]``——画面上的「删除失败：另一个程序正在使用
    此文件」就是它。桌面端因此在删当前会话前先 ``session_controller.close()``
    （只放句柄、不换身份），删成功后才 ``new_chat()``；这里的重试只负责杀软/
    索引器那类瞬时占用。
    """
    json_path = _session_json_path(cwd, session_id)  # Validate before building deletion targets.
    removed = False
    directory = get_session_file_path(cwd, session_id).parent
    if directory.exists():
        _remove_tree(directory)
        removed = True
    with _META_MEMO_LOCK:
        _LOADED_META_CACHE.pop((str(directory / "conversation.jsonl"), session_id), None)
    with _META_CACHE_LOCK:
        key = (str(cwd), session_id)
        _LAST_META.pop(key, None)
        _LAST_META_FINGERPRINT.pop(key, None)
    try:
        json_path.unlink()
        removed = True
    except FileNotFoundError:
        pass
    except OSError:
        _LOG.debug("删除旧版 JSON 会话失败: %s", json_path, exc_info=True)
    if removed:
        session_cache.forget(str(sessions_dir(cwd)), session_id)
    return removed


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
