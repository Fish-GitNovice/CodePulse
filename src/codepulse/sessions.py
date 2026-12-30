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
import stat
import threading
from collections import deque
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

from . import session_cache
from .conversation import Conversation, UsageAnchor
from .history_window import HISTORY_PAGE_CHARS, record_display_chars, record_render_overhead
from .llm import Message, ToolResultBlock
from .mutations import file_lock, path_lock, win_long_path
from .secret_guard import redact
from .sessions_codec import (
    TITLE_MAX_CHARS as TITLE_MAX_CHARS,
    PREVIEW_MAX_CHARS as PREVIEW_MAX_CHARS,
    PLACEHOLDER_TITLES as PLACEHOLDER_TITLES,
    SessionMeta as SessionMeta,
    _preview_text as _preview_text,
    _last_assistant_preview as _last_assistant_preview,
    _read_title_override_cached as _read_title_override_cached,
    _read_title_override as _read_title_override,
    _write_json_atomic as _write_json_atomic,
    _valid_message as _valid_message,
    rebuild_from_session as rebuild_from_session,
    _DEFERRED_CACHE_LOCAL as _DEFERRED_CACHE_LOCAL,
    defer_cache_writes as defer_cache_writes,
    flush_deferred_cache_writes as flush_deferred_cache_writes,
    _remember_loaded_meta as _remember_loaded_meta,
    _recall_loaded_meta as _recall_loaded_meta,
    _CACHE_REWRITE_BYTES as _CACHE_REWRITE_BYTES,
    _store_root as _store_root,
    _cached_replay as _cached_replay,
    _MAX_STATE_CACHE_BYTES as _MAX_STATE_CACHE_BYTES,
    _MAX_COMPACT_STATE_CACHE_BYTES as _MAX_COMPACT_STATE_CACHE_BYTES,
    _META_MEMO_LOCK as _META_MEMO_LOCK,
    _LOADED_META_CACHE as _LOADED_META_CACHE,
    _replay_state_exceeds_cache_limit as _replay_state_exceeds_cache_limit,
    _compact_state_exceeds_budget as _compact_state_exceeds_budget,
    _store_replay as _store_replay,
    _REPLACE_MARKERS as _REPLACE_MARKERS,
    _REVERSE_SCAN_CHUNK as _REVERSE_SCAN_CHUNK,
    _read_line_from as _read_line_from,
    _find_last_replace_pos as _find_last_replace_pos,
    _ArchiveReplay as _ArchiveReplay,
    _title_text as _title_text,
    title_from_messages as title_from_messages,
    _valid_usage as _valid_usage,
    _valid_count as _valid_count,
    USAGE_FILE_NAME as USAGE_FILE_NAME,
    read_usage as read_usage,
    read_compactions as read_compactions,
    read_last_input as read_last_input,
    write_usage as write_usage,
    write_compactions as write_compactions,
    _read_stats as _read_stats,
    _write_stats as _write_stats,
    _message_to_dict as _message_to_dict,
    _message_from_dict as _message_from_dict,
    _messages_from_payload as _messages_from_payload,
    _legacy_messages as _legacy_messages,
    _title_candidate as _title_candidate,
    _stat_fingerprint as _stat_fingerprint,
    time_ago as time_ago,
)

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
# ── 客户端作用域 ──────────────────────────────────────────────────────────
#
# 一个进程就是一个客户端，作用域在入口处设定一次（终端 `cli.main` / TUI 的
# `CodePulseApp.__init__` 设 terminal，桌面端 `desktop_glass.main` /
# `SilverDesktopApp.__init__` 设 desktop）。所有路径函数都从
# `sessions_dir()` 取根，因此**不必逐个调用点传参**；需要显式区分时
# （测试、迁移工具）可以给 `client=` 传值。
CLIENT_TERMINAL = "terminal"
CLIENT_DESKTOP = "desktop"
CLIENT_WEB = "web"
CLIENTS = (CLIENT_TERMINAL, CLIENT_DESKTOP, CLIENT_WEB)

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





def sessions_dir(
    cwd: str | Path,
    client: str | None = None,
    *,
    user_id: str | None = None,
    tenant_id: str | None = None,
) -> Path:
    """本客户端（及可选用户作用域）的会话存储根：<cwd>/.codepulse/sessions[/<client>][/u/<hash>]。

    终端沿用 `sessions/`（历史档案原地可用），桌面端落在 `sessions/desktop/`。
    绑定 ``UserScope`` 后追加 `u/<scope_hash>`，不同账号互不可见。
    """
    from .user_scope import resolve_user_key, scope_hash

    root = Path(cwd) / ".codepulse" / "sessions"
    name = normalize_client(client)
    base = root if name == CLIENT_TERMINAL else root / name
    tid, uid = resolve_user_key(user_id=user_id, tenant_id=tenant_id)
    if uid:
        return base / "u" / scope_hash(tid, uid)
    return base


def new_session_id() -> str:
    """时间戳前缀 + UUID：文件名按创建时间排序，并避免新任务 ID 碰撞。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex}"


def _is_reparse_or_symlink(path: Path) -> bool:
    io_path = win_long_path(path)
    return io_path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(io_path))


# Windows 重解析点里「名字替代」这一类的标志位：符号链接、junction/挂载点、WSL 链接。
# 这类条目的名字只是指向别处的入口，不是它自己的数据；云文件占位、去重等重解析点
# 没有这一位，仍按普通文件对待。
_REPARSE_NAME_SURROGATE = 0x20000000


def _scanned_entry_is_link(entry: os.DirEntry[str]) -> bool:
    """:func:`_is_reparse_or_symlink` 的目录扫描版，不额外解析路径。

    ``list_sessions`` 每次刷新都要过一遍整个会话目录，逐条 ``Path.resolve()`` 是这段
    最贵的一步（约占单条开销的三分之二）。Windows 上 ``DirEntry.stat`` 直接复用
    ``FindNextFile`` 已经带回的属性，判定不多花一次系统调用。
    """
    if os.name != "nt":
        return entry.is_symlink()
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0) & _REPARSE_NAME_SURROGATE)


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
    if win_long_path(path).is_symlink() and not path.resolve().is_relative_to(session_file.parent):
        raise ValueError("会话路径超出项目范围")
    return path


def has_title_override(cwd: str | Path, session_id: str) -> bool:
    """Return whether *session_id* carries an explicit user-renamed title."""
    try:
        return bool(_read_title_override(_title_metadata_path(cwd, session_id)))
    except ValueError:
        return False


def forget_session_meta(cwd: str | Path, session_id: str) -> None:
    """Drop cached listing metadata for *session_id* after history rewind."""
    if not session_id:
        return
    try:
        archive = get_session_file_path(cwd, session_id)
    except ValueError:
        archive = None
    if archive is not None:
        with _META_MEMO_LOCK:
            _LOADED_META_CACHE.pop((str(archive), session_id), None)
    with _META_CACHE_LOCK:
        for base in {str(cwd), str(Path(cwd).resolve())}:
            key = (current_client(), base, session_id)
            _LAST_META.pop(key, None)
            _LAST_META_FINGERPRINT.pop(key, None)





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
        # Serialize migration and tail repair with appenders in other windows.
        with file_lock(self.path):
            self._open_archive(cwd, session_id, model, provider)

    def _open_archive(self, cwd: str | Path, session_id: str | None, model: str, provider: str) -> None:
        # Migration happens before opening the writer. Keep the legacy file as
        # a backup, but seed the log from it if it contains the newest history.
        legacy = None
        io_path = win_long_path(self.path)
        if session_id is not None:
            legacy_path = _session_json_path(cwd, session_id)
            if win_long_path(legacy_path).exists():
                try:
                    legacy = _load_legacy(legacy_path, session_id)
                except (OSError, ValueError, TypeError):
                    if not io_path.exists():
                        raise
                if legacy is not None and io_path.exists() and _load_jsonl(self.path, session_id, cache_write=False)[0].updated_at >= legacy[0].updated_at:
                    legacy = None
        win_long_path(self.path.parent).mkdir(parents=True, exist_ok=True)
        _warn_sync_folder(self.path.parent)
        self._lock = threading.RLock()
        self._dirty_sync = False
        self.had_records = False
        #: 上一次写进旁挂文件的累计用量，用来去重（见 `save_usage`）。
        self._recorded_usage: tuple[int, int, int, int] | None = None
        #: 上一次写进旁挂文件的压缩次数，同样用来去重。
        self._recorded_compactions: int | None = None
        self._file = io_path.open("ab")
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
            self._needs_recovery = False
            try:
                if self._recorded_usage is None and any(conversation.usage):
                    self.save_usage(conversation.usage)
                self._write({"type": "snapshot", "messages": [_message_to_dict(m) for m in conversation.messages()],
                             "title": metadata.title, "model": metadata.model, "provider": metadata.provider},
                            timestamp=max(time.time(), metadata.updated_at + .000001))
            except BaseException:
                self.close()
                raise
        if not self.had_records:
            _maybe_prune_sessions_from_env(cwd, keep_session_id=self.session_id)

    def _init_after_open(self, model: str, provider: str) -> None:
        self.model, self.provider = model, provider
        io_path = win_long_path(self.path)
        size = io_path.stat().st_size
        self.had_records = bool(size)
        stored = _load_jsonl_meta_only(self.path, self.session_id) if size else None
        stats = _read_stats(self.path.parent)
        self._recorded_usage = _valid_usage(stats.get("usage"))
        self._recorded_compactions = _valid_count(stats.get("compactions")) or 0
        self._recorded_last_input = _valid_count(stats.get("last_input"))
        self._recorded_context = stats.get("context_anchor")
        self._timestamp_floor = stored.updated_at if stored is not None else 0.0
        self._recorded_model = stored.model if stored is not None else ""
        self._recorded_provider = stored.provider if stored is not None else ""
        self._explicitly_created = stored.explicitly_created if stored is not None else False
        self._needs_recovery = bool(stored and stored.needs_recovery)
        # A long-lived writer may outlive a cancelled tool call. Track new
        # chains locally so successful tools never require an archive reload.
        self._chain = _ArchiveReplay(keep_messages=False)
        # A truncated crash tail must not consume the first record appended on resume.
        if size:
            with io_path.open("rb") as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    self._file.write(b"\n")
                    self._file.flush()
                    os.fsync(self._file.fileno())

    def _write(self, record: dict[str, Any], *, timestamp: float | None = None, sync: bool = True) -> bytes | None:
        with self._lock, file_lock(self.path):
            return self._write_locked(record, timestamp=timestamp, sync=sync)

    def _write_locked(self, record: dict[str, Any], *, timestamp: float | None = None, sync: bool = True) -> bytes | None:
        """Write while the caller holds both the writer and archive file locks."""
        if self._file.closed:
            raise RuntimeError("会话归档写入器已关闭，无法继续写入")
        stamp = max(time.time() if timestamp is None else timestamp, self._timestamp_floor + .000001)
        record = {"model": self.model, "provider": self.provider, **record, "ts": stamp}
        encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        self._file.write(encoded)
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
        return encoded

    def append(self, message: Message, model: str | None = None, is_first: bool = False, *, sync: bool = False) -> None:
        with self._lock, file_lock(self.path):
            if model is not None:
                self.model = model
            if (self._needs_recovery or self._chain.pending or self._chain.stopped) and not message.tool_results:
                # A partial set of tool results may still leave an incomplete chain.
                # Keep the raw log intact and commit a clean boundary on resume.
                before = session_cache.fingerprint(self.path)
                meta, recovered = _load_jsonl(self.path, self.session_id, cache_write=False)
                if before is None or before != session_cache.fingerprint(self.path):
                    raise OSError("恢复期间会话已变化，请重新加载")
                if meta.needs_recovery:
                    self.replace_all(recovered.messages())
                self._needs_recovery = False
            self._write_locked(_message_to_dict(message), sync=sync)
            if message.tool_uses or message.tool_results:
                self._chain._accept(message)

    def patch(self, update: tuple[int, int, str, dict[str, Any]]) -> None:
        index, count, role, changes = update
        self._write({"type": "metadata", "index": index, "count": count,
                     "target_role": role, "patch": changes})

    def replace_all(self, messages: list[Message]) -> None:
        # Unlike marker + N writes, a crash cannot restore a half-written replacement.
        with self._lock:
            self._write({"type": "compact", "messages": [_message_to_dict(m) for m in messages]})
            self._reset_chain(messages)

    def _reset_chain(self, messages: list[Message]) -> None:
        self._needs_recovery = False
        self._chain = _ArchiveReplay(keep_messages=False)
        for message in messages:
            if self._chain.pending or message.tool_uses or message.tool_results:
                self._chain._accept(message)
                if self._chain.stopped:
                    break

    def snapshot(self, messages: list[Message], title: str, *, replay: _ArchiveReplay | None = None,
                 rollback_on_failure: bool = False) -> None:
        """One durable record replaces the view without truncating the log."""
        with self._lock, file_lock(self.path):
            # Another writer can append after this handle was opened.
            start = self._file.seek(0, os.SEEK_END) if rollback_on_failure or replay is not None else 0
            record = {"type": "snapshot", "messages": [_message_to_dict(m) for m in messages], "title": title}
            try:
                encoded = self._write_locked(record)
            except OSError:
                if not rollback_on_failure:
                    # Ordinary snapshots remain dirty until the next flush.
                    raise
                # A failed flush may have published a complete JSON line. Keep
                # the archive lock until the old end is restored as well.
                try:
                    self._file.truncate(start)
                    self._file.flush()
                    os.fsync(self._file.fileno())
                    self._dirty_sync = False
                except OSError as exc:
                    raise OSError("会话保存失败，无法确认归档回退结果，请核对 " + str(self.path)) from exc
                raise
            self._reset_chain(messages)
            if replay is not None and encoded is not None:
                # Validate the exact serialized bytes without re-opening a large archive.
                replay.feed(encoded)
                replay.offset = start + len(encoded)
                replay.last_replace_pos = start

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
        with self._lock:
            if self._file.closed or clean is None or clean == self._recorded_usage:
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
        with self._lock:
            if self._file.closed or clean is None or clean == self._recorded_compactions:
                return
            try:
                write_compactions(self.path.parent, clean)
            except OSError:
                return  # 统计写不进去不该影响对话本身。
            self._recorded_compactions = clean

    def save_stats(self, *, usage: object = None, compactions: object = None, last_input: object = None,
                   conversation: Conversation | None = None) -> None:
        """一次原子写同时更新用量、最近单步非缓存输入与压缩次数，避免多次读盘与 fsync。"""
        clean_usage = _valid_usage(tuple(usage) if isinstance(usage, (list, tuple)) else None) if usage is not None else None
        clean_comp = _valid_count(compactions) if compactions is not None else None
        clean_last = _valid_count(last_input) if last_input is not None else None
        context = None
        with self._lock:
            if self._file.closed:
                return
            write_u = clean_usage if (clean_usage is not None and clean_usage != self._recorded_usage) else None
            write_c = clean_comp if (clean_comp is not None and clean_comp != self._recorded_compactions) else None
            write_l = clean_last if (clean_last is not None and clean_last != getattr(self, "_recorded_last_input", None)) else None
            if conversation is not None:
                anchor = conversation.usage_anchor()
                if anchor.input_tokens is not None and anchor.raw_units is not None:
                    fingerprint = _stat_fingerprint(self.path)
                    if fingerprint is not None:
                        context = dict(asdict(anchor), fingerprint=list(fingerprint), count=len(conversation.history))
                        if context == self._recorded_context:
                            context = None
            if write_u is None and write_c is None and write_l is None and context is None:
                return
            try:
                _write_stats(self.path.parent, usage=write_u, compactions=write_c, last_input=write_l,
                             context_anchor=context)
            except OSError:
                return
            if context is not None:
                self._recorded_context = context
            if write_u is not None:
                self._recorded_usage = write_u
            if write_c is not None:
                self._recorded_compactions = write_c
            if write_l is not None:
                self._recorded_last_input = write_l

    def local_write_busy(self) -> bool:
        """Advisory only. Actual appends always take both locks again."""
        lock = path_lock(self.path)
        if not lock.acquire(blocking=False):
            return True
        lock.release()
        return False

    def wait_for_local_write(self, cancelled: threading.Event) -> bool:
        lock = path_lock(self.path)
        deadline = time.monotonic() + 30.
        while not cancelled.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if lock.acquire(timeout=min(.1, remaining)):
                lock.release()
                return not cancelled.is_set()
        return False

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









def _load_jsonl(path: Path, session_id: str, *, cache_write: bool = True) -> tuple[SessionMeta, Conversation]:
    """按 JSONL 恢复会话；磁盘缓存命中时只解析「上次之后」的尾部。

    缓存（`session_cache`）只影响速度，不影响口径：完整解析与增量解析必须得到
    同一份结果，校验不过就整档重读。`cache_write=False` 供 Writer 初始化这类
    「只要摘要、且跑在界面线程」的调用方使用，避免把大档案的缓存写进交互路径。
    """
    defer = bool(getattr(_DEFERRED_CACHE_LOCAL, "defer", False))
    pending = getattr(_DEFERRED_CACHE_LOCAL, "pending", None)
    store = _store_root(path)
    # Associate a parsed view only with the revision observed before reading.
    # A concurrent append must invalidate the view, even if stats load slowly.
    before = session_cache.fingerprint(path)
    cached = _cached_replay(store, session_id, session_cache.STATE, path) if store is not None else None
    if cached is not None:
        replay, exact = cached
        start = replay.offset
        if not exact:
            replay.feed_file(path, start)
        should_cache = not exact and replay.offset - start >= _CACHE_REWRITE_BYTES
    else:
        replay = _ArchiveReplay()
        if store is not None:
            meta_hit = session_cache.read(store, session_id, session_cache.META, path)
            if meta_hit is not None:
                raw_rpos = meta_hit.payload.get("replace_pos")
                if isinstance(raw_rpos, int) and -1 <= raw_rpos < meta_hit.offset:
                    replay._known_replace_pos = raw_rpos
                    replay._known_replace_upto = meta_hit.offset
        replay.feed_file(path)
        should_cache = True
    conv = Conversation(replay.messages)
    if replay.unit_entries is not None:
        conv._hydrate_unit_cache(replay.unit_entries)
    if should_cache and store is not None and cache_write:
        replay.unit_source = conv
        if defer and pending is not None:
            replay.detach_for_cache()
            pending.append((store, session_id, path, replay, before))
        else:
            _store_replay(store, session_id, path, replay, before)
    meta = replay.meta(path, session_id)
    _remember_loaded_meta(path, session_id, before, meta)
    return meta, conv

# 尾部攒到这个字节数才回写磁盘缓存：小追加不值得每次打开都重写大缓存。



# Beyond this estimated post-compact state size, JSONL reverse-scan replay is
# faster than writing/re-parsing a huge `state.json` blob on the GIL, while
# META still caches the session summary in <1ms.








def mark_session_opened(cwd: str | Path, session_id: str) -> None:
    """Protect a resumed terminal transcript even when no new text is sent."""
    try:
        archive = get_session_file_path(cwd, session_id)
        if win_long_path(archive).is_file():
            win_long_path(archive.with_name(".last-opened")).touch()
    except (OSError, ValueError):
        pass  # Read-only archives must remain usable.


def restore_expired_session(cwd: str | Path, session_id: str) -> bool:
    """Restore an explicitly archived session without replacing a newer one."""
    if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4,32}", session_id):
        return False
    root = sessions_dir(cwd)
    entry = root / ".expired" / session_id
    archive = entry / "conversation.jsonl"
    target = root / session_id
    try:
        if (_is_reparse_or_symlink(entry.parent) or _is_reparse_or_symlink(entry)
                or _is_reparse_or_symlink(archive) or not win_long_path(archive).is_file()
                or win_long_path(target).exists() or _is_reparse_or_symlink(target)
                or win_long_path(_session_json_path(cwd, session_id)).exists()):
            return False
        win_long_path(entry, force=True).rename(win_long_path(target, force=True))
        mark_session_opened(cwd, session_id)
        return True
    except (OSError, ValueError):
        return False


def clean_expired_sessions(cwd: str | Path, *, max_age_days: int | None = None,
                           current_session: str | None = None, preview: bool = False) -> list[str]:
    """Explicit maintenance only. Never expire recovery data or active archives."""
    if max_age_days is None or max_age_days <= 0:
        return []
    directory = sessions_dir(str(cwd))
    resolved_dir = directory.resolve()
    io_dir = win_long_path(directory)
    removed: list[str] = []
    if not io_dir.exists():
        return removed
    try:
        with os.scandir(io_dir) as it:
            names = [item.name for item in it]
    except OSError:
        return removed
    for name in names:
        entry = directory / name
        io_entry = win_long_path(entry)
        if name == current_session or not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4,32}", name) or not io_entry.is_dir() or io_entry.is_symlink():
            continue
        try:
            created = time.mktime(time.strptime(name[:15], "%Y%m%d-%H%M%S"))
            archive = win_long_path(entry / "conversation.jsonl")
            modified = archive.stat().st_mtime if archive.exists() else io_entry.stat().st_mtime
            if time.time() - max(created, modified) <= max_age_days * 86400:
                continue
            if not entry.resolve().is_relative_to(resolved_dir):
                continue
            if (_is_reparse_or_symlink(entry) or not archive.is_file()
                    or _is_reparse_or_symlink(entry / "conversation.jsonl")
                    or win_long_path(_session_json_path(cwd, name)).exists()):
                continue
            # Do not silently discard user material stored beside the transcript.
            if any(child.is_dir() or child.name in {'checkpoints.json', 'metadata.json', '.pinned'}
                   or (child.name != 'conversation.jsonl'
                       and time.time() - child.stat().st_mtime <= max_age_days * 86400)
                   for child in io_entry.iterdir()):
                continue
            # Keep recovery material in this client domain, outside the session
            # listing. Renaming on the same volume keeps the archive intact.
            trash = win_long_path(directory / ".expired", force=True)
            target = trash / name
            if target.exists() or _is_reparse_or_symlink(directory / ".expired"):
                continue
            if preview:
                removed.append(name)
                continue
            trash.mkdir(exist_ok=True)
            io_entry.rename(target)
            session_cache.forget(str(directory), name)
            removed.append(name)
        except (OSError, ValueError):
            continue
    return removed






#: 累计用量旁挂文件。放在会话目录里、但**不写进** conversation.jsonl：
#: 档案版本指纹同时用来判断「切回会话时能不能复用展开态」，往里加记录会让
#: 每次统计更新都把缓存判成过期。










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
    win_long_path(directory).mkdir(parents=True, exist_ok=True)
    messages = conversation.messages()
    path = _session_json_path(cwd, session_id)
    jsonl_path = get_session_file_path(cwd, session_id)
    saved_title = _read_title_override(_title_metadata_path(cwd, session_id))
    io_legacy = win_long_path(path)
    if title is None and io_legacy.exists():
        try:
            previous = json.loads(io_legacy.read_text(encoding="utf-8"))
            if saved_title is None and previous.get("custom_title") and isinstance(previous.get("title"), str):
                saved_title = previous["title"]
        except (OSError, ValueError, AttributeError):
            pass
    override = title if title is not None else saved_title
    snapshot_title = override if override is not None else title_from_messages(messages)
    with file_lock(jsonl_path), Writer(cwd, session_id, model=model, provider=provider) as writer:
        if override is not None:
            _write_json_atomic(_title_metadata_path(cwd, session_id), {"title": override})
        replay = _ArchiveReplay()
        replay.model, replay.provider = writer._recorded_model, writer._recorded_provider
        replay.explicitly_created = writer._explicitly_created
        writer.snapshot(messages, snapshot_title, replay=replay)
        writer.save_stats(conversation=conversation)
    before = session_cache.fingerprint(jsonl_path)
    if before is None or replay.offset != before[2] or not replay.updated:
        return _load_jsonl(jsonl_path, session_id)[0]
    store = _store_root(jsonl_path)
    if store is not None:
        _store_replay(store, session_id, jsonl_path, replay, before)
    saved = replay.meta(jsonl_path, session_id)
    if current_client() == CLIENT_DESKTOP and before == session_cache.fingerprint(jsonl_path) and not io_legacy.exists():
        fingerprint = (before, _stat_fingerprint(jsonl_path.with_name("metadata.json")), None)
        _remember_meta(cwd, session_id, replace(saved), (str(session_cache.cache_root() or ""), fingerprint))
    return saved


def rename_session(cwd: str | Path, session_id: str, title: str) -> str:
    title = " ".join(title.split())
    if not title or len(title) > TITLE_MAX_CHARS:
        raise ValueError(f"会话名称须为 1–{TITLE_MAX_CHARS} 个字符")
    jsonl_path = get_session_file_path(cwd, session_id)
    json_path = _session_json_path(cwd, session_id)
    io_jsonl = win_long_path(jsonl_path)
    io_json = win_long_path(json_path)
    if not io_jsonl.is_file() and not io_json.is_file():
        raise FileNotFoundError("会话不存在")
    if io_jsonl.is_file():
        title_path = _title_metadata_path(cwd, session_id)
        archive_fp = _stat_fingerprint(jsonl_path)
        root = str(session_cache.cache_root() or "")
        previous = _get_remembered_meta(str(cwd), session_id, (root, (archive_fp, _stat_fingerprint(title_path), None)))
        _write_json_atomic(title_path, {"title": title})
        if previous is not None and not io_json.exists():
            _remember_meta(str(cwd), session_id, replace(previous, title=title),
                           (root, (archive_fp, _stat_fingerprint(title_path), None)))
        with _META_MEMO_LOCK:
            _LOADED_META_CACHE.pop((str(jsonl_path), session_id), None)
    if io_json.is_file():
        payload = json.loads(io_json.read_text(encoding="utf-8"))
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
    try:
        with file_lock(path):
            return _record_session_model_locked(path, model, provider)
    except OSError:
        return False


def _record_session_model_locked(path: Path, model: str, provider: str) -> bool:
    io_path = win_long_path(path)
    if not io_path.is_file():
        return False
    provider = provider or ""
    try:
        size = io_path.stat().st_size
        if not size:
            return False  # 空档案：等第一轮对话自己写，别留下没有消息的元数据。
        with io_path.open("rb") as handle:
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
        with io_path.open("ab") as handle:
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


def export_session(cwd: str | Path, session_id: str, destination: str | Path, *, format: str = "markdown",
                   live: Conversation | None = None) -> Path:
    """Export a saved conversation in readable Markdown or lossless JSON.

    导出是会话离开本应用管辖范围的时刻：文件会被发给同事、放进工单、传到
    网盘。工具结果在进入历史时就已经脱敏，但**修复之前存下的历史**是明文，
    所以这里再过一遍，并把命中数写进文件本身——静默改写会让人以为原文如此。
    """
    if live is None:
        meta, conversation = load_session(str(cwd), session_id)
        messages = conversation.messages()
    else:
        messages = live.messages()
        meta = live_session_meta(str(cwd), session_id, messages)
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
                   "messages": [_message_to_dict(message) for message in messages]}
        payload, hits = _redact_json(payload)
        if hits:
            payload["export_note"] = f"导出时已脱敏 {hits} 处疑似凭据；会话原始记录未改动。"
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    else:
        lines = [f"# {meta.title}", ""]
        for message in messages:
            if message.content.strip():
                lines.extend((f"## {'你' if message.role == 'user' else 'CodePulse'}", "", message.content, ""))
            for call in message.tool_uses:
                lines.extend((f"### 工具调用：{call.name}", "", "```json",
                              json.dumps(call.input, ensure_ascii=False, indent=2), "```", ""))
            for result in message.tool_results:
                longest = max((len(match[0]) for match in re.finditer(r"`+", result.content)), default=0)
                fence = "`" * max(3, longest + 1)
                lines.extend((f"### 工具结果：{result.tool_use_id}", "", fence + "text",
                              result.content, fence, ""))
        content = "\n".join(lines)
        content, hits = redact(content)
        if hits:
            note = f"导出时已脱敏 {hits} 处疑似凭据；会话原始记录未改动。"
            content = content.rstrip("\n") + f"\n\n> {note}\n"
    from .mutations import atomic_write
    atomic_write(path, content)
    if hits:
        import sys

        print(f"[session] warning: 导出时脱敏了 {hits} 处疑似凭据：{path}", file=sys.stderr)
    return path




def _restore_context_anchor(conversation: Conversation, record: object, fingerprint: tuple[int, int, int]) -> None:
    """Only trust measured units for the exact JSONL revision that produced them."""
    if not isinstance(record, dict) or record.get("fingerprint") != list(fingerprint):
        return
    if record.get("count") != len(conversation.history):
        return
    fields = ("input_tokens", "units", "overhead", "window", "raw_units")
    if any(_valid_count(record.get(key)) is None for key in fields):
        return
    if not all(isinstance(record.get(key), str) for key in ("model", "provider")):
        return
    replay = record.get("replay_thinking")
    if replay is not None and not isinstance(replay, bool):
        return
    conversation.restore_usage_anchor(UsageAnchor(
        record["input_tokens"], record["units"], record["overhead"], record["model"],
        record["provider"], record["window"], record["raw_units"], replay, _valid_usage(record.get("breakdown")),
    ))


def _reconcile_trailing_tools_from_journal(
    cwd: str,
    jsonl_path: Path,
    meta: SessionMeta,
    conversation: Conversation,
) -> SessionMeta:
    """When a JSONL session ended with an unpaired assistant(tool_use), recover durable
    step outcomes from ``executions.sqlite3`` so completed side effects are never dropped
    and replayed on resume (BUG-19).
    """
    if not meta.needs_recovery or not win_long_path(jsonl_path).exists():
        return meta
    db_path = Path(cwd).resolve() / ".codepulse" / "executions.sqlite3"
    if not win_long_path(db_path).is_file():
        return meta
    try:
        replay = _ArchiveReplay(keep_messages=True)
        replay.feed_file(jsonl_path)
    except OSError:
        return meta
    tail = replay.result_tail
    if not tail:
        return meta
    assistant_msg = next((m for m in tail if m.role == "assistant" and m.tool_uses), None)
    if assistant_msg is None:
        return meta
    call_ids = [u.tool_use_id for u in assistant_msg.tool_uses if u.tool_use_id]
    if not call_ids:
        return meta
    existing_results = {
        r.tool_use_id: r
        for m in tail
        for r in m.tool_results
        if r.tool_use_id
    }
    import sqlite3

    rows_by_id: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        try:
            marks = ",".join("?" for _ in call_ids)
            if assistant_msg.execution_id:
                rows = conn.execute(
                    f"SELECT tool_id, status, result, read_only FROM steps WHERE run_id=? AND tool_id IN ({marks})",
                    [assistant_msg.execution_id, *call_ids],
                ).fetchall()
            else:
                proj = str(Path(cwd).resolve())
                rows = conn.execute(
                    f"SELECT s.tool_id, s.status, s.result, s.read_only FROM steps s "
                    f"JOIN executions e ON e.id = s.run_id "
                    f"WHERE e.project=? AND s.tool_id IN ({marks}) ORDER BY s.updated DESC",
                    [proj, *call_ids],
                ).fetchall()
            for row in rows:
                rows_by_id.setdefault(str(row["tool_id"]), dict(row))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _LOG.warning(
            "无法从执行日志 %s 对账未完成工具调用（session=%s）：%s",
            db_path,
            meta.session_id,
            exc,
            exc_info=True,
        )
        try:
            from .observability import emit_alert

            emit_alert(
                "journal_corrupt_or_unreadable",
                f"{type(exc).__name__}: {exc}",
                key=f"{db_path}:{meta.session_id}",
                severity="error",
            )
        except Exception:
            pass
        unresolved = any(cid not in existing_results for cid in call_ids)
        if unresolved and not meta.needs_recovery:
            return replace(meta, needs_recovery=True)
        return meta
    if not rows_by_id:
        return meta
    has_durable_effect = any(
        row.get("status") in {"completed", "failed", "uncertain"} or bool(row.get("result"))
        for row in rows_by_id.values()
    )
    if not has_durable_effect:
        return meta
    from .tool.base import Result

    merged_results: list[ToolResultBlock] = []
    all_resolved = True
    for call in assistant_msg.tool_uses:
        cid = call.tool_use_id
        if cid in existing_results:
            merged_results.append(existing_results[cid])
            continue
        step = rows_by_id.get(cid)
        status = str(step.get("status") or "") if step else ""
        raw_res = step.get("result") if step else None
        if raw_res:
            try:
                durable = Result(**json.loads(raw_res))
                merged_results.append(durable.to_block(cid, status, str(Path(cwd).resolve())))
                continue
            except (TypeError, ValueError, KeyError):
                pass
        if status == "completed":
            merged_results.append(
                ToolResultBlock(cid, "此操作已完成并由执行日志确认，请勿重复执行。", False, execution_status="completed")
            )
        elif status in {"running", "uncertain"} and not (step and step.get("read_only")):
            all_resolved = False
            merged_results.append(
                ToolResultBlock(
                    cid,
                    "此前该写入/副作用操作在中断前已发起但结果未确认，请先核对实际状态再决定下一步，切勿盲目重复执行。",
                    True,
                    execution_status="uncertain",
                )
            )
        else:
            all_resolved = False
            merged_results.append(
                ToolResultBlock(cid, "上次执行在此步骤中断，未记录完成结果。", True, execution_status="interrupted")
            )
    conversation.history.append(assistant_msg)
    conversation.history.append(Message("user", "", tool_results=merged_results))
    return replace(
        meta,
        message_count=len(conversation.history),
        needs_recovery=not all_resolved,
    )


def load_session(cwd: str, session_id: str) -> tuple[SessionMeta, Conversation]:
    """恢复历史和匹配该版本的实测锚点。旧档案无锚点时按本地估算。"""
    jsonl_path = get_session_file_path(cwd, session_id)
    archive_fp = _stat_fingerprint(jsonl_path)
    if archive_fp is not None:
        # Most JSONL sessions never had a legacy backup. Probe its directory
        # entry once, without following links (including dangling ones). Only
        # a validated path may be fingerprinted or opened below.
        try:
            win_long_path(jsonl_path.parent.parent / f"{session_id}.json").lstat()
        except FileNotFoundError:
            path = None
        else:
            path = _session_json_path(cwd, session_id)
        meta_fp = _stat_fingerprint(jsonl_path.with_name("metadata.json"))
        legacy_fp = _stat_fingerprint(path) if path is not None else None
    else:
        path = _session_json_path(cwd, session_id)
    meta, conversation = _read_session_archive(jsonl_path, path, session_id)
    if meta.needs_recovery and archive_fp is not None:
        meta = _reconcile_trailing_tools_from_journal(cwd, jsonl_path, meta, conversation)
    # 累计用量是旁挂文件：老会话没有就保持 0，界面按「暂无缓存统计」处理。
    # 用 jsonl 的目录而不是旧版 `<id>.json` 的父目录——后者是 sessions 根。
    stats = _read_stats(jsonl_path.parent)
    usage = _valid_usage(stats.get("usage"))
    if usage is not None:
        conversation.usage = usage
    compactions = _valid_count(stats.get("compactions"))
    conversation.compactions = compactions if compactions is not None else 0
    conversation.last_input_tokens = _valid_count(stats.get("last_input"))
    if archive_fp is not None:
        if legacy_fp is None and not meta.needs_recovery:
            _restore_context_anchor(conversation, stats.get("context_anchor"), archive_fp)
        mem_fp = (str(session_cache.cache_root() or ""), (archive_fp, meta_fp, legacy_fp))
        _remember_meta(cwd, session_id, replace(meta), mem_fp)
    return meta, conversation


def _read_session_archive(jsonl_path: Path, path: Path | None, session_id: str) -> tuple[SessionMeta, Conversation]:
    """JSONL 优先、旧版 .json 兜底：按更新时间取较新的那份。"""
    if path is None:
        return _load_jsonl(jsonl_path, session_id)
    if win_long_path(jsonl_path).exists():
        current = _load_jsonl(jsonl_path, session_id)
        if win_long_path(path).exists():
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
    payload = json.loads(win_long_path(path).read_text(encoding="utf-8"))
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
        stat = win_long_path(path).stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size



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
    io_path = win_long_path(path)
    size = io_path.stat().st_size
    start = max(0, size - window)
    with io_path.open("rb") as handle:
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
    io_jsonl = win_long_path(jsonl_path)
    if not io_jsonl.exists():
        # Legacy ``.json`` archives load whole; fall back to their size as a rough
        # proxy, since a single JSON document cannot be scanned incrementally.
        try:
            return win_long_path(_session_json_path(str(cwd), session_id)).stat().st_size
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
        if window >= io_jsonl.stat().st_size:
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
    if legacy_path is not None and win_long_path(legacy_path).exists():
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
    payload = json.loads(win_long_path(path).read_text(encoding="utf-8"))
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


# Last full summary per session, keyed by ``(client, cwd, session_id)``.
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
_LAST_META: dict[tuple[str, str, str], SessionMeta] = {}
_LAST_META_FINGERPRINT: dict[tuple[str, str, str], tuple[Any, ...]] = {}
# 跨所有项目的总上限，淘汰是「超一条丢最旧一条」：存档总数一旦超过它，每次列出都是
# 整轮未命中再整轮插入（实测 5000 个会话时每次刷新都把全部档案重扫一遍，以秒计）。
# 单条 SessionMeta 连指纹约 1 KiB，留到两万条也只占约 20 MiB，比让重度用户的侧栏
# 每次刷新卡住几秒划算。
_LAST_META_LIMIT = 20000
_HEADLESS_META_LIMIT = 2048


def _effective_meta_cache_limit() -> int:
    raw = os.environ.get("CODEPULSE_META_CACHE_LIMIT", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    # Keep 20k ceiling for desktop sidebar performance; use tighter bound for high-churn headless/CLI runs.
    if current_client() in {CLIENT_DESKTOP, "desktop-web"}:
        return _LAST_META_LIMIT
    return min(_LAST_META_LIMIT, _HEADLESS_META_LIMIT)


def evict_remembered_meta(cwd: str, session_id: str) -> None:
    """Explicitly evict one session's metadata entry from the in-process cache."""
    key = (current_client(), str(cwd), session_id)
    with _META_CACHE_LOCK:
        _LAST_META.pop(key, None)
        _LAST_META_FINGERPRINT.pop(key, None)


def _remember_meta(cwd: str, session_id: str, meta: SessionMeta, fingerprint: tuple[Any, ...] | None = None) -> SessionMeta:
    key = (current_client(), str(cwd), session_id)
    limit = _effective_meta_cache_limit()
    with _META_CACHE_LOCK:
        _LAST_META.pop(key, None)
        _LAST_META[key] = meta
        _LAST_META_FINGERPRINT.pop(key, None)
        if fingerprint is not None:
            _LAST_META_FINGERPRINT[key] = fingerprint
        while len(_LAST_META) > limit:
            oldest = next(iter(_LAST_META))
            _LAST_META.pop(oldest, None)
            _LAST_META_FINGERPRINT.pop(oldest, None)
    return meta


def _get_remembered_meta(cwd: str, session_id: str, fingerprint: tuple[Any, ...] | None = None) -> SessionMeta | None:
    key = (current_client(), str(cwd), session_id)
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
    if not messages:
        return "未命名会话"
    if cached not in PLACEHOLDER_TITLES:
        return cached
    candidate = title_from_messages(messages)
    return candidate if candidate not in PLACEHOLDER_TITLES else cached


def seed_live_meta(
    cwd: str,
    session_id: str,
    messages: list[Message],
    *,
    model: str = "",
    provider: str = "",
    size_bytes: int = 0,
    explicitly_created: bool = True,
) -> SessionMeta:
    """Populate the in-memory live meta cache without re-reading the archive from disk."""
    title = title_from_messages(messages) if messages else "未命名会话"
    updated = max((float(m.created_at) for m in messages if m.created_at), default=0.0)
    preview = _last_assistant_preview(messages)
    meta = SessionMeta(
        session_id=session_id,
        title=title,
        updated_at=updated,
        message_count=len(messages),
        model=model,
        provider=provider,
        size_bytes=size_bytes,
        explicitly_created=explicitly_created,
        preview=preview,
    )
    return _remember_meta(cwd, session_id, meta)


def live_session_meta(cwd: str, session_id: str, messages: list[Message]) -> SessionMeta:
    """Summarise an open conversation without re-reading its archive."""
    meta = _get_remembered_meta(cwd, session_id)
    if meta is None:
        # Never listed before: inspect the archive in memory if it exists, without
        # writing synchronous disk meta caches on the GUI thread for an active session.
        path = get_session_file_path(str(cwd), session_id)
        if win_long_path(path).exists():
            replay = _ArchiveReplay(keep_messages=False)
            replay.feed_file(path)
            meta = replay.meta(path, session_id)
        else:
            meta = SessionMeta(
                session_id=session_id,
                title=title_from_messages(messages) if messages else "未命名会话",
                updated_at=0.0,
                message_count=len(messages),
                model="",
                provider="",
                explicitly_created=bool(messages),
            )
    updated = max((float(m.created_at) for m in messages if m.created_at), default=0.0)
    preview = _last_assistant_preview(messages)
    return _remember_meta(cwd, session_id, replace(
        meta, title=_live_title(cwd, session_id, messages, meta.title),
        message_count=len(messages), updated_at=updated or meta.updated_at,
        preview=preview))



_live_meta = live_session_meta  # Older clients import the private spelling.


def _fast_jsonl_meta_preview(archive: Path, session_id: str, size: int) -> SessionMeta:
    """Read only head and tail slices of a large uncached archive for instant listing."""
    head_bytes = 16 * 1024
    tail_bytes = 8 * 1024
    replay = _ArchiveReplay(keep_messages=False)
    io_archive = win_long_path(archive)
    try:
        with io_archive.open("rb") as handle:
            first_line = handle.readline(256 * 1024)
            pos = handle.tell()
            if first_line:
                if first_line.endswith(b"\n"):
                    replay.feed(first_line)
                else:
                    # Single giant line (> 256 KiB): extract title without full parse.
                    match = re.search(rb'"content"\s*:\s*"([^"\\]{1,120})"', first_line)
                    if match:
                        replay.fallback_title = redact(match.group(1).decode("utf-8", errors="replace"))[0]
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
    stat = io_archive.stat()
    saved = replay.saved_title if replay.saved_title not in PLACEHOLDER_TITLES else None
    title = (_read_title_override(archive.with_name("metadata.json"))
             or saved
             or replay.fallback_title
             or replay.active_title
             or "未命名会话")
    return SessionMeta(
        session_id,
        redact(title)[0],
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
    if legacy_path is not None and win_long_path(legacy_path).exists():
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
    preview_deadline: float | None = None,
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
        scanner = os.scandir(win_long_path(directory))
    except (FileNotFoundError, NotADirectoryError, OSError):
        return []
    dir_prefix = os.path.join(str(directory), "")
    session_dirs: list[tuple[str, str]] = []
    legacy_files: dict[str, tuple[str, tuple[int, int, int] | None]] = {}
    with scanner:
        for entry in scanner:
            name = entry.name
            try:
                if _scanned_entry_is_link(entry):
                    # 链接与 junction 一律不跟：它们可能把会话目录指到项目之外。
                    continue
                entry_path = dir_prefix + name
                if entry.is_dir(follow_symlinks=False) and re.fullmatch(r"[A-Za-z0-9_-]+", name):
                    session_dirs.append((name, entry_path))
                elif name.endswith(".json") and entry.is_file(follow_symlinks=False):
                    stem = name[:-5]
                    try:
                        st = entry.stat()
                        fp: tuple[int, int, int] | None = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                    except OSError:
                        fp = None
                    legacy_files[stem] = (entry_path, fp)
            except OSError:
                continue
    if not session_dirs and not legacy_files:
        return []
    store_root = _store_root(directory / "__" / "conversation.jsonl")
    cache_dir_key = str(session_cache.cache_root() or "")
    list_index: dict[str, dict[str, Any]] = session_cache.read_list_index(store_root) if store_root is not None else {}
    index_dirty = False
    seen_index_ids: set[str] = set()
    metas: list[SessionMeta] = []
    if deferred is not None and fast_uncached_bytes is not None and preview_deadline is None:
        preview_deadline = time.monotonic() + .016
    for session_id, dir_path in session_dirs:
        seen_index_ids.add(session_id)
        archive_str = os.path.join(dir_path, "conversation.jsonl")
        try:
            archive_fp = _stat_fingerprint(archive_str)
            if archive_fp is None:
                continue
            messages = live.get(session_id) if live else None
            meta_str = os.path.join(dir_path, "metadata.json")
            meta_fp: tuple[int, int, int] | None = None
            if messages is not None:
                if (deferred is not None and preview_deadline is not None
                        and _get_remembered_meta(cwd, session_id) is None):
                    # Even the first refresh of a live conversation must not
                    # synchronously replay a potentially multi-MB archive.
                    seed_live_meta(cwd, session_id, messages, size_bytes=archive_fp[2])
                    legacy = legacy_files.get(session_id)
                    live_fp = (archive_fp, _stat_fingerprint(meta_str), legacy[1] if legacy else None)
                    deferred.append((Path(archive_str), session_id, live_fp))
                meta = live_session_meta(cwd, session_id, messages)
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
                    cache_meta_file = session_cache.meta_cache_path(store_root, session_id) if store_root is not None else None
                    cache_meta_fp = _stat_fingerprint(cache_meta_file) if cache_meta_file is not None else None
                    indexed = list_index.get(session_id) if cache_meta_fp is not None else None
                    expected_key = [
                        list(archive_fp),
                        list(meta_fp) if meta_fp is not None else None,
                        list(legacy_fp) if legacy_fp is not None else None,
                        list(cache_meta_fp) if cache_meta_fp is not None else None,
                    ]
                    if isinstance(indexed, dict) and indexed.get("fp") == expected_key and isinstance(indexed.get("meta"), dict):
                        try:
                            meta = _remember_meta(cwd, session_id, SessionMeta(**indexed["meta"]), mem_fingerprint)
                        except (TypeError, ValueError):
                            indexed = None
                    if not (isinstance(indexed, dict) and indexed.get("fp") == expected_key and isinstance(indexed.get("meta"), dict)):
                        archive_path = Path(archive_str)
                        update_index = False
                        if (deferred is not None and preview_deadline is not None
                                and time.monotonic() >= preview_deadline and archive_fp[2] > 0):
                            # No archive or cache I/O after this frame's preview budget.
                            meta = SessionMeta(session_id, "正在加载…", archive_fp[0] / 1e9, 1, "", "", archive_fp[2])
                            deferred.append((archive_path, session_id, fingerprint))
                        elif fast_uncached_bytes is not None and archive_fp[2] >= fast_uncached_bytes:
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
                                update_index = True
                        elif deferred is not None and preview_deadline is not None and legacy_entry is None:
                            # Small files need no synchronous derived-cache write.
                            built = _load_jsonl_meta_only(archive_path, session_id)
                            meta = _remember_meta(cwd, session_id, built, mem_fingerprint)
                        else:
                            meta = _remember_meta(
                                cwd,
                                session_id,
                                replace(_listed_jsonl_meta(archive_path, session_id, fingerprint)),
                                mem_fingerprint,
                            )
                            update_index = True
                        if update_index and store_root is not None and cache_meta_file is not None:
                            new_cache_fp = _stat_fingerprint(cache_meta_file)
                            if new_cache_fp is not None:
                                list_index[session_id] = {
                                    "fp": [
                                        list(archive_fp),
                                        list(meta_fp) if meta_fp is not None else None,
                                        list(legacy_fp) if legacy_fp is not None else None,
                                        list(new_cache_fp),
                                    ],
                                    "meta": asdict(meta),
                                }
                                index_dirty = True
            if meta.message_count or meta.explicitly_created or (
                (messages is not None or meta_fp is not None) and _read_title_override(Path(meta_str))
            ):
                metas.append(meta)
        except (OSError, ValueError):
            continue
    if store_root is not None:
        stale_ids = [sid for sid in list_index if sid not in seen_index_ids]
        if stale_ids:
            for sid in stale_ids:
                list_index.pop(sid, None)
            index_dirty = True
        if index_dirty:
            session_cache.write_list_index(store_root, list_index)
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
            shutil.rmtree(win_long_path(directory, force=True))
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt + 1 >= DELETE_ATTEMPTS or not _is_share_conflict(exc):
                raise
            time.sleep(DELETE_BACKOFF * (2 ** attempt))


def _detach_session_path(path: Path, target: Path) -> None:
    """A failed Windows rename must leave every member of the live tree intact."""
    for attempt in range(DELETE_ATTEMPTS):
        try:
            win_long_path(path, force=True).rename(win_long_path(target, force=True))
            return
        except OSError as exc:
            if attempt + 1 == DELETE_ATTEMPTS or not _is_share_conflict(exc):
                raise
            time.sleep(DELETE_BACKOFF * (2 ** attempt))


class SessionInUseError(PermissionError):
    """A live turn owns the session, even if no writer has opened the archive."""


def delete_session(cwd: str, session_id: str) -> bool:
    """Detach a whole session under the same lock used when a turn starts.

    Only detached paths are recursively purged. Never roll a partially purged
    tree back into the live namespace.
    """
    from .session.lease import _lease_path, inspect_session_lease

    json_path = _session_json_path(cwd, session_id)
    archive = get_session_file_path(cwd, session_id)
    directory = archive.parent
    detached = directory.with_name(f".deleted-{uuid.uuid4().hex}")
    old_json = detached.with_suffix(".legacy")
    with file_lock(_lease_path(cwd, session_id)), file_lock(archive):
        if inspect_session_lease(cwd, session_id) is not None:
            raise SessionInUseError("会话仍由其他任务使用，请等待任务结束后再删除。")
        modern = win_long_path(directory).is_dir()
        legacy = win_long_path(json_path).is_file()
        if not modern and not legacy:
            return False
        if legacy:
            _detach_session_path(json_path, old_json)
        try:
            if modern:
                _detach_session_path(directory, detached)
        except BaseException:
            if legacy:
                _detach_session_path(old_json, json_path)
            raise
    # A cleanup failure cannot make the session reappear or remove a new
    # session created with the original ID.
    for trash, present, folder in ((detached, modern, True), (old_json, legacy, False)):
        if present:
            try:
                if folder:
                    _remove_tree(trash)
                else:
                    win_long_path(trash).unlink()
            except OSError:
                _LOG.warning("会话已移出列表，仍待清理：%s", trash, exc_info=True)
    with _META_MEMO_LOCK:
        _LOADED_META_CACHE.pop((str(directory / "conversation.jsonl"), session_id), None)
    with _META_CACHE_LOCK:
        norm_cwd = os.path.normcase(str(Path(cwd).resolve()))
        raw_cwd = str(cwd)
        for cache_dict in (_LAST_META, _LAST_META_FINGERPRINT):
            for cache_key in list(cache_dict):
                if cache_key[2] == session_id and (
                    cache_key[1] == raw_cwd
                    or os.path.normcase(str(Path(cache_key[1]).resolve())) == norm_cwd
                ):
                    cache_dict.pop(cache_key, None)
    session_cache.forget(str(sessions_dir(cwd)), session_id)
    try:
        from .artifacts import release_session_deliverables
        release_session_deliverables(Path(cwd), session_id)
    except Exception:
        _LOG.debug("清理会话成品登记失败", exc_info=True)
    return True



_SESSION_PRUNE_LOCK = threading.Lock()
_SESSION_PRUNE_COUNTER = 0
_SESSION_PRUNE_INTERVAL = 32


def _configured_max_sessions() -> int | None:
    raw = os.environ.get("CODEPULSE_MAX_SESSIONS", "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def _maybe_prune_sessions_from_env(cwd: str | Path, *, keep_session_id: str = "") -> None:
    global _SESSION_PRUNE_COUNTER
    limit = _configured_max_sessions()
    if limit is None:
        return
    should_run = False
    with _SESSION_PRUNE_LOCK:
        _SESSION_PRUNE_COUNTER += 1
        if limit < _SESSION_PRUNE_INTERVAL or _SESSION_PRUNE_COUNTER >= _SESSION_PRUNE_INTERVAL:
            _SESSION_PRUNE_COUNTER = 0
            should_run = True
    if should_run:
        try:
            prune_old_sessions(cwd, max_sessions=limit, keep_session_id=keep_session_id)
        except Exception:
            _LOG.debug("自动滚动清理旧会话失败", exc_info=True)


def prune_old_sessions(
    cwd: str | Path,
    *,
    max_sessions: int,
    keep_session_id: str = "",
) -> int:
    """Retain at most ``max_sessions`` newest sessions for the current client scope (BUG-13).

    Never removes ``keep_session_id`` or any session currently holding an active ``SessionLease``.
    """
    limit = max(1, int(max_sessions))
    # Count the same materialized conversations the user sees. Lease-only
    # directories, checkpoint caches and malformed archives never consume quota.
    entries = {}
    for meta in list_sessions(str(cwd)):
        sid = meta.session_id
        try:
            archive = win_long_path(get_session_file_path(cwd, sid))
            legacy = win_long_path(_session_json_path(cwd, sid))
            stamps = [p.stat().st_mtime_ns for p in (archive, legacy) if p.is_file()]
        except (OSError, ValueError):
            continue
        if stamps:
            entries[sid] = max(stamps)
    if len(entries) <= limit:
        return 0
    from .session.lease import inspect_session_lease

    ordered = sorted(entries.items(), key=lambda item: item[1])
    to_remove = len(ordered) - limit
    removed = 0
    for sid, _ in ordered:
        if removed >= to_remove:
            break
        if sid == keep_session_id:
            continue
        if inspect_session_lease(cwd, sid) is not None:
            continue
        try:
            if delete_session(str(cwd), sid):
                removed += 1
        except (OSError, ValueError):
            continue
    return removed



