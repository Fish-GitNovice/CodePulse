"""会话档案的磁盘解析缓存：让进程重启后的第一次打开也快。

进程内的页面缓存（`desktop_session_cache`）只解决「同一次运行内再切回来」：
重启后第一次打开大档案仍要整档重读重解析（追加式 JSONL → 完整 Message 列表），
第二次才快。这里的「第二次快」只是内存缓存的热度，档案本身没有变快。

本模块把「解析到某个位置的会话状态」按档案位置存到磁盘。命中校验不过
（档案被改写、截断，缓存损坏或版本不符）就整档重解析——缓存永远只是加速层，
不是事实来源，删掉只损失一次解析。

存储位置在**用户目录**（默认 `~/.codepulse/cache`，`CODEPULSE_CACHE_DIR`
可覆盖，置空表示禁用），不写进项目目录。缓存文件一律是 JSON：缓存目录即便
被指向了不可信位置、文件被整体替换，反序列化也不会执行任何代码；伪造的载荷
最坏造成一次错误命中，还会被档案位置与摘要校验拦下。

命中口径（位置校验在 `read` 里）：

* 格式版本、`Message` 数据类字段签名、Python 主次版本一致；
* 档案大于缓存记录的偏移，偏移在完整行末，且之前 `GUARD_BYTES` 字节摘要一致——
  追加式档案的正常增长只解析新增尾部；
* 偏移等于档案大小且文件指纹一致时视为完全未改动，连摘要都不用读。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import shutil
import struct
import sys
import threading
import time
import zlib
from functools import lru_cache
from pathlib import Path

from .mutations import win_long_path

# Version 4 replays attachment-only messages using the updated validity rules.
FORMAT_VERSION = 6
# 偏移前用于校验「前缀没被原地改写」的字节数。档案是追加式的，读这点尾巴
# 就能拦住截断和一般的原地改写；再靠数量级更小的成本兜住大档案的缓存校验。
GUARD_BYTES = 64 * 1024
# 缓存总预算（估算值，非进程 RSS 上限）；超了就按最久未更新的条目淘汰。
BUDGET_BYTES = 512 * 1024 * 1024
STATE = "state"
STATE_COMPACT = "state_compact"
META = "meta"
_COMPACT_MAGIC = b"CPZ1"
PRUNE_INTERVAL = 60.0
PRUNE_WRITE_BYTES = 32 * 1024 * 1024
_prune_lock = threading.Lock()
_prune_pending: set[Path] = set()
_prune_last: dict[Path, float] = {}
_prune_written: dict[Path, int] = {}


_cache_root_cache: tuple[str | None, str, Path | None] | None = None


def cache_root() -> Path | None:
    global _cache_root_cache
    override = os.environ.get("CODEPULSE_CACHE_DIR")
    home = str(Path.home())
    cached = _cache_root_cache
    if cached is not None and cached[0] == override and cached[1] == home:
        return cached[2]
    if override is not None:
        result = Path(override).expanduser().resolve() if override.strip() else None
    else:
        result = Path(home) / ".codepulse" / "cache"
    _cache_root_cache = (override, home, result)
    return result


def _store_dir(project) -> Path | None:
    root = cache_root()
    if root is None:
        return None
    from .user_scope import resolve_user_key

    tid, uid = resolve_user_key()
    raw = f"{tid}\0{uid}\0{Path(project)}" if uid else str(Path(project))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return root / "sessions" / digest[:16]


def entry_dir(project, session_id: str) -> Path | None:
    """<root>/sessions/<存储根哈希>/<会话 ID>；会话 ID 的形状在这里也要挡一道。

    第一个参数是**会话存储根**（`sessions.sessions_dir(cwd)`），不是工程根：
    它已经带上客户端作用域，终端与桌面端在同一项目下的缓存因此天然分开。
    """
    if not session_id:
        return None
    if any(character not in "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_"
           for character in session_id):
        return None
    base = _store_dir(project)
    return base / session_id if base is not None else None


def meta_cache_path(project, session_id: str) -> Path | None:
    directory = entry_dir(project, session_id)
    return _entry_file(directory, META) if directory is not None else None


_LIST_INDEX_NAME = "list_index.json"
_LIST_INDEX_MAX_ENTRIES = 20000


def read_list_index(project) -> dict[str, dict]:
    """Read the per-store listing summary index; return ``{}`` on miss or mismatch."""
    base = _store_dir(project)
    if base is None:
        return {}
    path = win_long_path(base / _LIST_INDEX_NAME)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if (
        not isinstance(data, dict)
        or data.get("format") != FORMAT_VERSION
        or data.get("schema") != schema_signature()
        or data.get("python") != python_key()
        or not isinstance(data.get("entries"), dict)
    ):
        return {}
    return data["entries"]


def write_list_index(project, entries: dict[str, dict]) -> bool:
    """Atomically write the bounded per-store listing summary index."""
    base = _store_dir(project)
    if base is None:
        return False
    if len(entries) > _LIST_INDEX_MAX_ENTRIES:
        items = sorted(entries.items(), key=lambda kv: float((kv[1].get("meta") or {}).get("updated_at") or 0.0), reverse=True)
        entries = dict(items[:_LIST_INDEX_MAX_ENTRIES])
    envelope = {
        "format": FORMAT_VERSION,
        "schema": schema_signature(),
        "python": python_key(),
        "entries": entries,
    }
    try:
        from .mutations import atomic_write

        text = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        win_long_path(base).mkdir(parents=True, exist_ok=True)
        atomic_write(base / _LIST_INDEX_NAME, text, durable=False, mode=0o600 if os.name != "nt" else None)
        return True
    except Exception:
        return False


def _entry_file(directory: Path, name: str) -> Path:
    if name == STATE:
        return directory / "state.json"
    if name == STATE_COMPACT:
        return directory / "state.z"
    return directory / "meta.json"


@lru_cache(maxsize=1)
def schema_signature() -> str:
    """`Message` 及其块的字段签名：数据类改字段后旧缓存直接作废。"""
    from .llm import ImageBlock, Message, ThinkingBlock, ToolResultBlock, ToolUseBlock

    parts = []
    for cls in (Message, ThinkingBlock, ToolUseBlock, ToolResultBlock, ImageBlock):
        fields = tuple((f.name, getattr(f.type, "__name__", str(f.type))) for f in dataclasses.fields(cls))
        parts.append((cls.__module__, cls.__qualname__, fields))
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()[:16]


def python_key() -> str:
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def fingerprint(path: Path) -> tuple[int, int, int] | None:
    """与 sessions._file_fingerprint 同口径；读取档案前先抓，用于判断"读取期间没变"。"""
    try:
        stat = win_long_path(path).stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def guard_digest(path: Path, offset: int, length: int = GUARD_BYTES) -> str | None:
    start = max(0, int(offset) - int(length))
    try:
        with win_long_path(path).open("rb") as handle:
            handle.seek(start)
            data = handle.read(int(offset) - start)
    except (OSError, ValueError):
        return None
    if offset and (not data.endswith(b"\n") or len(data) != offset - start):
        # A later append can complete a torn JSON line. Never resume in
        # its middle, even when the bytes at the cached position match.
        return None
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def position(path: Path, offset: int, *, fingerprint_before=None) -> dict | None:
    """缓存要记录的位置：已消费到哪、当时档案指纹、前缀摘要。

    `fingerprint_before` 是读取开始前抓的指纹；读取期间档案被别的进程追加时，
    它与当前档案不再相等，下次读取就会走「增量尾部」而不是「完全未改动」。
    """
    stamp = fingerprint_before if fingerprint_before is not None else fingerprint(path)
    guard = guard_digest(path, offset)
    if stamp is None or guard is None:
        return None
    return {"offset": int(offset), "guard": guard, "fingerprint": [int(item) for item in stamp]}


class Hit:
    """一次缓存读取：payload 是通过校验的载荷，exact 表示档案完全没变过。"""

    __slots__ = ("payload", "offset", "exact")

    def __init__(self, payload: dict, offset: int, exact: bool) -> None:
        self.payload = payload
        self.offset = offset
        self.exact = exact


def _validate_envelope(meta_obj: object, archive: Path) -> tuple[int, bool] | None:
    if not isinstance(meta_obj, dict):
        return None
    if meta_obj.get("format") != FORMAT_VERSION:
        return None
    if meta_obj.get("schema") != schema_signature() or meta_obj.get("python") != python_key():
        return None
    entry = meta_obj.get("position")
    if not isinstance(entry, dict):
        return None
    try:
        offset = int(entry["offset"])
        guard = str(entry["guard"])
        stored = tuple(int(item) for item in entry["fingerprint"])
    except (KeyError, TypeError, ValueError):
        return None
    current = fingerprint(archive)
    if current is None or offset < 0:
        return None
    if current == stored and offset == current[2]:
        return offset, True
    if current[2] <= offset:
        # A timestamp change with identical size is a rewrite, not an
        # append. The trailing guard cannot detect edits near the start.
        return None
    if guard_digest(archive, offset) != guard:
        return None  # 前缀被原地改写：整档标准解析
    return offset, False


def read(project, session_id: str, name: str, archive: Path) -> Hit | None:
    directory = entry_dir(project, session_id)
    if directory is None:
        return None
    if name == STATE:
        _drop_legacy_pickle(directory)
    path = _entry_file(directory, name)
    io_path = win_long_path(path)
    if name == STATE_COMPACT:
        try:
            raw = io_path.read_bytes()
            if len(raw) < 8 or raw[:4] != _COMPACT_MAGIC:
                return None
            header_len = struct.unpack(">I", raw[4:8])[0]
            if header_len <= 0 or 8 + header_len > len(raw):
                return None
            header = json.loads(raw[8:8 + header_len])
            validated = _validate_envelope(header, archive)
            if validated is None:
                return None
            payload = json.loads(zlib.decompress(raw[8 + header_len:]))
            if not isinstance(payload, dict):
                return None
            return Hit(payload, validated[0], validated[1])
        except Exception:
            return None
    try:
        payload = json.loads(io_path.read_bytes())
    except Exception:
        return None
    validated = _validate_envelope(payload, archive)
    if validated is None:
        return None
    return Hit(payload, validated[0], validated[1])


def _drop_legacy_pickle(directory: Path) -> None:
    """FORMAT_VERSION 3 起缓存一律 JSON：旧版 state.pkl 只作废清理，绝不再反序列化。"""
    try:
        win_long_path(directory / "state.pkl").unlink(missing_ok=True)
    except OSError:
        pass


def write(project, session_id: str, name: str, payload: dict, position_entry: dict, *, max_bytes: int | None = None) -> bool:
    """原子写入；任何失败或超出写字节限额都静默放弃（下次照常完整解析）。"""
    directory = entry_dir(project, session_id)
    if directory is None:
        return False
    envelope = {
        "format": FORMAT_VERSION,
        "schema": schema_signature(),
        "python": python_key(),
        "position": position_entry,
    }
    path = _entry_file(directory, name)
    written_bytes = 0
    try:
        from .mutations import atomic_write, atomic_write_bytes
        if name == STATE_COMPACT:
            header_bytes = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            body_bytes = zlib.compress(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                level=1,
            )
            raw_bytes = _COMPACT_MAGIC + struct.pack(">I", len(header_bytes)) + header_bytes + body_bytes
            if max_bytes is not None and len(raw_bytes) > max_bytes:
                return False
            win_long_path(directory).mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path, raw_bytes, durable=False, mode=0o600 if os.name != "nt" else None)
            written_bytes = len(raw_bytes)
        else:
            blob = dict(payload)
            blob.update(envelope)
            text = json.dumps(blob, ensure_ascii=False, separators=(",", ":"))
            if max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
                return False
            win_long_path(directory).mkdir(parents=True, exist_ok=True)
            # Derived replay caches are validated by digest on read and can always be
            # rebuilt from source archives, so skip hardware fsync during directory scans.
            atomic_write(path, text, durable=False, mode=0o600 if os.name != "nt" else None)
            written_bytes = win_long_path(path).stat().st_size
        if name in (STATE, STATE_COMPACT):
            _drop_legacy_pickle(directory)
            sibling = _entry_file(directory, STATE_COMPACT if name == STATE else STATE)
            try:
                win_long_path(sibling).unlink(missing_ok=True)
            except OSError:
                pass
    except Exception:
        # 缓存文件写失败只影响下次的启动速度，不值得打断调用方。
        return False
    try:
        _schedule_prune(directory.parent.parent.parent, written_bytes)
    except OSError:
        pass
    return True


def _schedule_prune(root: Path, written: int = 0) -> None:
    """Coalesce cache maintenance; never scan the cache on the calling thread.

    Capture the root before dispatch: tests, profiles and embedded clients may
    change CODEPULSE_CACHE_DIR while a previous root is still being pruned.
    """
    now = time.monotonic()
    with _prune_lock:
        _prune_written[root] = _prune_written.get(root, 0) + written
        if root in _prune_pending:
            return
        if now - _prune_last.get(root, float('-inf')) < PRUNE_INTERVAL and _prune_written[root] < PRUNE_WRITE_BYTES:
            return
        _prune_pending.add(root)
        _prune_last[root] = now
        _prune_written[root] = 0
        # Keep bookkeeping bounded when callers use disposable cache roots.
        for old in tuple(_prune_last)[:-128]:
            if old not in _prune_pending:
                _prune_last.pop(old, None)
                _prune_written.pop(old, None)

    def maintain():
        try:
            prune_budget(root=root)
        except Exception:
            logging.getLogger(__name__).debug("会话缓存预算清理失败", exc_info=True)
        finally:
            with _prune_lock:
                _prune_pending.discard(root)
                again = _prune_written.get(root, 0) >= PRUNE_WRITE_BYTES
            # Writes arriving during this scan may have crossed the next batch.
            if again:
                _schedule_prune(root)

    try:
        threading.Thread(target=maintain, name='codepulse-cache-prune', daemon=True).start()
    except (RuntimeError, OSError):
        with _prune_lock:
            _prune_pending.discard(root)


def forget(project, session_id: str) -> None:
    directory = entry_dir(project, session_id)
    if directory is not None:
        shutil.rmtree(win_long_path(directory, force=True), ignore_errors=True)


def _dir_tree_bytes(directory: Path) -> int:
    total = 0
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(win_long_path(current)) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def prune_budget(*, root: Path | None = None) -> None:
    """超预算时按条目最近更新时间淘汰最旧的会话；正在写入的条目最新，不会被误删。"""
    root = cache_root() if root is None else root
    if root is None:
        return
    total = 0
    doc_dir = root / "document-layout"
    if doc_dir.is_dir():
        try:
            from .documents.document_layout import prune_cache as prune_document_cache

            prune_document_cache(root=doc_dir)
        except Exception:
            logging.getLogger(__name__).debug("文档排版缓存清理失败", exc_info=True)
        total += _dir_tree_bytes(doc_dir)
    sessions = root / "sessions"
    entries: list[tuple[float, int, Path]] = []
    try:
        with os.scandir(win_long_path(sessions)) as proj_it:
            for project_entry in proj_it:
                if not project_entry.is_dir(follow_symlinks=False):
                    continue
                proj_dir = sessions / project_entry.name
                try:
                    with os.scandir(win_long_path(proj_dir)) as sess_it:
                        for sess_entry in sess_it:
                            if not sess_entry.is_dir(follow_symlinks=False):
                                continue
                            sess_dir = proj_dir / sess_entry.name
                            size, newest = 0, 0.0
                            try:
                                with os.scandir(win_long_path(sess_dir)) as files_it:
                                    for item in files_it:
                                        if item.is_file(follow_symlinks=False):
                                            stat = item.stat(follow_symlinks=False)
                                            size += stat.st_size
                                            if stat.st_mtime > newest:
                                                newest = stat.st_mtime
                            except OSError:
                                continue
                            entries.append((newest, size, sess_dir))
                            total += size
                except OSError:
                    continue
        if total <= BUDGET_BYTES:
            return
        for _newest, size, entry in sorted(entries):
            if total <= BUDGET_BYTES:
                break
            shutil.rmtree(win_long_path(entry, force=True), ignore_errors=True)
            total -= size
    except OSError:
        return


__all__ = ["Hit", "STATE", "STATE_COMPACT", "META", "cache_root", "entry_dir", "forget", "fingerprint",
           "guard_digest", "meta_cache_path", "position", "prune_budget", "read", "read_list_index",
           "schema_signature", "write", "write_list_index"]
