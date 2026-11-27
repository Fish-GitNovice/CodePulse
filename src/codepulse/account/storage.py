"""会话落盘：加密、原子写、跨进程锁、登出标记、目录监听。

这一层的存在理由只有一个：**进程会死，文件不会**。所以每个写入口都必须假设
「上一次写可能被断电/被杀进程打断」，每个读入口都必须假设「磁盘上那份可能不是
自己写的」（同一台机器上可能同时开着 CLI、桌面端和后台任务）。

文件布局：

```
<config>/account/                       ← config 是用户根目录下的 account/
├─ keyblob                              ← 数据密钥（被 protector 包裹）
├─ protector.bin                        ← protector 密钥（Windows 上是 DPAPI 密文）
└─ auth/
   ├─ <id>.info                         ← 会话（明文 JSON + 字段级密文）
   ├─ <id>.info.logged-out              ← 登出标记：存在即视为未登录
   └─ <id>.<时间>.<pid>.<uuid>.info      ← 登出时留下的历史副本（最多保留 5 份）
```

四条约定，缺一条都会出事：

1. **登出标记先行**。先写 ``.logged-out`` 再清会话，最后才调服务端登出。这样
   即使进程在中间被杀，重启后也不会因为旧 ``.info`` 还在而「复活」会话。
2. **备份而非删除**。清理时把 ``.info`` 改名成带时间戳的副本；真要排查「为什么
   我明明登出了还是登着」时，这份副本是唯一证据。
3. **revision 单调递增**。写之前比对磁盘上的版本号，比自己新就放弃这次写
   （``StaleRevision``），让调用方重读。两个窗口同时刷新时才不会互相覆盖。
4. **写在解密成功之后**。读到的旧文件解不开（换了密钥/被篡改）就把它移到
   ``.unreadable-<时间>`` 副本里、原字节保留，但**不允许**直接覆盖——覆盖等于
   把用户唯一能回滚的东西烧掉。
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from cryptography.exceptions import InvalidTag
from filelock import FileLock, Timeout

from .crypto import FieldCodec, Keyring
from .session import AuthError, AuthSession, KeyMismatchError

AUTH_ID = "codepulse-desktop"
SESSION_PURPOSE = "codepulse-auth-session"
# 写入窗口：写完的 300ms 内忽略自己触发的文件事件，否则每次落盘都会引来一次
# 无意义的「外部变更」回调（监听器读到的正是自己刚写的字节）。
WRITE_QUIET_SECONDS = 0.3
# 外部删除但无登出标记时的复核延迟（对应上游 WB-44172 的处理方式）。
MISSING_RECHECK_SECONDS = 0.5
MAX_BACKUPS = 5
_WRITE_RETRIES = 8


class StorageError(AuthError):
    kind = "storage"


class StaleRevision(StorageError):
    """磁盘上的会话比内存里新：本次写会让另一份更新的会话倒退。"""

    kind = "stale"


def _now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-") + f"{int(time.time() * 1000) % 1000:03d}Z"


class FileSessionStorage:
    """会话文件的唯一读写口。

    ``codec`` 传进来时直接用（测试里可以塞一个固定密钥的编解码器），否则按
    ``keyblob`` 懒建——**懒建很重要**：密钥环初始化要敲 DPAPI，进程启动时
    如果只是读一下配置，不该为此付代价。
    """

    def __init__(self, config_dir, *, auth_id: str = AUTH_ID, clock: Callable[[], float] = time.time,
                 codec: FieldCodec | None = None, lock_timeout: float = 5.0):
        self.config_dir = Path(config_dir)
        self.auth_id = auth_id
        self.dir = self.config_dir / "auth"
        self.path = self.dir / f"{auth_id}.info"
        self.marker_path = self.dir / f"{auth_id}.info.logged-out"
        self._clock = clock
        self._codec = codec
        self._lock_timeout = lock_timeout
        self._revision = 0
        self._writing_until = 0.0
        self._key_error: str = ""
        self.last_error: str = ""
        self._lock = threading.RLock()

    # ── 密钥与编解码 ────────────────────────────────────────────────────
    @property
    def keyring(self) -> Keyring | None:
        """数据密钥环；不可用时返回 ``None``（此时只读内存，不落盘）。"""
        if self._codec is not None:
            return getattr(self._codec, "_keyring", None)
        try:
            ring = Keyring.load_or_create(self.config_dir)
        except (OSError, KeyMismatchError, ValueError, TypeError, InvalidTag) as exc:
            self._key_error = f"{type(exc).__name__}: {exc}"
            return None
        self._codec = FieldCodec(ring.data_key, purpose=SESSION_PURPOSE,
                                 resource_id=f"auth/{self.auth_id}.info")
        self._codec._keyring = ring                                          # type: ignore[attr-defined]
        return ring

    @property
    def available(self) -> bool:
        return self._codec is not None or self.keyring is not None

    def encryption_label(self) -> str:
        ring = self.keyring
        if ring is None:
            return f"不可用（{self._key_error or '未知原因'}）"
        return f"字段级 AES-256-GCM · {ring.describe()}"

    # ── 读 ──────────────────────────────────────────────────────────────
    def marker_token(self) -> str:
        """登出标记里的随机串；标记不存在时为空。"""
        try:
            return self.marker_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def logged_out(self) -> bool:
        return self.marker_path.exists()

    def revision(self) -> int:
        return self._peek_revision()

    def _peek_revision(self) -> int:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return 0
            return int(raw.get("revision", 0) or 0)
        except (OSError, ValueError, TypeError):
            return 0

    def load(self) -> AuthSession | None:
        """读出会话；标记存在、文件损坏或解不开都返回 ``None``。"""
        with self._lock:
            if self.logged_out():
                return None
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # 连 JSON 都不是：这份文件已经没有任何可读信息，但字节仍要留下
                # （改名而不是删除），否则「为什么突然要重新登录」永远查不清。
                if self.path.exists():
                    self._quarantine("corrupt")
                return None
            if not isinstance(raw, dict):
                if self.path.exists():
                    self._quarantine("corrupt")
                return None
            try:
                self._revision = int(raw.get("revision", 0) or 0)
            except (ValueError, TypeError) as exc:
                self._quarantine("corrupt")
                self.last_error = f"会话版本号损坏：{exc}"
                return None
            body = {key: value for key, value in raw.items() if key != "revision"}
            codec = self._codec or self._ensure_codec()
            if codec is None:
                return None
            try:
                decoded = codec.decode(body)
            except KeyMismatchError as exc:
                self._quarantine("key-mismatch")
                self.last_error = f"会话无法解密：{exc}"
                return None
            except (ValueError, KeyError, TypeError, InvalidTag) as exc:
                self._quarantine("corrupt")
                self.last_error = f"会话文件损坏：{exc}"
                return None
            try:
                return AuthSession.from_dict(decoded)
            except (KeyError, TypeError, ValueError) as exc:
                self._quarantine("corrupt")
                self.last_error = f"会话结构不合法：{exc}"
                return None

    def _ensure_codec(self) -> FieldCodec | None:
        if self._codec is not None:
            return self._codec
        self.keyring
        return self._codec

    # ── 写 ──────────────────────────────────────────────────────────────
    def save(self, session: AuthSession, *, expected_revision: int | None = None,
             expected_marker: str | None = None) -> int:
        """落盘并返回新的 revision。密钥不可用时抛 :class:`StorageError`。

        绝不静默写明文：``codec`` 拿不到就报错，由上层决定「只留在内存里，并
        告诉用户登录态不会被保存」。把令牌明文写到磁盘上是这里最不能有的降级。
        """
        if not session.usable():
            raise StorageError("会话没有可用的访问令牌，拒绝落盘")
        codec = self._ensure_codec()
        if codec is None:
            raise StorageError(f"本机加密不可用，登录态不会保存（{self._key_error or '密钥环初始化失败'}）")
        with self._lock, self._file_lock():
            if expected_marker is not None and self.marker_token() != expected_marker:
                raise StaleRevision("登录状态已被其他进程更新")
            disk_revision = self._peek_revision()
            if expected_revision is not None and disk_revision > expected_revision:
                raise StaleRevision(f"磁盘上的会话更新（{disk_revision} > {expected_revision}）")
            revision = max(disk_revision, self._revision) + 1
            payload = codec.encode(session.to_dict())
            payload["version"] = 1
            payload["revision"] = revision
            payload["auth_id"] = self.auth_id
            self._write_atomic(json.dumps(payload, ensure_ascii=False, indent=2))
            self._revision = revision
            # 登录成功即清掉上一次的登出标记，否则下次启动会「明明登录了却显示未登录」。
            try:
                self.marker_path.unlink()
            except OSError:
                pass
            return revision

    def _write_atomic(self, text: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        # Windows 上「目标文件正被另一个进程读」会以 EACCES/EPERM/EBUSY 形式失败，
        # 这类错误几十毫秒后就消失，重试比加锁更贴近真实原因。
        last: OSError | None = None
        for attempt in range(_WRITE_RETRIES):
            try:
                os.replace(temporary, self.path)
                self._writing_until = self._clock() + WRITE_QUIET_SECONDS
                return
            except OSError as exc:
                last = exc
                time.sleep(0.02 * (attempt + 1))
        try:
            temporary.unlink()
        except OSError:
            pass
        raise StorageError(f"写会话文件失败：{last}")

    def _quarantine(self, reason: str) -> None:
        """把读不懂的会话文件挪到一边（保留原字节），让登录流程能重新开始。"""
        target = self.path.with_name(f"{self.path.name}.{reason}-{_now_stamp()}")
        try:
            os.replace(self.path, target)
        except OSError:
            return

    # ── 锁 ──────────────────────────────────────────────────────────────
    def _file_lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        return _LockContext(FileLock(str(self.path) + ".lock", timeout=self._lock_timeout), self)

    def refresh_lock(self, *, timeout=30.0):
        """跨进程串行轮换令牌；独立于写锁，不阻塞退出标记落盘。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        return _LockContext(FileLock(str(self.path) + ".refresh.lock", timeout=timeout), self)

    # ── 登出 ────────────────────────────────────────────────────────────
    def begin_logout(self) -> str:
        """写登出标记，返回本次登出的随机串。

        标记内容为随机 UUID：另一个进程如果在此期间重新登录并写了新标记，清理时
        通过比对内容就能知道「这次登出已经被后来的登录取代」，于是放弃删除。
        """
        token = secrets.token_hex(16)
        with self._lock, self._file_lock():
            temporary = self.marker_path.with_name(f"{self.marker_path.name}.{os.getpid()}.{token}.tmp")
            temporary.write_text(token, encoding="utf-8")
            os.replace(temporary, self.marker_path)
        return token

    def finish_logout(self, token: str) -> bool:
        """登出收尾：把 ``.info`` 改成历史副本，保留登出标记。

        返回是否真的清理了。标记被别人覆盖（有进程重新登录了）时返回 ``False``，
        并**不动**会话文件——那份文件属于新的登录。
        """
        with self._lock, self._file_lock():
            # 新登录会删除旧标记；「已不存在」同样表示旧登出不能再清理。
            if not token or self.marker_token() != token:
                return False
            if self.path.exists():
                backup = self.path.with_name(f"{self.auth_id}.{_now_stamp()}.{os.getpid()}."
                                             f"{secrets.token_hex(4)}.info")
                try:
                    os.replace(self.path, backup)
                except OSError as exc:
                    self.last_error = f"清理会话文件失败：{exc}"
                    return False
                self._prune_backups()
            self._revision = 0
            return True

    def _prune_backups(self) -> None:
        try:
            backups = sorted(self.dir.glob(f"{self.auth_id}.*.info"),
                             key=lambda item: item.stat().st_mtime, reverse=True)
        except OSError:
            return
        for stale in backups[MAX_BACKUPS:]:
            try:
                stale.unlink()
            except OSError:
                continue

    # ── 监听 ────────────────────────────────────────────────────────────
    def watcher(self, callback: Callable[[], None]) -> "SessionWatcher":
        return SessionWatcher(self, callback)


class _LockContext:
    """``with`` 包装：拿不到锁就报出来，而不是无限等待把 UI 卡死。"""

    def __init__(self, lock: FileLock, storage: FileSessionStorage):
        self._lock = lock
        self._storage = storage

    def __enter__(self):
        try:
            self._lock.acquire()
        except Timeout as exc:
            raise StorageError("另一个进程正在写会话，请稍后重试") from exc
        return self

    def __exit__(self, *_exc):
        self._lock.release()
        return False


class SessionWatcher:
    """盯 ``auth`` 目录的变化。

    用 mtime 轮询而不是 ``ReadDirectoryChangesW``：会话文件一天改不了几次，轮询
    的代价可以忽略；而系统通知在「文件被 replace」时的语义各平台不一致，容易漏。
    退避从 250ms 起，连续失败翻倍到 30s，稳定 30s 后回落——和上游实现同构。
    """

    MIN_INTERVAL = 0.25
    MAX_INTERVAL = 30.0
    STABLE_RESET = 30.0

    def __init__(self, storage: FileSessionStorage, callback: Callable[[], None]):
        self.storage = storage
        self.callback = callback
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._signature = self.signature()

    def signature(self):
        try:
            stat = self.storage.path.stat()
            marker = self.storage.marker_path.stat()
            return (stat.st_mtime_ns, stat.st_size, marker.st_mtime_ns)
        except OSError:
            try:
                stat = self.storage.path.stat()
                return (stat.st_mtime_ns, stat.st_size, None)
            except OSError:
                return None

    def poll_once(self) -> bool:
        """比对一次签名；变了就回调并返回 ``True``（供测试直接驱动）。"""
        if self.storage._clock() < self.storage._writing_until:
            return False                 # 自己刚写的：忽略
        current = self.signature()
        if current == self._signature:
            return False
        self._signature = current
        try:
            self.callback()
        except Exception:                # 回调失败不能拖死监视线程
            logging.getLogger(__name__).debug("账号会话监听回调失败", exc_info=True)
        return True

    def start(self) -> "SessionWatcher":
        if self._thread is not None:
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="codepulse-auth-watch", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1.0)

    def _run(self) -> None:
        interval = self.MIN_INTERVAL
        healthy_since = time.monotonic()
        while not self._stop.wait(interval):
            try:
                self.poll_once()
                if time.monotonic() - healthy_since >= self.STABLE_RESET:
                    interval = self.MIN_INTERVAL
                    healthy_since = time.monotonic()
            except OSError:
                interval = min(self.MAX_INTERVAL, interval * 2)
                healthy_since = time.monotonic()
