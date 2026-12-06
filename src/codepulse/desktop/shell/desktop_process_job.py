"""把桌面主进程绑进 Windows Job Object，主进程一死，整棵进程树被内核回收。

为什么需要这一层（而不是只靠 ``closeEvent`` 里手工 kill）：

* **Windows 没有"父死子亡"的默认语义。** 主进程退出（包括崩溃、任务管理器
  结束任务、``taskkill /F``）后，它拉起的 shell、预览服务器、渲染子进程会被
  重新挂到别的父进程下继续跑。``background_hub`` 里登记的是 Python 的
  ``Popen`` 对象——主进程一崩，那些对象随之消失，再没有任何人知道该杀谁。
* **应用层清理只能覆盖"正常关窗"这一条路。** ``closeEvent`` / ``aboutToQuit``
  都是进程还活着时才有机会执行；强杀和崩溃走不到。
* Job Object 是内核对象：句柄一关（进程退出时内核自动关），``KILL_ON_JOB_CLOSE``
  就让 job 里的所有进程一起结束，不需要任何 Python 代码参与。

约束：

* **只处理 Windows。** POSIX 由各 shell 自己的进程组/会话语义负责，这里 no-op。
* **绑定失败绝不阻断启动。** 进程可能已经被外层（IDE、CI、Windows Terminal）
  放进别的 job，嵌套绑定在旧系统上会失败；这时按降级处理，仍然依靠应用层清理
  与启动对账，但会记一条 warning——"以为有保护其实没有"比没有保护更危险。
* **句柄必须活到进程退出。** 提前 ``CloseHandle`` 等于立刻杀掉所有子进程，
  所以句柄只存在模块级变量里，不做显式释放。
* 子进程默认继承 job（除非用 ``CREATE_BREAKAWAY_FROM_JOB`` 且 job 允许），
  所以 ``QProcess`` 起的独立渲染进程、``subprocess`` 起的后台命令都在保护范围内。
"""

from __future__ import annotations

import ctypes
import logging
import os

logger = logging.getLogger(__name__)

# JOBOBJECTINFOCLASS::JobObjectExtendedLimitInformation
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
# JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE：job 最后一个句柄关闭时终止所有成员。
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
# JOB_OBJECT_LIMIT_BREAKAWAY_OK：允许**显式**用 CREATE_BREAKAWAY_FROM_JOB
# 创建的子进程脱离本 job。自动化后台服务要活过窗口关闭（它是常驻服务，不是
# 窗口的附属品），必须走这条豁免；普通子进程不带那个标志，照样被 job 收掉。
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800

# 模块级持有：句柄的生命周期必须等于进程生命周期（见模块 docstring）。
_job_handle: int | None = None
# 最近一次失败原因；``job_status()`` 读它，便于诊断"到底有没有绑上"。
_last_error = ""
# 绑定前是否已经在别的 job 里（IDE / CI / 沙箱常这么做）。嵌套时
# CREATE_BREAKAWAY_FROM_JOB 不保证生效，常驻服务可能因此无法脱离。
_pre_bound = False


def _extended_limit_information():
    """按 Win32 布局定义 JOBOBJECT_EXTENDED_LIMIT_INFORMATION。

    只在调用时构造结构体类，避免模块导入期就碰 ctypes 的窗口类型。
    指针宽度的字段一律用 ``c_size_t``（即 ULONG_PTR），32/64 位都能对上。
    """

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    return _ExtendedLimitInformation


def _fail(reason: str) -> bool:
    """记录失败原因并留一条 warning；返回 False 便于各分支直接 return。"""
    global _last_error
    _last_error = reason
    logger.warning("Job Object 未绑定，降级为应用层清理 + 启动对账：%s", reason)
    return False


def _already_in_a_job(kernel32) -> bool:
    """当前进程在绑定之前是否已经在某个 job 里（嵌套场景）。"""
    try:
        kernel32.IsProcessInJob.restype = ctypes.c_int
        kernel32.IsProcessInJob.argtypes = (
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        )
        flag = ctypes.c_int(0)
        if not kernel32.IsProcessInJob(kernel32.GetCurrentProcess(), None, ctypes.byref(flag)):
            return False
        return bool(flag.value)
    except (OSError, AttributeError):
        return False


def bind_process_job() -> bool:
    """把当前进程放进一个 ``KILL_ON_JOB_CLOSE`` 的 job；返回是否绑定成功。

    幂等：重复调用直接返回上次结果。非 Windows 平台返回 ``False``（无操作）。
    任何失败都只记 warning、不抛异常——这是启动路径上的体验兜底，不是硬依赖。
    """
    global _job_handle, _pre_bound
    if os.name != "nt":
        return False
    if _job_handle is not None:
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.SetInformationJobObject.argtypes = (
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_uint32,
        )
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.GetCurrentProcess.argtypes = ()
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)

        _pre_bound = _already_in_a_job(kernel32)

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return _fail(f"CreateJobObject 失败 (error={ctypes.get_last_error()})")

        info = _extended_limit_information()()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        configured = kernel32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not configured:
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            return _fail(f"SetInformationJobObject 失败 (error={error})")

        assigned = kernel32.AssignProcessToJobObject(handle, kernel32.GetCurrentProcess())
        if not assigned:
            # 进程已在别的 job 里且不允许嵌套（旧系统/受限宿主）时会走到这里。
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            return _fail(f"AssignProcessToJobObject 失败 (error={error})")

        _job_handle = int(handle)
        return True
    except (OSError, AttributeError, TypeError) as exc:  # noqa: BLE001 - 绑定不许阻断启动
        return _fail(f"调用 Win32 失败：{exc}")


def job_bound() -> bool:
    """当前进程是否已经绑上（测试与诊断用）。"""
    return _job_handle is not None


def pre_bound() -> bool:
    """绑定前是否已经在别的 job 里（嵌套）；嵌套下 breakaway 不保证生效。"""
    return _pre_bound


def job_status() -> dict[str, object]:
    """绑定状态快照：``bound`` 是否生效、``error`` 失败原因、``platform`` 平台。"""
    return {
        "bound": _job_handle is not None,
        "error": _last_error,
        "platform": os.name,
        "nested": _pre_bound,
    }
