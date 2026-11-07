"""对话区阅读栏薄纱：对比度预算、逐行反推，以及"画在父级"的落笔位置。

这一层解决的是"浅色小字压在亮壁纸上读不清"，所以断言围绕两件事：

* **预算**——按壁纸亮度反推的纱必须把正文底色压/抬到阈值以内，且已经读得清的行不补纱；
* **落笔**——底板只能盖住消息列（滚动条槽与两侧留白照常透壁纸），而且必须画在
  对话区的父级上：`ChatTranscript` 自己收不到 `paintEvent`（整块被视口盖住）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.chat import desktop_chat
from codepulse.desktop.chat import desktop_scrim as scrim
from codepulse.desktop.theme import desktop_theme as theme


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    yield app


@pytest.fixture(autouse=True)
def _restore_theme():
    before = theme.current()
    yield
    theme.set_theme(before)


class _Transcript(QWidget):
    """`reading_lane_stops` 需要的最小接口：一个视口，其余走真实 QWidget。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.view = QWidget(self)

    def viewport(self):
        return self.view


def _host(size=(240, 180), brightness=255, opacity=40):
    """假窗口：只有壁纸与玻璃偏好是薄纱关心的。"""
    window = QWidget()
    window.resize(*size)
    photo = QPixmap(*size)
    photo.fill(QColor(brightness, brightness, brightness))
    window._background_scaled = photo
    window.preferences = SimpleNamespace(glass_opacity=opacity)
    return window


def _lane(qapp, *, brightness=255, view=(200, 150), host_size=(240, 180), opacity=40):
    window = _host(host_size, brightness, opacity)
    transcript = _Transcript(window)
    transcript.setGeometry(0, 0, *view)
    transcript.view.setGeometry(0, 0, *view)
    return window, transcript


# ── 对比度预算 ───────────────────────────────────────────────

def test_luminance_matches_wcag_definition():
    assert scrim.relative_luminance(QColor(0, 0, 0)) == 0
    assert abs(scrim.relative_luminance(QColor(255, 255, 255)) - 1) < 1e-9
    assert abs(scrim.relative_luminance(QColor(255, 0, 0)) - .2126) < 1e-3
    # QColor / QRgb / 三元组三种写法等价，绘制与采样两条路径不会算岔。
    assert scrim.relative_luminance(0xFFFFFF) == scrim.relative_luminance((255, 255, 255))
    assert scrim.relative_luminance((0, 0, 0)) == 0


def test_dark_theme_dims_only_what_is_too_bright():
    dark = scrim.lane_scrim(0.0, dark=True, veil_alpha=.3)
    assert dark is None, "壁纸本来就暗：不该补纱"
    bright = scrim.lane_scrim(1.0, dark=True, veil_alpha=.3)
    assert bright is not None
    assert (bright.red(), bright.green(), bright.blue()) == scrim.MAIN_PANEL_TINT[theme.DARK]
    assert scrim.MIN_ALPHA < bright.alphaF() <= scrim.MAX_ALPHA


def test_light_theme_lifts_only_what_is_too_dark():
    light = scrim.lane_scrim(1.0, dark=False, veil_alpha=.3)
    assert light is None, "底色本来就够亮：不该补纱"
    dark = scrim.lane_scrim(0.0, dark=False, veil_alpha=.3)
    assert dark is not None
    assert (dark.red(), dark.green(), dark.blue()) == scrim.MAIN_PANEL_TINT[theme.LIGHT]
    assert scrim.MIN_ALPHA < dark.alphaF() <= scrim.MAX_ALPHA


@pytest.mark.parametrize("wallpaper", [0.05, 0.2, 0.45, 0.8, 1.0])
def test_dark_scrim_composite_meets_the_ceiling(wallpaper):
    veil = .4
    color = scrim.lane_scrim(wallpaper, dark=True, veil_alpha=veil)
    tint = scrim.relative_luminance(scrim.MAIN_PANEL_TINT[theme.DARK])
    base = veil * tint + (1 - veil) * wallpaper          # 面板纱之后的正文底色
    if color is None:
        assert base <= scrim.DARK_CEILING, "说了不用补纱，就得本来就达标"
        return
    alpha = color.alphaF()
    composite = alpha * scrim.relative_luminance(color) + (1 - alpha) * base
    assert composite <= scrim.DARK_CEILING + 1e-3, "补了纱仍然压不住亮部"


@pytest.mark.parametrize("wallpaper", [0.0, 0.2, 0.5, 0.9, 1.0])
def test_light_scrim_composite_meets_the_floor(wallpaper):
    veil = .4
    color = scrim.lane_scrim(wallpaper, dark=False, veil_alpha=veil)
    tint = scrim.relative_luminance(scrim.MAIN_PANEL_TINT[theme.LIGHT])
    base = veil * tint + (1 - veil) * wallpaper
    if color is None:
        assert base >= scrim.LIGHT_FLOOR
        return
    alpha = color.alphaF()
    composite = alpha * scrim.relative_luminance(color) + (1 - alpha) * base
    assert composite >= scrim.LIGHT_FLOOR - 1e-3


def test_panel_veil_alpha_follows_the_glass_preference(qapp):
    faint = scrim.main_panel_veil_alpha(_host(opacity=10))
    strong = scrim.main_panel_veil_alpha(_host(opacity=40))
    assert 0 <= faint < strong <= 1
    assert scrim.main_panel_veil_alpha(QWidget()) == pytest.approx(
        sum(scrim.MAIN_PANEL_VEIL_ALPHAS[theme.current()]) / 3 / 255,
        abs=.02), "拿不到偏好时按全强度算，宁可补厚"


# ── 逐行反推 ─────────────────────────────────────────────────

def test_row_luminances_take_the_brightest_cell_of_each_row():
    image = QImage(64, 32, QImage.Format.Format_ARGB32)
    image.fill(QColor(0, 0, 0))
    with QPainter(image) as painter:                # 左右半图：亮部只占一格
        painter.fillRect(48, 0, 16, 32, QColor(255, 255, 255))
    rows = scrim.row_luminances(image, image.rect(), rows=4, columns=4)
    assert len(rows) == 4
    assert all(value > .9 for value in rows), "行内有一处刺眼，整行就得按它算"
    assert scrim.row_luminances(QImage(), image.rect()) == []
    assert scrim.row_luminances(image, QRect()) == []


def test_lane_stops_keep_a_single_bright_row_covered():
    rows = [0.0] * 8
    rows[4] = 1.0
    stops = scrim.lane_stops(rows, dark=True, veil_alpha=.3)
    assert stops is not None
    assert stops[0][0] == 0.0 and stops[-1][0] == 1.0
    alphas = [color.alphaF() for _, color in stops]
    assert alphas[4] > scrim.MIN_ALPHA
    assert alphas[3] > 0 and alphas[5] > 0, "只往厚里平滑：邻行也得跟着补"
    assert alphas[0] == 0 and alphas[-1] == 0


def test_lane_stops_stay_silent_when_nothing_needs_help():
    assert scrim.lane_stops([], dark=True, veil_alpha=.3) is None
    assert scrim.lane_stops([0.0, 0.05, 0.1], dark=True, veil_alpha=.3) is None
    assert scrim.lane_stops([1.0, .9], dark=False, veil_alpha=.3) is None


def test_lane_stops_single_row_spans_the_whole_gradient():
    stops = scrim.lane_stops([1.0], dark=True, veil_alpha=.3)
    assert [position for position, _ in stops] == [0.0]
    assert stops[0][1].alphaF() > scrim.MIN_ALPHA


# ── 采样入口与缓存 ───────────────────────────────────────────

def test_reading_lane_stops_need_a_wallpaper(qapp):
    theme.set_theme(theme.DARK)
    _window, transcript = _lane(qapp)
    transcript.window()._background_scaled = QPixmap()
    assert scrim.reading_lane_stops(transcript) is None
    assert scrim.paint_reading_lane(transcript, QPainter()) is False


def test_reading_lane_stops_account_for_the_glass_veil(qapp):
    theme.set_theme(theme.DARK)
    window, transcript = _lane(qapp, brightness=200, opacity=10)
    faint_veil = scrim.reading_lane_stops(transcript)
    window.preferences = SimpleNamespace(glass_opacity=40)
    dense_veil = scrim.reading_lane_stops(transcript)
    assert faint_veil is not None
    # 面板本身纱越厚，阅读栏要补的就该越少（两个档位的目标一致）；厚到不需要补时
    # `lane_stops` 会直接返回 `None`（见 `test_lane_stops_stay_silent_when_nothing_needs_help`）。
    if dense_veil is not None:
        assert max(color.alphaF() for _, color in dense_veil) <= max(
            color.alphaF() for _, color in faint_veil)


def test_reading_lane_stops_reuse_the_cached_gradient(qapp):
    theme.set_theme(theme.DARK)
    _window, transcript = _lane(qapp, brightness=255)
    first = scrim.reading_lane_stops(transcript)
    assert first is not None
    assert scrim.reading_lane_stops(transcript) is first, "重绘不该重新采样壁纸"
    transcript.view.resize(160, 120)
    assert scrim.reading_lane_stops(transcript) is not first, "几何变了必须重算"


# ── 落笔位置 ─────────────────────────────────────────────────

def test_reading_lane_plate_covers_the_message_column_only(qapp):
    theme.set_theme(theme.DARK)
    _window, transcript = _lane(qapp)
    transcript.setGeometry(40, 30, 160, 120)
    transcript.view.setGeometry(0, 0, 140, 120)
    canvas = QImage(240, 180, QImage.Format.Format_ARGB32)
    canvas.fill(QColor(255, 255, 255))
    with QPainter(canvas) as painter:
        assert scrim.paint_reading_lane(transcript, painter) is True
    # 白纸(255)被压到 ~168：正文列确实补了一层纱。阈值只用来区分"压暗了"和
    # "没压"（另一条用例守着深色壁纸下完全不补），不再钉死具体浓度。
    assert canvas.pixelColor(60, 60).lightness() < 200, "亮壁纸上的正文列必须压暗"
    assert canvas.pixelColor(40 + 150, 60) == QColor(255, 255, 255), "滚动条槽不补纱"
    assert canvas.pixelColor(10, 10) == QColor(255, 255, 255), "底板之外原样"


def test_reading_lane_plate_skips_a_dark_wallpaper(qapp):
    theme.set_theme(theme.DARK)
    _window, transcript = _lane(qapp, brightness=20)
    canvas = QImage(240, 180, QImage.Format.Format_ARGB32)
    canvas.fill(QColor(20, 20, 20))
    with QPainter(canvas) as painter:
        assert scrim.paint_reading_lane(transcript, painter) is False
    assert canvas.pixelColor(60, 60) == QColor(20, 20, 20)


def test_transcript_stage_paints_the_plate_under_the_messages(qapp):
    """对话区自己收不到 paintEvent，底板必须由舞台这一层画（记在回归里）。"""
    theme.set_theme(theme.DARK)
    stage = desktop_chat.TranscriptStage()
    stage.resize(240, 180)
    stage._background_scaled = QPixmap(240, 180)
    stage._background_scaled.fill(QColor(255, 255, 255))
    stage.preferences = SimpleNamespace(glass_opacity=40)
    transcript = _Transcript(stage)
    transcript.setGeometry(40, 30, 160, 120)
    transcript.view.setGeometry(0, 0, 140, 120)
    stage.transcript = transcript
    stage.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    stage.show()
    qapp.processEvents()

    transcript.hide()
    qapp.processEvents()
    baseline = stage.grab().toImage()

    transcript.show()
    qapp.processEvents()
    frame = stage.grab().toImage()
    ratio = frame.devicePixelRatio()
    # 取点要避开圆角：逻辑 (110, 90) 是消息列正中，(10, 10) 在底板之外。
    center = (round(110 * ratio), round(90 * ratio))
    outside = (round(10 * ratio), round(10 * ratio))
    assert frame.pixelColor(*center) != baseline.pixelColor(*center), "舞台没把底板画出来"
    assert frame.pixelColor(*outside) == baseline.pixelColor(*outside), "底板之外不该被涂"

    transcript.hide()
    qapp.processEvents()
    assert stage.grab().toImage().pixelColor(*center) == baseline.pixelColor(*center), "没在对话时不该补纱"
    stage.close()
