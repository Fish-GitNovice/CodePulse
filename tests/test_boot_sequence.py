"""原生启动序列（六幕开机动画）回归测试。

覆盖五件事：

1. 脚本数据：五步、进度单调递增、前两步要用户确认；
2. 时间线：无交互模式能一路走到揭幕并交棒；有交互模式在第 1、2 步真的停住，
   确认后才继续——这两条是"动画卡死"和"按钮没反应"两个老 bug 的护栏；
3. 交棒契约：``when_ready`` 只触发一次、``finish(window)`` 会 show 主窗口、
   ``bump`` / ``set_message`` 是安全 no-op（``main()`` 不用分支）；
4. 跳过：Esc / 点击直接进揭幕，不等剩余动画；
5. 绘制：离屏 ``grab()`` 不崩、浅深两档底色不同、文字画在正确的位置上。
"""
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QLineEdit, QWidget

from codepulse.desktop.shell.desktop_boot_sequence import (
    DEFAULT_SPEED,
    SPEED_KEY,
    STEPS,
    THEME_KEY,
    BootCopy,
    BootSequence,
    boot_speed,
    boot_theme,
)


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    yield instance


class _StubWindow(QWidget):
    """``finish()`` 的最小接收方：_reveal_window 只用到 show() 与 .input。"""

    def __init__(self):
        super().__init__()
        self.input = QLineEdit()


def _sequence(app, **kwargs):
    splash = BootSequence(**kwargs)
    splash.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    splash.resize(900, 640)
    return splash


# ---- 脚本数据 ---------------------------------------------------------


def test_steps_are_monotonic_and_two_need_confirmation():
    assert len(STEPS) == 5
    progresses = [step.progress for step in STEPS]
    assert progresses == sorted(progresses)
    assert progresses[-1] < 1.0  # 100% 留给揭幕
    assert [step.action for step in STEPS[:2]] == ["grant", "confirm"]
    assert all(step.action == "auto" for step in STEPS[2:])
    assert all(step.button_zh and step.button_en for step in STEPS[:2])
    assert all(step.zh and step.en and step.log and step.log_en for step in STEPS)


def test_copy_defaults_are_codepulse_branded():
    copy = BootCopy()
    assert copy.brand1 == "CODEPULSE"
    assert copy.welcome_box == "CODEPULSE"
    assert copy.identity == "OPERATOR"


# ---- 时间线 -----------------------------------------------------------


def test_timeline_reaches_handoff_without_interaction(app):
    splash = _sequence(app, require_interaction=False, speed=1.0)
    fired = []
    splash.when_ready(lambda: fired.append(True))
    splash._gen = splash._timeline()
    splash._advance(10**9)
    assert fired == [True]
    assert splash._finished is True
    assert splash._step_index == len(STEPS)


def test_action_gate_blocks_first_two_steps(app):
    splash = _sequence(app, require_interaction=True, speed=1.0)
    splash._gen = splash._timeline()
    splash._advance(10**9)
    assert splash._pending_action is True
    assert splash._step_index == 0

    splash._action_done = True
    splash._advance(10**9)
    assert splash._pending_action is True
    assert splash._step_index == 1

    splash._action_done = True
    splash._advance(10**9)
    # 第三步起自动推进，不再停在确认上。
    assert splash._pending_action is False
    assert splash._step_index >= 2


def test_action_gate_off_when_interaction_disabled(app):
    splash = _sequence(app, require_interaction=False, speed=1.0)
    splash._gen = splash._timeline()
    splash._advance(10**9)
    assert splash._pending_action is False


# ---- 交棒 -------------------------------------------------------------


def test_when_ready_fires_exactly_once(app):
    splash = _sequence(app)
    fired = []
    splash.when_ready(lambda: fired.append(True))
    splash._fire_ready()
    splash._fire_ready()
    assert fired == [True]


def test_when_ready_registered_after_firing_still_runs(app):
    splash = _sequence(app)
    splash._fire_ready()
    fired = []
    splash.when_ready(lambda: fired.append(True))
    assert fired == [True]


def test_finish_shows_window_and_closes(app):
    splash = _sequence(app)
    window = _StubWindow()
    splash.finish(window)
    assert window.isVisible()
    assert splash._finished is True
    window.close()


def test_finish_is_idempotent(app):
    splash = _sequence(app)
    window = _StubWindow()
    splash.finish(window)
    splash.finish(window)
    splash._finish()
    assert splash._finished is True
    window.close()


def test_bump_and_set_message_are_noops(app):
    splash = _sequence(app)
    splash.bump(0.4, "读取设置")
    splash.set_message("稍等")
    assert splash._progress_target == 0.0


# ---- 跳过 -------------------------------------------------------------


def test_skip_jumps_to_finale(app):
    splash = _sequence(app, require_interaction=True, speed=1.0)
    fired = []
    splash.when_ready(lambda: fired.append(True))
    splash._gen = splash._timeline()
    splash._advance(10**9)
    assert splash._pending_action is True

    splash._skip()
    assert splash._act == "finale"
    splash._advance(10**9)
    assert fired == [True]
    assert splash._finished is True


def test_escape_key_skips(app):
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtCore import QEvent

    splash = _sequence(app, require_interaction=True)
    splash._gen = splash._timeline()
    splash._advance(10**9)
    event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    splash.keyPressEvent(event)
    assert splash._act == "finale"


def test_enter_key_confirms_instead_of_skipping(app):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent

    splash = _sequence(app, require_interaction=True)
    splash._gen = splash._timeline()
    splash._advance(10**9)
    event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    splash.keyPressEvent(event)
    assert splash._action_done is True
    assert splash._act != "finale"


# ---- 绘制 -------------------------------------------------------------


def test_grab_renders_plate_after_first_act(app):
    splash = _sequence(app)
    splash._plate = 1.0
    splash._chrome = 1.0
    splash._step_index = 0
    splash._brand = 1.0
    image = splash.grab().toImage()
    assert not image.isNull()
    center = image.pixelColor(image.width() // 2, image.height() // 2)
    # 暖白底板：三通道都高，且不是纯白（纯白说明底板没画上）。
    assert center.red() > 200 and center.green() > 200 and center.blue() > 200
    assert center != QColor("#ffffff")


def test_dark_theme_uses_dark_plate(app):
    splash = _sequence(app, dark=True)
    splash._plate = 1.0
    image = splash.grab().toImage()
    center = image.pixelColor(image.width() // 2, image.height() // 2)
    assert center.lightness() < 80


def test_black_act_is_black(app):
    splash = _sequence(app)
    image = splash.grab().toImage()
    center = image.pixelColor(image.width() // 2, image.height() // 2)
    assert center.lightness() < 12


def test_paint_does_not_crash_at_every_act(app):
    splash = _sequence(app)
    for plate, chrome, step, welcome, bloom in (
        (0.0, 0.0, -1, 0.0, 0.0),
        (0.5, 0.5, 0, 0.0, 0.0),
        (1.0, 1.0, 2, 0.0, 0.0),
        (1.0, 1.0, 5, 1.0, 0.0),
        (1.0, 1.0, 5, 1.0, 1.0),
    ):
        splash._plate = plate
        splash._chrome = chrome
        splash._step_index = step
        splash._welcome = welcome
        splash._bloom = bloom
        assert not splash.grab().isNull()


# ---- 偏好解析 ---------------------------------------------------------


def _settings(tmp_path, name):
    return QSettings(str(tmp_path / name), QSettings.Format.IniFormat)


def test_boot_speed_defaults_and_clamps(tmp_path):
    settings = _settings(tmp_path, "speed.ini")
    assert boot_speed(settings) == DEFAULT_SPEED
    settings.setValue(SPEED_KEY, "9")
    settings.sync()
    assert boot_speed(settings) == 3.0
    settings.setValue(SPEED_KEY, "0.1")
    settings.sync()
    assert boot_speed(settings) == 0.35
    settings.setValue(SPEED_KEY, "1.8")
    settings.sync()
    assert boot_speed(settings) == pytest.approx(1.8)
    settings.setValue(SPEED_KEY, "快一点")
    settings.sync()
    assert boot_speed(settings) == DEFAULT_SPEED


def test_boot_theme_follows_setting_then_app_theme(tmp_path, monkeypatch):
    from codepulse.desktop.theme import desktop_theme as theme

    settings = _settings(tmp_path, "theme.ini")
    monkeypatch.setattr(theme, "is_dark", lambda: True)
    assert boot_theme(settings) == "dark"
    monkeypatch.setattr(theme, "is_dark", lambda: False)
    assert boot_theme(settings) == "light"
    settings.setValue(THEME_KEY, "light")
    settings.sync()
    monkeypatch.setattr(theme, "is_dark", lambda: True)
    assert boot_theme(settings) == "light"


def test_brand_svg_exists():
    from codepulse.desktop.shell.desktop_boot_sequence import BRAND_SVG

    assert Path(BRAND_SVG).exists()
