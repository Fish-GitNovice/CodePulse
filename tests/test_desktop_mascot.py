"""左下角「大肥鱼」伙伴：尺寸、动作调度、眨眼、主题适配与绘制。

这些用例**不等真实时间**：动画时钟是 `QElapsedTimer`，等一秒的写法会让整个
套件慢到没人愿意跑。需要"动作已播完"时，把起始时刻改成很久以前
（`_motion = (名字, -10000)`），一次 `_tick()` 就会走到终态。
"""
from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from codepulse.desktop.shell import desktop_mascot as mascot
from codepulse.desktop.theme import desktop_theme as theme


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def whale(qapp):
    view = mascot.MascotView(size=64, seed=7)
    yield view
    view.pause()
    view.deleteLater()


@pytest.fixture
def restore_theme():
    before = theme.current()
    yield
    theme.set_theme(before)


def test_fit_side_clamps_to_the_supported_range():
    assert mascot.fit_side(10_000) == mascot.MAX_SIDE
    # 角落里真放不下时返回 0，由窗口决定"这一档不画伙伴"，而不是硬塞一个迷你鲸鱼。
    assert mascot.fit_side(0) == 0
    assert mascot.fit_side(mascot.MIN_SIDE) == 0
    assert mascot.MIN_SIDE <= mascot.fit_side(400) <= mascot.MAX_SIDE


def test_canvas_leaves_room_for_the_motion(whale):
    # 画布比内容大一圈：跳起来、甩尾巴才不会被控件边缘裁掉。
    assert whale.width() == whale.height() == round(64 * mascot.CANVAS_RATIO)
    assert whale.size() == whale.minimumSize()
    whale.set_side(80)
    assert whale.side == 80
    assert whale.width() == round(80 * mascot.CANVAS_RATIO)


def test_mascot_never_swallows_mouse_events(whale):
    # 伙伴是装饰：压在对话区上面，但点击要穿透到下面的正文。
    assert whale.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert whale.focusPolicy() == Qt.FocusPolicy.NoFocus


def test_unknown_motion_is_rejected(whale):
    with pytest.raises(ValueError):
        whale.play("dance")


def test_enter_plays_once_and_closes_the_eyes(whale):
    whale.enter()
    assert whale.active_motion == "enter"
    assert whale.eye_open == 0.0
    whale.play("bob")
    whale.enter()
    # 切会话不该让鲸鱼再游一遍。
    assert whale.active_motion == "bob"


def test_random_motion_never_repeats_the_previous_one(whale):
    seen = []
    for _ in range(60):
        name = whale._pick()
        assert name != whale._last_motion
        whale._last_motion = name
        seen.append(name)
    assert set(seen) == set(mascot.MOTIONS)


def test_blink_closes_then_reopens_the_eyes(whale):
    whale.blink()
    assert whale._blink_start is not None
    # 眨眼是「开→闭→开」的一条 cos 曲线：t=0 时眼睛还是睁的，t=0.5 才合上。
    whale._blink_start = whale._clock.elapsed() - mascot.BLINK_MS // 2
    whale._tick()
    assert whale.eye_open < 0.2
    # 过了 BLINK_MS 自己收掉，眼睛回到全开。
    whale._blink_start = whale._clock.elapsed() - mascot.BLINK_MS - 1
    whale._tick()
    assert whale._blink_start is None


def test_finished_motion_returns_to_rest_and_stops_the_ticker(whale):
    whale.play("hop")
    whale._motion = ("hop", -10_000)
    whale._tick()
    assert whale.active_motion is None
    assert whale._pose["dy"] == pytest.approx(0.0)
    assert whale._pose["sx"] == pytest.approx(1.0)
    assert not whale._ticker.isActive()


def test_pause_stops_every_timer(whale):
    whale.enter()
    whale.blink()
    whale.pause()
    assert not whale._ticker.isActive()
    assert not whale._idle.isActive()
    assert not whale._blink.isActive()


def test_painting_leaves_visible_pixels(whale):
    whale.enter()
    whale._motion = ("enter", -10_000)
    whale._tick()
    image = whale.grab().toImage()
    assert not image.isNull()
    opaque = sum(1 for y in range(0, image.height(), 4) for x in range(0, image.width(), 4)
                 if image.pixelColor(x, y).alpha() > 200)
    # 入场动画收尾时鲸鱼已经完全落定，画布上必须有一大块不透明的身体。
    assert opaque > 40


def test_glyph_cache_follows_the_theme(whale, restore_theme):
    whale._ensure_glyph()
    first = whale._glyph_key
    assert first is not None and first[0] == whale.side
    theme.set_theme(theme.DARK if not theme.is_dark() else theme.LIGHT)
    whale._ensure_glyph()
    assert whale._glyph_key != first, "换主题必须重建着色位图，否则鲸鱼会留着上一档的颜色"
    assert whale._glyph_key[2] == theme.is_dark()
