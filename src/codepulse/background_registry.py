"""后台子进程的落盘登记与启动对账。

为什么需要（``background.py`` 的登记表只在内存里）：

* 主进程被强杀或崩溃时，内存登记表随进程一起消失，再没有任何人知道还有哪些
  子进程在跑。Windows 没有"父死子亡"的默认语义，它们会被重新挂到别的父进程下
  继续活着——``python -m http.server`` 能活好几天。
* Job Object 的 ``KILL_ON_JOB_CLOSE`` 兜得住"本进程树"，但兜不住 job 绑定本身
  失败、``CREATE_BREAKAWAY_FROM_JOB``、以及被外部启动器重新拉起的进程。
* 所以补最后一层：把 pid 落到磁盘，下次启动时按"记录还在、进程还在、且确实是
  同一个进程"三条同时成立才回收。

**防误杀是这里最要紧的事**——pid 会被系统复用，杀错就是杀别人的进程：

1. 进程不存活 → 只删记录。
2. 进程存活但创建时刻与记录相差超过 ``_START_TIME_TOLERANCE`` → pid 已被复用，
   只删记录。
3. 进程存活、创建时刻对得上 → 按进程树终止。

文件按 owner 主进程分开：``<CODEPULSE_HOME>/run/bg-<owner_pid>.json``。这样多实例
同时运行时，每个实例只对账"主人已经死掉"的那些文件，不会碰别人的子进程。
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import userdirs
from .child_env import runtime_environment

logger = logging.getLogger(__name__)

# pid 复用后新旧进程的创建时刻通常差几分钟以上，5 秒足够宽也足够安全。
_START_TIME_TOLERANCE = 5.0
_KILL_TIMEOUT = 10.0
# Windows: PROCESS_QUERY_LIMITED_INFORMATION / SYNCHRONIZE / STILL_ACTIVE
# ``WaitForSingleObject`` 需要 SYNCHRONIZE 权限，只有查询权限的句柄调它会直接
# 返回 WAIT_FAILED——那就等于没判，只能退回不可靠的退出码比较。
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_PROCESS_WAIT_ACCESS = _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE
_STILL_ACTIVE = 259
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102

_lock = threading.Lock()
_KERNEL32 = None
# 本进程创建时刻只查一次：``record()`` 每起一个后台任务都要写进记录，重复
# ``OpenProcess`` + ``GetProcessTimes`` 纯属浪费（而且值本来就不会变）。
_self_started_cache: tuple[int, float] | None = None


class _FileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


def _kernel32():
    """懒加载并缓存 kernel32 的函数签名。

    ``_wait_gone`` 以 20 ms 的节奏反复问"进程还在吗"，每次都重新 ``WinDLL``
    再重设一遍 argtypes 是纯开销。签名只取决于平台，定一次就够。
    """
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.GetProcessTimes.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    )
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    _KERNEL32 = kernel32
    return kernel32


# ── 进程身份 ──────────────────────────────────────────────────────
def _pid_alive(pid: int) -> bool:
    """进程是否仍在运行（不是"pid 有没有被占用"，还要看是否已退出）。

    **不能只看 ``GetExitCodeProcess`` 是否等于 ``STILL_ACTIVE``**：那是"还在跑"
    的哨兵值，同时也可能是一个真实的退出码——进程恰好以 259 退出时，旧写法
    会把它当成活的，于是记录永远不删、孤儿永远不清。``WaitForSingleObject``
    才是权威判据：句柄被 signal 说明进程已结束，超时说明还在跑。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = _kernel32()
        # 先要 SYNCHRONIZE（Wait 必需）；受限进程可能给不了，退回只查询权限，
        # 此时 Wait 会失败，下面再按退出码兜底判断。
        handle = kernel32.OpenProcess(_PROCESS_WAIT_ACCESS, False, pid)
        if not handle:
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            waited = kernel32.WaitForSingleObject(handle, 0)
            if waited == _WAIT_TIMEOUT:
                return True
            if waited == _WAIT_OBJECT_0:
                return False
            # WAIT_FAILED（句柄异常）时退回退出码判断，避免把"查不到"当成"已死"。
            code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _process_started(pid: int) -> float | None:
    """进程创建时刻（epoch 秒）；拿不到返回 ``None``，调用方据此放弃判定。"""
    if pid <= 0:
        return None
    return _windows_started(pid) if os.name == "nt" else _posix_started(pid)


def _self_started() -> float:
    """本进程的创建时刻；查不到返回 0.0（对账侧按"无法校验"保守跳过）。"""
    global _self_started_cache
    pid = os.getpid()
    if _self_started_cache is not None and _self_started_cache[0] == pid:
        return _self_started_cache[1]
    value = _process_started(pid)
    if value is None:
        return 0.0
    _self_started_cache = (pid, value)
    return value


def _windows_started(pid: int) -> float | None:
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        created, exited, kernel, user = (_FileTime() for _ in range(4))
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        ticks = (created.high << 32) | created.low
        # FILETIME 是 1601-01-01 起的 100ns 计数。
        return ticks / 10_000_000 - 11_644_473_600
    finally:
        kernel32.CloseHandle(handle)


def _posix_started(pid: int) -> float | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # comm 字段可能含空格和括号，从最后一个 ')' 之后开始切。
    tail = raw[raw.rfind(")") + 1:].split()
    if len(tail) < 20:
        return None
    try:
        start_ticks = int(tail[19])
        clock = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        return None
    boot = _boot_time()
    if not boot or not clock:
        return None
    return boot + start_ticks / clock


def _boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _wait_gone(pid: int, budget: float) -> bool:
    """在 ``budget`` 内等 pid 消失；返回是否确认已经不在。"""
    deadline = time.monotonic() + max(0.0, budget)
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


def _kill_tree(pid: int, *, budget: float = _KILL_TIMEOUT) -> bool:
    """按 pid 终止整棵进程树；返回**是否确认已经终止**。

    不能只看 ``taskkill`` 有没有抛异常：它可能返回非零退出码（进程被别的
    保护机制拦住、权限不足），此时调用方若当成成功删掉记录文件，就再也没
    有人知道这个孤儿存在了。所以一律回查进程是否真的消失。
    """
    wait = min(1.5, max(0.2, budget))
    if os.name == "nt":
        try:
            from .process_runtime import _taskkill_argv

            subprocess.run(
                _taskkill_argv(pid),
                capture_output=True,
                timeout=max(0.5, budget),
                env=runtime_environment(),
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return _wait_gone(pid, wait)
    try:
        pgid = os.getpgid(pid)
        if pgid == pid and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except (OSError, ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError, PermissionError):
            return False
    return _wait_gone(pid, wait)


# ── 记录文件 ──────────────────────────────────────────────────────
def _run_dir() -> Path:
    return userdirs.path("run")


def _registry_path(owner: int | None = None) -> Path:
    return _run_dir() / f"bg-{owner if owner is not None else os.getpid()}.json"


def _owner_of(path: Path) -> int | None:
    """从 ``bg-<pid>.json`` 解出 owner；不是这个格式返回 ``None``。"""
    stem = path.stem
    if not stem.startswith("bg-"):
        return None
    try:
        return int(stem[3:])
    except ValueError:
        return None


def _read(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict) -> None:
    from .mutations import atomic_write
    atomic_write(path, json.dumps(data, ensure_ascii=False, sort_keys=True), mode=0o600, durable=False)


# ── 对外接口 ──────────────────────────────────────────────────────
def _safe_command(command: str) -> str:
    """落盘的命令行必须脱敏。

    agent 完全可能跑过 ``curl -H "Authorization: Bearer sk-..."``——把原始命令
    写进用户目录等于把密钥抄了一份到磁盘上。先脱敏再截断，避免长私钥或跨
    200 字符边界的凭据被截短后逃过匹配。脱敏失败时宁可不记命令（返回空），
    也不要落一份可能是原文的东西。
    """
    text = str(command)
    try:
        from .secret_guard import redact

        text, _ = redact(text)
    except Exception:  # noqa: BLE001 - 脱敏失败不能阻断登记
        return ""
    return text[:200]


def _owner_still_running(owner: int, data: dict) -> bool:
    """owner 是否仍是**当初那个**实例。

    只看 ``_pid_alive(owner)`` 不够：pid 会被系统复用，上次那个 CodePulse 死了、
    pid 被别的程序占走之后，这个文件的孤儿就永远清不掉。所以记下 owner 的创建
    时刻做二次校验；对不上就说明是复用，该文件的子进程全是孤儿。
    """
    if not _pid_alive(owner):
        return False
    recorded = 0.0
    for entry in data.values():
        if isinstance(entry, dict):
            try:
                recorded = float(entry.get("owner_started", 0.0))
            except (TypeError, ValueError):
                recorded = 0.0
            break
    if not recorded:
        # 老格式（没有 owner_started）：只能按 pid 判，保守跳过。
        return True
    actual = _process_started(owner)
    if actual is None:
        return True  # 拿不到创建时刻就保守跳过，不误杀
    return abs(actual - recorded) <= _START_TIME_TOLERANCE


def _same_owner(entry: dict, owner_started: float) -> bool:
    """记录里的 owner 创建时刻是否与当前实例一致。"""
    try:
        recorded = float(entry.get("owner_started", 0.0))
    except (TypeError, ValueError):
        return False
    if not recorded or not owner_started:
        return False
    return abs(recorded - owner_started) <= _START_TIME_TOLERANCE


def record(pid: int, *, command: str = "", started: float | None = None) -> None:
    """登记一个刚拉起的后台子进程；任何失败都只记日志，不影响启动。"""
    try:
        actual = _process_started(pid)
        owner_started = _self_started()
        entry = {
            "pid": int(pid),
            "started": float(actual if actual is not None else (started or time.time())),
            "command": _safe_command(command),
            "owner_started": float(owner_started),
            "recorded_at": time.time(),
        }
        path = _registry_path()
        with _lock:
            data = _read(path)
            # 文件名是 ``bg-<pid>.json``，pid 会被系统复用：上次那个同 pid 的实例
            # 崩溃后留下记录，新实例沿用同一个文件名就会把两代记录混在一起。
            # 后果很严重——对账读到的 ``owner_started`` 可能是上一代的，判定
            # "owner 不是当初那个"，转头把我们自己刚起的任务当孤儿杀掉。
            # 所以先清掉不属于本代实例的条目。
            stale = [key for key, value in data.items()
                     if isinstance(value, dict)
                     and not _same_owner(value, entry["owner_started"])]
            for key in stale:
                data.pop(key, None)
            data[str(pid)] = entry
            _write(path, data)
    except (OSError, ValueError, TypeError):
        logger.debug("后台进程登记失败 pid=%s", pid, exc_info=True)


def forget(pid: int) -> None:
    """进程已退出，从记录里摘掉；文件空了就删掉。"""
    try:
        path = _registry_path()
        with _lock:
            data = _read(path)
            if data.pop(str(pid), None) is None:
                return
            if data:
                _write(path, data)
            else:
                path.unlink(missing_ok=True)
    except (OSError, ValueError):
        logger.debug("后台进程登记清理失败 pid=%s", pid, exc_info=True)


def pending_records(owner: int | None = None) -> list[dict]:
    """当前 owner 文件里的记录（诊断与测试用）。"""
    data = _read(_registry_path(owner))
    return [entry for entry in data.values() if isinstance(entry, dict)]


def reconcile(*, budget: float = 3.0) -> int:
    """回收上次运行遗留的后台子进程，返回真正终止的数量。

    只处理 owner 已经死掉的记录文件：owner 还活着说明那是另一个正在运行的实例
    （或本次运行自己刚写的），它的子进程不归本次启动管。

    ``budget`` 是**总**预算而不是单个进程的超时：遗留进程多的时候不能把关窗 /
    启动卡卡成 N 倍。预算耗尽的文件保留记录，留给下次启动继续清。
    任何异常都不外抛——这是启动路径上的兜底。
    """
    try:
        files = sorted(_run_dir().glob("bg-*.json"))
    except OSError:
        return 0
    killed = 0
    deadline = time.monotonic() + max(0.0, budget)
    for path in files:
        owner = _owner_of(path)
        if owner is None:
            continue
        with _lock:
            data = _read(path)
        if _owner_still_running(owner, data):
            continue
        complete = True
        for key, entry in data.items():
            if not isinstance(entry, dict):
                continue
            try:
                pid = int(entry.get("pid", key))
                started = float(entry.get("started", 0.0))
            except (TypeError, ValueError):
                continue
            if not _pid_alive(pid):
                continue
            actual = _process_started(pid)
            if actual is None:
                # 拿不到创建时刻就无法确认身份，宁可不杀：误杀无关进程的代价
                # 远高于留一个孤儿（下一层还有 Job Object）。
                logger.warning("无法确认遗留后台进程 %s 的身份，跳过回收", pid)
                continue
            if abs(actual - started) > _START_TIME_TOLERANCE:
                logger.info("pid %s 已被系统复用，跳过回收", pid)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                complete = False
                break
            if _kill_tree(pid, budget=min(remaining, _KILL_TIMEOUT)):
                killed += 1
                logger.info("回收遗留后台进程 pid=%s cmd=%s", pid, entry.get("command", ""))
            else:
                # 身份确认是我们的、但杀不掉：**不能删记录**，否则这个孤儿
                # 就永久失联了。留着让下次启动（或 Job Object）继续。
                complete = False
                logger.warning("遗留后台进程 pid=%s 终止失败，保留登记待下次启动重试", pid)
        if complete:
            try:
                path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001 - 删记录是收尾，失败不能带死整轮对账
                # 删不掉只会让下次启动再判一次（pid 已死 → 直接跳过），无害。
                logger.warning("删除遗留登记文件失败 %s", path, exc_info=True)
        else:
            logger.warning("对账未完成（预算耗尽或有进程杀不掉），%s 保留登记，留待下次启动", path.name)
    return killed
