"""单实例守卫与"旧窗口别覆盖新改动"的档案守卫。

这两个机制防的是同一件事：桌面上同时活着多个 CodePulse 窗口时，
各自内存里的设置快照在关闭时互相覆盖，用户看到界面"被回退到旧版本"。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings

from codepulse.desktop.shell import desktop_instance
from codepulse.desktop.settings import desktop_settings


# ── 单实例守卫 ────────────────────────────────────────────────

def test_second_acquire_in_the_same_process_is_refused():
    first = desktop_instance.SingleInstance("CodePulseTest.Mutex.Refused")
    second = desktop_instance.SingleInstance("CodePulseTest.Mutex.Refused")
    try:
        assert first.acquire() is True
        assert second.acquire() is False
    finally:
        first.release()
        second.release()


def test_release_makes_the_name_acquirable_again():
    name = "CodePulseTest.Mutex.Reacquire"
    first = desktop_instance.SingleInstance(name)
    assert first.acquire() is True
    first.release()

    second = desktop_instance.SingleInstance(name)
    try:
        assert second.acquire() is True, "释放后应当能重新拿到"
    finally:
        second.release()


def test_release_is_idempotent():
    instance = desktop_instance.SingleInstance("CodePulseTest.Mutex.Idempotent")
    instance.acquire()
    instance.release()
    instance.release()  # 再释放一次不该抛


def test_a_fresh_name_is_always_acquirable():
    instance = desktop_instance.SingleInstance("CodePulseTest.Mutex.Fresh")
    try:
        assert instance.acquire() is True
    finally:
        instance.release()


def test_activate_reports_false_when_no_window_matches():
    # 用一个不可能存在的标题，避免依赖当前桌面是否真开着 CodePulse。
    assert desktop_instance.activate_existing_window("CodePulseNoSuchWindow测试标题") is False


def test_the_lock_actually_crosses_processes(tmp_path):
    """真跑两个进程：单实例守卫的整个价值就在"跨进程"这一点上。

    同进程内两次 acquire 只能证明对象状态，证明不了互斥体名字是否真的
    落在同一个内核对象上（曾经踩过：名字不同 → 两个窗口都以为自己独占）。
    """
    import subprocess
    import sys

    name = "CodePulseTest.CrossProcessRegression"
    holder = tmp_path / "hold.py"
    holder.write_text(
        "import sys, time\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "from codepulse.desktop.shell.desktop_instance import SingleInstance\n"
        f"i = SingleInstance({name!r})\n"
        "print(i.acquire(), flush=True)\n"
        "time.sleep(20)\n",
        encoding="utf-8",
    )
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "from codepulse.desktop.shell.desktop_instance import SingleInstance\n"
        f"print(SingleInstance({name!r}).acquire())\n",
        encoding="utf-8",
    )

    process = subprocess.Popen([sys.executable, str(holder)], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "True", "持有者应当先拿到锁"
        blocked = subprocess.run([sys.executable, str(probe)],
                                 capture_output=True, text=True, timeout=30)
        assert blocked.stdout.strip() == "False", blocked.stderr
    finally:
        process.terminate()
        process.wait(timeout=15)
    released = subprocess.run([sys.executable, str(probe)],
                              capture_output=True, text=True, timeout=30)
    assert released.stdout.strip() == "True", "持有者退出后应当能重新拿到"


# ── 档案守卫 ────────────────────────────────────────────────

def profile(tmp_path: Path) -> QSettings:
    target = tmp_path / "desktop.ini"
    settings = desktop_settings.open_desktop_settings(
        target, legacy=QSettings(str(tmp_path / "legacy.ini"), QSettings.Format.IniFormat))
    settings.setValue("preferences/theme", "dark")
    settings.sync()
    return settings


def test_stamp_is_none_for_a_missing_file(tmp_path):
    settings = QSettings(str(tmp_path / "never-written.ini"), QSettings.Format.IniFormat)
    settings.setFallbacksEnabled(False)
    assert desktop_settings.profile_stamp(settings) is None


def test_untouched_profile_is_not_reported_as_overwritten(tmp_path):
    settings = profile(tmp_path)
    stamp = desktop_settings.profile_stamp(settings)
    assert stamp is not None
    assert desktop_settings.overwritten_by_another_process(settings, stamp) is False


def test_another_writer_is_detected(tmp_path):
    """复刻真实故障：两个窗口各持一份快照，后写的覆盖先写的。"""
    settings = profile(tmp_path)
    stamp = desktop_settings.profile_stamp(settings)   # 窗口 A 启动时读到的状态
    assert desktop_settings.overwritten_by_another_process(settings, stamp) is False

    # 窗口 B 写入自己的选择（模拟 B 关闭时落盘）。
    other = QSettings(settings.fileName(), QSettings.Format.IniFormat)
    other.setFallbacksEnabled(False)
    time.sleep(0.01)
    other.setValue("preferences/theme", "light")
    other.sync()

    # A 关闭时应当知道自己手里的快照已经过期。
    assert desktop_settings.overwritten_by_another_process(settings, stamp) is True


def test_unknown_stamp_never_blocks_a_write(tmp_path):
    """拿不到 stamp 时按"放过"处理：宁可能写，不能因为读不到就永久锁死。"""
    settings = profile(tmp_path)
    assert desktop_settings.overwritten_by_another_process(settings, None) is False


def test_missing_file_after_stamp_is_not_treated_as_overwrite(tmp_path):
    settings = profile(tmp_path)
    stamp = desktop_settings.profile_stamp(settings)
    Path(settings.fileName()).unlink()
    # 档案没了：不是"被别人改过"，调用方该怎么写还怎么写。
    assert desktop_settings.overwritten_by_another_process(settings, stamp) is False


# ── main() 的接线 ────────────────────────────────────────────

def test_main_guards_on_the_single_instance_before_building_a_window(monkeypatch, tmp_path):
    """第二个实例必须在构造窗口之前就退出 —— 否则又是个会覆盖设置的窗口。"""
    from PySide6.QtGui import QFont

    from codepulse.desktop import desktop_glass
    from codepulse.desktop.shell import desktop_launch

    calls = []

    class RefusingInstance:
        def acquire(self):
            calls.append("acquire")
            return False

        def release(self):
            calls.append("release")

    monkeypatch.setattr(desktop_instance, "SingleInstance", RefusingInstance)
    monkeypatch.setattr(desktop_instance, "activate_existing_window",
                        lambda *a, **k: calls.append("activate") or True)
    monkeypatch.setattr(desktop_instance, "notify_already_running",
                        lambda *a, **k: calls.append("notify"))

    class StubWindow:
        """替身：只要 `_text_font` 存在，且构造被调用时立刻失败。"""

        @staticmethod
        def _text_font(*_a, **_k):
            return QFont()

        def __init__(self, *_a, **_k):
            raise AssertionError("第二个实例不该构造窗口")

    monkeypatch.setattr(desktop_glass, "SilverDesktopApp", StubWindow)

    class FakeSignal:
        def connect(self, *_a, **_k):
            pass

    class FakeApp:
        def setApplicationName(self, *_a):
            pass

        def setStyle(self, *_a):
            pass

        def setFont(self, *_a):
            pass

        def exec(self):
            raise AssertionError("第二个实例不该进入事件循环")

        aboutToQuit = FakeSignal()

    monkeypatch.setattr(desktop_glass.typography, "configure_high_dpi", lambda: None)
    monkeypatch.setattr(desktop_glass, "load_user_fonts", lambda: None)
    monkeypatch.setattr(desktop_glass.QApplication, "instance", staticmethod(lambda: FakeApp()))

    desktop_launch.main()

    assert calls == ["acquire", "activate", "notify"], calls


def test_close_event_skips_the_geometry_write_when_another_process_won():
    """档案被别的进程改过时，关闭窗口不该再写回几何这一份旧快照。"""
    import inspect

    from codepulse.desktop import desktop_glass

    source = inspect.getsource(desktop_glass.SilverDesktopApp.closeEvent)
    assert "_profile_stale()" in source, "closeEvent 必须查档案是否已被别人改写"
    geometry_block = source.split("_profile_stale()")[1]
    assert "setValue(\"geometry\"" in geometry_block.split("for selector")[0]
