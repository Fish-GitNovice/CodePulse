"""主进程 Job Object：绑定失败要降级，绑定成功后子进程随主进程一起被回收。"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from codepulse.desktop.shell import desktop_process_job as job


def test_bind_is_noop_off_windows(monkeypatch):
    monkeypatch.setattr(job, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(job, "_job_handle", None)
    assert job.bind_process_job() is False
    assert job.job_bound() is False


def test_bind_failure_degrades_without_raising(monkeypatch):
    """拿不到 kernel32（或结构体不匹配）时只返回 False，绝不把启动拖崩。"""
    monkeypatch.setattr(job, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(job, "_job_handle", None)

    def unavailable(*_args, **_kwargs):
        raise OSError("kernel32 unavailable")

    monkeypatch.setattr(job.ctypes, "WinDLL", unavailable)
    assert job.bind_process_job() is False
    assert job.job_bound() is False


def test_bind_is_idempotent(monkeypatch):
    monkeypatch.setattr(job, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(job, "_job_handle", 1234)
    # 已绑定时不再碰 ctypes：连 WinDLL 都不该被调用。
    monkeypatch.setattr(job.ctypes, "WinDLL", lambda *a, **k: pytest.fail("重复绑定不该再进内核"))
    assert job.bind_process_job() is True


def test_job_status_reports_platform_when_unbound(monkeypatch):
    monkeypatch.setattr(job, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(job, "_job_handle", None)
    monkeypatch.setattr(job, "_last_error", "")
    assert job.bind_process_job() is False
    status = job.job_status()
    assert status["bound"] is False
    assert status["platform"] == "posix"
    # 非 Windows 是正常 no-op，不该被记成失败原因。
    assert status["error"] == ""


def test_bind_failure_records_reason_for_diagnostics(monkeypatch):
    """降级必须留痕：否则用户会以为有内核兜底，其实没有。"""
    monkeypatch.setattr(job, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(job, "_job_handle", None)
    monkeypatch.setattr(job, "_last_error", "")

    def unavailable(*_args, **_kwargs):
        raise OSError("kernel32 unavailable")

    monkeypatch.setattr(job.ctypes, "WinDLL", unavailable)
    assert job.bind_process_job() is False
    status = job.job_status()
    assert status["bound"] is False
    assert "kernel32 unavailable" in str(status["error"])


_SCRIPT = r"""
import os, subprocess, sys
sys.path.insert(0, {src!r})
from codepulse.desktop.shell.desktop_process_job import bind_process_job
if not bind_process_job():
    print("BIND_FAILED", flush=True)
    sys.exit(2)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print(child.pid, flush=True)
os._exit(0)  # 模拟主进程被强杀：不给任何 Python 清理机会
"""


def _alive(pid: int) -> bool:
    """用内核句柄探活：已退出（含被杀后未回收）返回 False。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    SYNCHRONIZE = 0x00100000
    WAIT_TIMEOUT = 0x00000102
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Job Object 只在 Windows 生效")
def test_child_tree_dies_with_parent(tmp_path):
    """父进程 os._exit 后，它拉起的子进程必须被内核一并结束。"""
    src = Path(__file__).resolve().parents[1] / "src"
    completed = subprocess.run(
        [sys.executable, "-c", _SCRIPT.format(src=str(src))],
        capture_output=True, text=True, timeout=90,
    )
    if "BIND_FAILED" in completed.stdout:
        pytest.skip("当前宿主已在别的 job 中，嵌套绑定不可用")
    assert completed.returncode == 0, completed.stderr
    pid = int(completed.stdout.strip().splitlines()[-1])
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and _alive(pid):
            time.sleep(0.05)
        assert not _alive(pid), "父进程退出后子进程仍然存活"
    finally:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=15)


def test_detached_spawn_asks_to_break_away():
    """常驻服务（自动化后台）必须显式脱离 job，否则窗口一关就被内核收掉。"""
    from codepulse.automation import spawn

    if os.name != "nt":
        assert spawn.windows_hidden_process_kwargs(detached=True) == {"start_new_session": True}
        return
    flags = spawn.windows_hidden_process_kwargs(detached=True)["creationflags"]
    assert flags & spawn.CREATE_BREAKAWAY_FROM_JOB
    # 普通（非 detached）子进程不许带这个标志：后台命令必须跟着窗口一起收掉。
    assert not spawn.windows_hidden_process_kwargs()["creationflags"] & spawn.CREATE_BREAKAWAY_FROM_JOB


_BREAKAWAY_SCRIPT = r"""
import ctypes, os, subprocess, sys
sys.path.insert(0, {src!r})
from codepulse.automation.spawn import windows_hidden_process_kwargs
from codepulse.desktop.shell import desktop_process_job as job
if not job.bind_process_job():
    print("BIND_FAILED", flush=True)
    sys.exit(2)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
kernel32.IsProcessInJob.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))
kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
job_handle = ctypes.c_void_p(job._job_handle)

def in_our_job(pid):
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        flag = ctypes.c_int(0)
        if not kernel32.IsProcessInJob(handle, job_handle, ctypes.byref(flag)):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(flag.value)
    finally:
        kernel32.CloseHandle(handle)

inside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                          creationflags=subprocess.CREATE_NO_WINDOW)
try:
    outside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                               **windows_hidden_process_kwargs(detached=True))
except PermissionError as exc:
    # A nested job can still permit leaving our own job. Only skip if the
    # enclosing job actually refuses the creation request.
    if not job.pre_bound() or exc.winerror != 5:
        raise
    print("BREAKAWAY_DENIED", flush=True)
    sys.exit(3)
print(inside.pid, outside.pid, in_our_job(inside.pid), in_our_job(outside.pid), flush=True)
os._exit(0)   # 模拟主进程被强杀
"""


@pytest.mark.skipif(os.name != "nt", reason="Job Object 只在 Windows 生效")
def test_breakaway_child_is_not_in_the_job():
    """豁免必须真的生效：申请了 breakaway 的常驻服务不能被 job 收掉。

    只断言"不在我们的 job 里"——宿主（IDE/CI/沙箱）可能另有一层 job，那个
    子进程会留在外层，和本模块的语义无关。
    """
    src = Path(__file__).resolve().parents[1] / "src"
    completed = subprocess.run(
        [sys.executable, "-c", _BREAKAWAY_SCRIPT.format(src=str(src))],
        capture_output=True, text=True, timeout=90,
    )
    if "BIND_FAILED" in completed.stdout:
        pytest.skip("当前宿主已在别的 job 中，嵌套绑定不可用")
    if "BREAKAWAY_DENIED" in completed.stdout:
        pytest.skip("外层作业对象拒绝了创建独立子进程的请求")
    assert completed.returncode == 0, completed.stderr
    fields = completed.stdout.strip().splitlines()[-1].split()
    inside, outside = int(fields[0]), int(fields[1])
    try:
        assert fields[2] == "True", "普通子进程应该在 job 内"
        assert fields[3] == "False", "申请了 breakaway 的子进程仍在 job 内"
    finally:
        for pid in (inside, outside):
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15)
