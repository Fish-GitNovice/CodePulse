"""原生提示气泡必须是**圆角、带内边距、四角透明**的那一种，且每次都一样。

两个独立的坑，各自都只能靠实测发现：

1. **圆角要靠窗口带 alpha。** `TOOLTIP_STYLE` 里的 `border-radius` 只在窗口带
   alpha 时才成立：圆角之外那圈像素 alpha=0，合成时应当露出底下的界面。Windows
   后端只在窗口 flags 含 `FramelessWindowHint` 时才建分层窗口（`WS_EX_LAYERED`），
   而 Qt 给 `QTipLabel` 的 flags 是 `ToolTip | BypassGraphicsProxyWidget` 加一串
   title-bar 提示位——没有那一位。于是窗口是普通不透明窗口，alpha=0 的像素按
   RGB(0,0,0) 合成，气泡四角就顶着四个黑方块。

2. **Qt 会主动擦掉我们设的样式表。** `QTipLabel` 是进程级单例，Qt 复用同一个窗口
   弹每一条提示，并在 `reuseTip()` 里写 `setStyleSheet("/* */")`（实测模板 350
   字符 → 被换成 5 字符的空注释）。这条**复用路径不发 `Polish` 也不发 `Show`**，
   只在 `StyleChange` 上留痕。只挂前两个事件，就会出现"第一次弹是圆角带内边距、
   第二次变成方角零内边距"——同一操作两种结果。

断言分四层，缺任何一层都可能是"改了个看起来对的参数、屏幕上照旧"：

* 纯逻辑契约：标志位补得对、监听事件集合齐；
* 复用路径：样式与 padding 都还在（用户实测到的那次退化）；
* 外部擦除：不依赖 Qt 具体擦法的不变量——提示窗的样式表只可能是我们那份；
* 一次真弹窗：标志位 → 原生窗口是否分层 → 四角像素。
"""

import ctypes
import os

import pytest
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QFontMetrics, QHelpEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QToolTip, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_tooltip import (
    TIP_EVENTS,
    TIP_MAX_LINES,
    TIP_MAX_WIDTH,
    TIP_PLACE_EVENTS,
    TIP_SIDE_PROPERTY,
    TIP_STYLE_EVENTS,
    TOOLTIP_BG,
    TOOLTIP_FONT_SIZE,
    TOOLTIP_PADDING_X,
    TOOLTIP_RADIUS,
    active_tip_stylesheet,
    anchored_position,
    configure_tooltips,
    make_tip_bubble,
    preferred_side,
    wrap_tip_text,
)

TIP_PADDING = TOOLTIP_PADDING_X

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
BUBBLE_RGB = (34, 39, 47)  # TOOLTIP_DARK_BG (#22272f), host fixture runs in dark mode
TIP_TEXT = "更改权限"


def has_real_windowing() -> bool:
    """是否跑在真正的窗口平台上（离屏/最小平台没有合成器，也就没有 alpha 合成）。"""
    forced = os.environ.get("QT_QPA_PLATFORM", "").strip().lower()
    if forced:
        return forced not in {"offscreen", "minimal", "minimalegl"}
    app = QApplication.instance()
    if app is None:
        return True
    return app.platformName() not in {"offscreen", "minimal", "minimalegl"}


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def host(qapp):
    """一块醒目的底板：提示气泡浮在上面，四角应当露出它，而不是黑色。"""
    previous = theme.current()
    theme.set_theme("dark")
    widget = QWidget()
    widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
    widget.setStyleSheet("background: #ff3b30;")
    widget.resize(460, 260)
    widget.move(200, 200)
    widget.show()
    QTest.qWait(400)
    yield widget
    QToolTip.hideText()
    QTest.qWait(250)
    widget.close()
    QTest.qWait(150)
    theme.set_theme(previous)


def test_make_tip_bubble_adds_the_frameless_bit(qapp):
    """补上的就是 FramelessWindowHint，且不改变窗口类型、可重复调用。

    不断言"其它位一个没动"：`setWindowFlags` 自己会规整掉 Qt 在创建期才认的
    提示位（`BypassGraphicsProxyWidget` 之类），那是 Qt 的正常行为，不是我们
    动的手脚。真正要守的是窗口类型没被改掉、以及补位是幂等的。
    """
    tip = QLabel("x", None, Qt.WindowType.ToolTip | Qt.WindowType.BypassGraphicsProxyWidget)
    assert not tip.windowFlags() & Qt.WindowType.FramelessWindowHint, \
        "前提变了：Qt 已经自己带上这一位，这条用例就不再证明什么"

    make_tip_bubble(tip)

    flags = tip.windowFlags()
    assert flags & Qt.WindowType.FramelessWindowHint
    assert tip.windowType() == Qt.WindowType.ToolTip, "把提示窗改成了别的窗口类型"

    make_tip_bubble(tip)  # Polish 与 Show 都会调它，必须是幂等的
    assert tip.windowFlags() == flags
    tip.deleteLater()


def test_configure_tooltips_is_idempotent(qapp):
    configure_tooltips()
    guard = qapp._codepulse_tooltips
    configure_tooltips()
    assert qapp._codepulse_tooltips is guard, "重复配置装了两层事件过滤器"


def test_the_guard_watches_every_event_a_wipe_can_hide_behind(qapp):
    """三个事件各管一条路径，少一个就会漏掉一种"同一操作两种结果"。

    这条用例是**契约**，不是实现细节：`StyleChange` 是复用路径唯一的痕迹
    （Qt 在那里写 `/* */` 擦样式），`Polish` 是补 `FramelessWindowHint` 的唯一
    时机（原生窗口建好之后再补只会触发一次 hide/show）。谁"顺手简化"掉其中
    一个，屏幕上就会退化成方角或黑角气泡。
    """
    assert QEvent.Type.Polish in TIP_STYLE_EVENTS, "少了 Polish：黑角会回来"
    assert QEvent.Type.Show in TIP_STYLE_EVENTS, "少了 Show：首弹尺寸会按未套样式的字身定格"
    assert QEvent.Type.StyleChange in TIP_STYLE_EVENTS, "少了 StyleChange：方角零内边距会回来"


def _the_tip():
    tips = [w for w in QApplication.topLevelWidgets()
            if w.windowType() == Qt.WindowType.ToolTip and type(w).__name__ == "QLabel"]
    return tips[0] if tips else None


@pytest.mark.parametrize('text', [
    'echo JAVA_HOME=%JAVA_HOME% & dir /b "C:\\Program Files\\Java" ' * 12,
    'C:\\Users\\admin\\' + '很长的项目目录RiskGuard🙂/' * 20,
    'one\ntwo\nthree\nfour',
    'one\n\n\n\nthree',
])
def test_preview_wraps_even_unbroken_paths_and_limits_lines(qapp, text):
    font = QToolTip.font()
    width = 280
    wrapped = wrap_tip_text(text, font, width, max_lines=2)
    assert len(wrapped.splitlines()) == 2
    assert wrapped.endswith('…')
    assert all(QFontMetrics(font).horizontalAdvance(line) <= width + 1
               for line in wrapped.splitlines())
    assert '\ufffd' not in wrapped


def test_compact_tooltip_bounds_and_clean_path_wrapping(qapp):
    from codepulse.desktop.theme.desktop_typography import control_font
    assert TOOLTIP_FONT_SIZE <= 11
    assert TOOLTIP_RADIUS <= 12
    assert TIP_MAX_WIDTH <= 360
    assert TIP_MAX_LINES <= 5

    font = control_font(TOOLTIP_FONT_SIZE)
    inner_width = TIP_MAX_WIDTH - 2 * TOOLTIP_PADDING_X - 4
    path = r'C:\Users\admin\.codepulse\users\0db0f91525639196\chats\roadster-c-ramp\index.html'
    lines = wrap_tip_text(path, font, inner_width, max_lines=TIP_MAX_LINES).splitlines()
    assert 2 <= len(lines) <= TIP_MAX_LINES
    assert not lines[0].endswith(':')
    assert lines[0].endswith('\\')
    assert ''.join(lines) == path

    for sample in (
        f'open {path}',
        'https://docs.python.org/3/library/collections.abc.html#collections.abc.MutableMapping',
    ):
        wrapped = wrap_tip_text(sample, font, inner_width, max_lines=TIP_MAX_LINES).splitlines()
        assert all(not line.endswith(':') for line in wrapped)


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_long_native_tip_wraps_and_reuse_returns_to_a_small_bubble(qapp, host):
    from codepulse.desktop.theme.desktop_typography import ui_px
    configure_tooltips()
    anchor = QWidget(host)
    anchor.setGeometry(100, 150, 80, 30)
    anchor.show()
    raw = 'C:\\Users\\admin\\' + '目录RiskGuard🙂/' * 30
    anchor.setToolTip(raw)
    local = QPoint(10, 10)
    QApplication.sendEvent(anchor, QHelpEvent(QEvent.Type.ToolTip, local, anchor.mapToGlobal(local)))
    QTest.qWait(150)
    tip = _the_tip()
    assert tip is not None
    assert tip.width() <= min(ui_px(TIP_MAX_WIDTH), host.width() - 16)
    assert 2 <= len(tip.text().splitlines()) <= 6
    assert anchor.toolTip() == raw
    assert all(QFontMetrics(tip.font()).horizontalAdvance(line) <= tip.contentsRect().width()
               for line in tip.text().splitlines())
    before = tip.width()
    anchor.setToolTip('复制')
    QApplication.sendEvent(anchor, QHelpEvent(QEvent.Type.ToolTip, local, anchor.mapToGlobal(local)))
    QTest.qWait(150)
    tip = _the_tip()
    assert tip is not None and tip.text() == '复制'
    assert tip.width() < before / 2


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_reusing_the_tip_keeps_the_style_and_the_padding(qapp, host):
    """提示**还开着**的时候换一段文字——这是鼠标在同一条列表上挪动时的真实路径。

    `QTipLabel` 是进程级单例，Qt 在 `reuseTip()` 里用 `setStyleSheet("/* */")` 把
    我们的样式擦掉，而这条路径不发 `Polish`/`Show`。修之前实测：第一次弹
    `styled=True 余量=28`，复用一次就变成 `styled=False 余量=1`（方角、贴着字）。
    """
    configure_tooltips()
    point = host.mapToGlobal(QPoint(host.width() // 2, host.height() // 2))

    QToolTip.showText(point, "第一段文字", host)
    QTest.qWait(400)
    first = _the_tip()
    assert first is not None, "QToolTip 没弹出提示窗，用例无从断言"
    expected_style = active_tip_stylesheet()
    assert first.styleSheet() == expected_style, "首弹就没套上样式，前提不成立"

    QToolTip.showText(point, "第二段文字，明显更长一些", host)  # 提示没关：复用路径
    QTest.qWait(400)
    reused = _the_tip()
    assert reused is not None, "复用之后提示窗不见了"

    assert reused.styleSheet() == expected_style, (
        "复用路径把提示样式擦掉了——气泡会退化成方角、零内边距（用户实测过）")
    metrics = QFontMetrics(reused.font())
    text_width = max(metrics.horizontalAdvance(line)
                     for line in (reused.text() or "").splitlines())
    slack = reused.width() - text_width
    assert slack >= 2 * TIP_PADDING, (
        f"气泡没有 QSS padding：宽={reused.width()} 文字={text_width} 余量={slack}")


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_any_external_style_wipe_is_repaired(qapp, host):
    """不管**谁**把提示窗的样式擦掉，守卫都要补回来——不依赖 Qt 的具体擦除手法。

    上面那条用例锁的是 Qt 现在的行为（`reuseTip()` 写 `/* */`）。这条锁的是**不变量**
    本身：提示窗的样式表只可能是我们那份。将来 Qt 换一种擦法、或者我们自己某处
    不小心清了一次，都会在这里挂掉，而不是等到用户截图来问"为什么又是方角"。
    """
    configure_tooltips()
    point = host.mapToGlobal(QPoint(host.width() // 2, host.height() // 2))
    QToolTip.showText(point, "样式会被别人擦掉", host)
    QTest.qWait(400)
    tip = _the_tip()
    assert tip is not None, "QToolTip 没弹出提示窗，用例无从断言"
    expected_style = active_tip_stylesheet()
    assert tip.styleSheet() == expected_style, "前提不成立：首弹就没套上样式"

    tip.setStyleSheet("/* */")  # 模拟第三方（或 Qt）把样式抹掉
    QTest.qWait(200)
    assert tip.styleSheet() == expected_style, "样式被别人擦掉之后没有补回来"


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_the_real_tooltip_gets_a_layered_window_with_transparent_corners(qapp, host):
    """真弹一个提示，一路查到像素：标志位 → 分层窗口 → 四角露出底板。"""
    configure_tooltips()
    # 提示窗偶尔要几拍才建出来（同一条进程级单例被上一条用例收走过）。
    # 直接 `qWait(600)` 然后断言"一定在"会偶发假红，所以边等边试。
    tip = None
    for _attempt in range(3):
        QToolTip.showText(host.mapToGlobal(QPoint(host.width() // 2, host.height() // 2)),
                          TIP_TEXT, host)
        for _ in range(25):
            QTest.qWait(40)
            tip = _the_tip()
            if tip is not None:
                break
        if tip is not None:
            break
    assert tip is not None, "QToolTip 没弹出提示窗，用例无从断言"

    flags = tip.windowFlags()
    assert flags & Qt.WindowType.FramelessWindowHint, (
        f"提示窗没有 FramelessWindowHint，Windows 不会给它建分层窗口：flags={hex(int(flags))}")
    exstyle = ctypes.windll.user32.GetWindowLongPtrW(int(tip.winId()), GWL_EXSTYLE)
    assert exstyle & WS_EX_LAYERED, f"提示窗不是分层窗口：exstyle={hex(exstyle)}"

    screen = qapp.primaryScreen()
    dpr = screen.devicePixelRatio()
    geometry = tip.frameGeometry()
    x0, y0 = int(geometry.x() * dpr), int(geometry.y() * dpr)
    x1 = x0 + int(geometry.width() * dpr)
    y1 = y0 + int(geometry.height() * dpr)

    def sample(image, x, y):
        colour = image.pixelColor(x, y)
        return (colour.red(), colour.green(), colour.blue())

    shown = screen.grabWindow(0).toImage()
    centre = sample(shown, (x0 + x1) // 2, (y0 + y1) // 2)
    if centre == (0, 0, 0) and sample(shown, x0 - 5, y0 - 5) == (0, 0, 0):
        # 锁屏/无头 DWM 会话下 grabWindow(0) 整屏返回黑帧，改用 tip.grab() 直接校验本体与透明圆角 alpha。
        from PySide6.QtGui import QImage
        tip_img = tip.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
        c_px = tip_img.pixelColor(tip_img.width() // 2, tip_img.height() // 2)
        assert (c_px.red(), c_px.green(), c_px.blue()) == BUBBLE_RGB, (
            f"采样点没落在气泡本体上：centre={(c_px.red(), c_px.green(), c_px.blue())}"
        )
        for name, (cx, cy) in {
            "左上": (0, 0),
            "右上": (tip_img.width() - 1, 0),
            "左下": (0, tip_img.height() - 1),
            "右下": (tip_img.width() - 1, tip_img.height() - 1),
        }.items():
            px = tip_img.pixelColor(cx, cy)
            assert px.alpha() == 0, f"{name}角 alpha={px.alpha()} != 0，透明圆角未生效"
    else:
        assert centre == BUBBLE_RGB, f"采样点没落在气泡本体上：centre={centre}"

        corners = {"左上": (x0, y0), "右上": (x1 - 1, y0),
                   "左下": (x0, y1 - 1), "右下": (x1 - 1, y1 - 1)}
        with_tip = {name: sample(shown, *point) for name, point in corners.items()}

        for name, got in with_tip.items():
            assert got != BUBBLE_RGB, (
                f"{name}角是气泡本体的颜色 {got}：圆角没生效，四角是方的")

        OFFSET = 5
        outward = {"左上": (x0 - OFFSET, y0 - OFFSET), "右上": (x1 - 1 + OFFSET, y0 - OFFSET),
                   "左下": (x0 - OFFSET, y1 - 1 + OFFSET),
                   "右下": (x1 - 1 + OFFSET, y1 - 1 + OFFSET)}
        for name, point in outward.items():
            background = sample(shown, *point)
            got = with_tip[name]
            assert all(abs(a - b) <= 40 for a, b in zip(got, background)), (
                f"{name}角没有露出底下的界面：气泡角={got} 紧邻的底图={background}")

    # 收起提示并等它真的消失：`QTipLabel` 是进程级单例，留着不关会让下一条用例
    # 拿到已经析构的 C++ 对象（实测报 "Internal C++ object already deleted"）。
    QToolTip.hideText()
    QTest.qWait(400)


# ── 弹在哪：按锚点定位，不跟光标 ──────────────────────────────
#
# 这几条守的是"同一组件每次弹在同一处"。Qt 默认把提示摆在光标附近，并且在这一侧
# 没地方时自己翻到另一侧——同一个「完全访问」胶囊，气泡一会儿在下面、一会儿在
# 右下、一会儿在上面（用户拿三张截图说明过）。改成按锚点几何定位之后，位置只跟
# 控件有关，跟光标落在控件哪个角落无关。


def test_anchored_position_only_looks_at_the_anchor():
    # QRect(100, 300, 90, 32)：left=100 top=300 right=189 bottom=331
    # 外沿按半开区间算：右外沿 = 100+90 = 190，下外沿 = 300+32 = 332。
    # 水平居中 = left + (90-84)//2 = 103（左右各留 3px；不要用 QRect.center()，
    # 它按闭区间算，偶数宽度会偏 1px）
    anchor = QRect(100, 300, 90, 32)
    size = QSize(84, 36)
    assert anchored_position(size, anchor, "above") == QPoint(103, 256)
    assert anchored_position(size, anchor, "below") == QPoint(103, 340)
    assert anchored_position(size, anchor, "right") == QPoint(198, 298)
    assert anchored_position(size, anchor, "left") == QPoint(8, 298)


def test_anchored_position_leaves_the_same_gap_on_every_side():
    """四个方向的缝都恰好是 gap 像素——不能 `above` 满、`below` 少一格。"""
    anchor = QRect(100, 300, 90, 32)
    size = QSize(84, 36)
    above = anchored_position(size, anchor, "above", gap=10)
    below = anchored_position(size, anchor, "below", gap=10)
    right = anchored_position(size, anchor, "right", gap=10)
    left = anchored_position(size, anchor, "left", gap=10)
    assert anchor.top() - (above.y() + size.height()) == 10
    assert below.y() - (anchor.top() + anchor.height()) == 10
    assert right.x() - (anchor.left() + anchor.width()) == 10
    assert anchor.left() - (left.x() + size.width()) == 10


def test_anchored_position_aligns_along_the_perpendicular_axis():
    anchor = QRect(100, 300, 90, 32)
    size = QSize(84, 36)
    # right/left 的 align 管垂直对齐：start = 与锚点顶边对齐（卡片就是这么用的）
    assert anchored_position(size, anchor, "right", align="start") == QPoint(198, 300)
    assert anchored_position(size, anchor, "right", align="end") == QPoint(198, 296)
    # above/below 的 align 管水平对齐
    assert anchored_position(size, anchor, "above", align="start") == QPoint(100, 256)
    assert anchored_position(size, anchor, "above", align="end") == QPoint(106, 256)


def test_anchored_position_clamps_inside_the_window():
    bounds = QRect(0, 0, 400, 400)
    # 锚点贴着窗口顶边，气泡"上方"没地方 → 贴顶，而不是跑到窗口外面
    position = anchored_position(QSize(200, 40), QRect(10, 10, 60, 20), "above", bounds=bounds)
    assert position.y() == 0
    assert 0 <= position.x() <= bounds.right() - 200 + 1
    # 锚点贴着右边，气泡"右侧"没地方 → 贴右
    position = anchored_position(QSize(200, 40), QRect(340, 100, 60, 20), "right", bounds=bounds)
    assert position.x() == bounds.right() - 200 + 1


def test_preferred_side_follows_the_anchor_not_the_cursor(qapp):
    """下半部的控件弹上方、上半部的弹下方——判据是控件位置。"""
    window = QWidget()
    window.resize(400, 400)
    low = QWidget(window)
    low.setGeometry(10, 320, 80, 30)
    high = QWidget(window)
    high.setGeometry(10, 10, 80, 30)
    assert preferred_side(low) == "above"
    assert preferred_side(high) == "below"


def test_preferred_side_honours_an_explicit_declaration_and_ancestors(qapp):
    window = QWidget()
    window.resize(400, 400)
    group = QWidget(window)
    group.setGeometry(10, 320, 200, 60)
    group.setProperty(TIP_SIDE_PROPERTY, "above")
    inner = QWidget(group)
    inner.setGeometry(5, 5, 60, 20)

    assert preferred_side(group) == "above", "控件自己声明的方向没生效"
    assert preferred_side(inner) == "above", "祖先声明的方向没有往下传"
    group.setProperty(TIP_SIDE_PROPERTY, "right")
    assert preferred_side(inner) == "right", "显式声明应当压过默认规则"


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_a_real_tip_lands_above_its_anchor(qapp, host):
    """真走一遍 help event：气泡必须落在锚点**正上方**，不是光标旁边。"""
    configure_tooltips()
    host.setToolTip(TIP_TEXT)
    host.setProperty(TIP_SIDE_PROPERTY, "above")
    local = QPoint(host.width() - 6, host.height() - 6)   # 光标故意压在右下角
    QApplication.sendEvent(host, QHelpEvent(QEvent.Type.ToolTip, local, host.mapToGlobal(local)))
    QTest.qWait(500)
    tip = _the_tip()
    assert tip is not None, "QToolTip 没弹出提示窗，用例无从断言"

    anchor = QRect(host.mapToGlobal(QPoint(0, 0)), host.size())
    geometry = tip.geometry()
    assert geometry.bottom() < anchor.top(), (
        f"气泡没有落在锚点上方：气泡={geometry} 锚点={anchor}")
    assert abs(geometry.center().x() - anchor.center().x()) <= 2, (
        f"气泡没有水平居中对齐：气泡中心 x={geometry.center().x()} 锚点中心 x={anchor.center().x()}")


# ── 定位这一层：事件闸门、控件形状、以及"被挪走要拉回来" ──────────
#
# 用户的要求是"固定在稳定位置、不随内容滚动或布局变化而移动"。上面几条管的是
# "按锚点算"，下面三条管的是"算完了真的落在那里、且一直待在那里"。


def test_the_event_gate_does_not_swallow_the_place_only_events(qapp):
    """`Resize` 只在定位集合里，早先用样式集合做闸门会把它整个拦掉。

    这是"同一操作两种结果"的第三种形态：`Resize` 是复用路径里**唯一**在尺寸
    定下来之后到达的事件，拦掉它，气泡就停在按旧尺寸算的位置上——位置对了尺寸
    却不对，或者反过来。
    """
    assert TIP_PLACE_EVENTS <= TIP_EVENTS, "定位集合必须整体被闸门放行"
    assert QEvent.Type.Resize in TIP_EVENTS, "Resize 被闸门拦掉了，尺寸变了不会再摆"
    assert QEvent.Type.Move in TIP_PLACE_EVENTS, "少了 Move：Qt 自己那一手摆回来就没人纠"


def test_every_place_event_really_reaches_the_placer(qapp, monkeypatch):
    """上一条只查常量；这条查**行为**——常量对了闸门照样可能写错。

    `Resize` 在 `TIP_PLACE_EVENTS` 里、却不在 `TIP_STYLE_EVENTS` 里，闸门一旦写成
    `kind not in TIP_STYLE_EVENTS` 就会把它整条拦下，而常量断言完全看不出来。
    """
    configure_tooltips()
    guard = qapp._codepulse_tooltips
    tip = QLabel("x", None, Qt.WindowType.ToolTip | Qt.WindowType.BypassGraphicsProxyWidget)
    calls = []
    monkeypatch.setattr(guard, "_place", lambda widget: calls.append(widget))

    for kind in sorted(TIP_PLACE_EVENTS, key=lambda k: k.name):
        calls.clear()
        guard.eventFilter(tip, QEvent(kind))
        # 一次事件可能带出多次定位（`adjustSize()` 会引发 `Resize` 再绕回来一次），
        # 所以只要求"走到了定位"，不要求恰好一次。
        assert calls and all(call is tip for call in calls), (
            f"{kind.name} 被闸门拦掉了，没走到定位")
    tip.deleteLater()


def test_preferred_side_puts_a_tall_bar_on_its_side(qapp):
    """竖长条（侧栏分隔条 4x820）弹左右，不按"上下半部"判。

    按上下半部判会判到"下方"，再被窗口边界一夹，气泡就跑到窗口底边去——离把手
    十万八千里。这是探针在真窗口上实测到的（气泡 335,884，锚点 468,100）。
    """
    window = QWidget()
    window.resize(900, 820)
    left_bar = QWidget(window)
    left_bar.setGeometry(180, 0, 4, 820)
    right_bar = QWidget(window)
    right_bar.setGeometry(700, 0, 4, 820)
    assert preferred_side(left_bar) == "right", "左半边的竖长条该弹右侧"
    assert preferred_side(right_bar) == "left", "右半边的竖长条该弹左侧"


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_a_tip_moved_off_its_anchor_is_pulled_back(qapp, host):
    """Qt 自己也会摆一次提示窗（`QTipLabel::placeTip`，按光标算）。

    谁后动手取决于 Qt 内部顺序，所以不能只靠"我们摆得比它晚"。这条模拟最坏情况：
    气泡已经弹在正确位置了，再有人把它挪到别处——必须被拉回锚点旁。
    """
    configure_tooltips()
    host.setToolTip(TIP_TEXT)
    host.setProperty(TIP_SIDE_PROPERTY, "above")
    local = QPoint(host.width() - 6, host.height() - 6)
    QApplication.sendEvent(host, QHelpEvent(QEvent.Type.ToolTip, local, host.mapToGlobal(local)))
    QTest.qWait(500)
    tip = _the_tip()
    assert tip is not None, "QToolTip 没弹出提示窗，用例无从断言"

    anchor = QRect(host.mapToGlobal(QPoint(0, 0)), host.size())
    settled = QPoint(tip.pos())
    assert settled.y() + tip.height() - 1 < anchor.top(), "前提没成立：气泡本来就没在锚点上方"

    tip.move(settled.x() + 137, settled.y() + 211)   # 模拟被 Qt 按光标挪走
    QTest.qWait(120)
    assert QPoint(tip.pos()) == settled, (
        f"气泡被挪走后没有拉回锚点旁：被挪到 {tip.pos().toTuple()}，应当回到 {settled.toTuple()}")


def test_cjk_tooltip_padding_is_visually_symmetric(qapp):
    """CJK 提示气泡的上下与左右留白必须对称，不能上面空一截、下面贴着边。"""
    from PySide6.QtGui import QColor, QImage
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_tooltip import ensure_tip_style

    previous_size = typography._ui_font_size
    typography.load_bundled_fonts()
    try:
        for ui_size in (14, 15):
            typography.set_ui_font_size(ui_size)
            tip = QLabel("撤回消息")
            ensure_tip_style(tip)
            tip.setMargin(0)
            tip.setIndent(0)
            tip.adjustSize()
            dpr = 1.5
            image = QImage(round(tip.width() * dpr), round(tip.height() * dpr),
                           QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(dpr)
            image.fill(QColor(TOOLTIP_BG))
            tip.render(image)
            pill = image.pixelColor(image.width() // 2, 2)
            xs, ys = [], []
            for y in range(image.height()):
                for x in range(image.width()):
                    c = image.pixelColor(x, y)
                    if max(abs(c.red() - pill.red()), abs(c.green() - pill.green()),
                           abs(c.blue() - pill.blue())) > 40:
                        xs.append(x)
                        ys.append(y)
            assert xs and ys
            top = min(ys)
            bottom = image.height() - 1 - max(ys)
            left = min(xs)
            right = image.width() - 1 - max(xs)
            assert abs(top - bottom) <= round(dpr), (ui_size, top, bottom)
            assert abs(left - right) <= round(dpr), (ui_size, left, right)
            tip.deleteLater()
    finally:
        typography.set_ui_font_size(previous_size)


def test_anchor_rect_targets_individual_qtabbar_tabs(qapp):
    """QTabBar 的不同页签必须各自返回自己的矩形，不能共用整条页签栏的中心。"""
    from PySide6.QtWidgets import QTabBar
    from codepulse.desktop.theme.desktop_tooltip import anchor_rect

    window = QWidget()
    window.resize(600, 200)
    tabs = QTabBar(window)
    tabs.setGeometry(20, 12, 420, 32)
    for title in ("变更", "styles.css", "新标签页", "浏览器"):
        tabs.addTab(title)
    window.show()
    QApplication.processEvents()
    try:
        rects = []
        for idx in range(tabs.count()):
            tab_rect = tabs.tabRect(idx)
            resolved = anchor_rect(tabs, tab_rect.center())
            expected = QRect(tabs.mapToGlobal(tab_rect.topLeft()), tab_rect.size())
            assert resolved == expected
            rects.append(resolved)
        # 四个页签的水平中心必须严格递增，而不是同一个值。
        centers = [r.center().x() for r in rects]
        assert centers == sorted(centers) and len(set(centers)) == len(centers)
    finally:
        window.close()
        window.deleteLater()


def test_workbench_tabs_tooltip_anchor_tracks_each_tab_and_clips_to_viewport(qapp):
    """WorkbenchTabs 按单枚页签胶囊定位，横向滚动超出视口时裁在可见区域内。"""
    from codepulse.desktop.theme.desktop_tooltip import anchor_rect
    from codepulse.desktop.workspace.desktop_workspace import WorkbenchTabs, _TabStripViewport

    window = QWidget()
    window.resize(600, 200)
    tabs = WorkbenchTabs()
    viewport = _TabStripViewport(tabs, window)
    viewport.setGeometry(20, 12, 180, 28)
    for title in ("变更", "styles.css", "新标签页", "浏览器"):
        tabs.addTab(title)
    viewport.sync_layout(ensure_current=False)
    window.show()
    QApplication.processEvents()
    try:
        r0 = anchor_rect(tabs, tabs.tabRect(0).center())
        r1 = anchor_rect(tabs, tabs.tabRect(1).center())
        assert r0.center().x() < r1.center().x()
        # 裁掉右缘超出视口的部分，不会锚到视口外。
        vp_global = QRect(viewport.mapToGlobal(QPoint(0, 0)), viewport.size())
        for idx in range(tabs.count()):
            tab_r = tabs.tabRect(idx)
            vis_point = tab_r.intersected(QRect(tabs.mapFromParent(QPoint(0, 0)), viewport.size())).center()
            if not tab_r.intersected(QRect(tabs.mapFromParent(QPoint(0, 0)), viewport.size())).isEmpty():
                anchored = anchor_rect(tabs, vis_point)
                assert vp_global.contains(anchored)
    finally:
        window.close()
        window.deleteLater()


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_real_tabbar_tips_follow_each_hovered_tab(qapp):
    """真走 QHelpEvent：悬停不同标签（含相同文案标签）时，提示气泡都落在该标签正下方。"""
    from PySide6.QtWidgets import QTabBar
    from codepulse.desktop.theme.desktop_tooltip import anchor_rect

    configure_tooltips()
    window = QWidget()
    window.resize(700, 360)
    tabs = QTabBar(window)
    tabs.setGeometry(24, 16, 520, 32)
    entries = [("变更", "23 个更改"), ("styles.css", "styles.css"), ("新标签页", "新标签页"), ("新标签页2", "新标签页")]
    for idx, (label, tip_text) in enumerate(entries):
        tabs.addTab(label)
        tabs.setTabToolTip(idx, tip_text)
    window.show()
    QApplication.processEvents()
    try:
        tip_centers = []
        for idx in (0, 2, 3, 1):
            local = tabs.tabRect(idx).center()
            QApplication.sendEvent(
                tabs, QHelpEvent(QEvent.Type.ToolTip, local, tabs.mapToGlobal(local))
            )
            QTest.qWait(120)
            tip = _the_tip()
            assert tip is not None, f"tab {idx} 未弹出提示窗"
            expected_anchor = anchor_rect(tabs, local)
            geom = tip.geometry()
            assert geom.top() > expected_anchor.bottom(), (
                f"tab {idx} 提示应落在标签下方：tip={geom} anchor={expected_anchor}"
            )
            assert abs(geom.center().x() - expected_anchor.center().x()) <= 2, (
                f"tab {idx} 提示未对齐该标签中心：tip_cx={geom.center().x()} anchor_cx={expected_anchor.center().x()}"
            )
            tip_centers.append((idx, geom.center().x()))
        assert len({cx for _, cx in tip_centers}) == len(entries)
    finally:
        QToolTip.hideText()
        window.close()
        window.deleteLater()


def test_web_engine_tooltip_anchors_near_cursor_instead_of_panel_header(qapp):
    """QWebEngineView 及其内部渲染宿主上的网页提示必须按光标局部坐标定位，不能飞到面板顶栏。"""
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from codepulse.desktop.theme.desktop_tooltip import anchor_rect, window_bounds

    window = QWidget()
    window.resize(900, 760)
    chat_pane = QWidget(window)
    chat_pane.setGeometry(0, 0, 440, 760)
    header = QWidget(window)
    header.setGeometry(440, 0, 460, 40)
    view = QWebEngineView(window)
    view.setGeometry(440, 40, 460, 720)
    window.show()
    QApplication.processEvents()
    try:
        render_host = next((c for c in view.findChildren(QWidget) if c.parentWidget() is view), view)
        bottom_btn_pos = QPoint(210, render_host.height() - 42)
        rect = anchor_rect(render_host, bottom_btn_pos)
        expected_global = render_host.mapToGlobal(bottom_btn_pos)
        assert rect.center().x() == expected_global.x()
        assert abs(rect.center().y() - expected_global.y()) <= 2
        assert rect.top() > header.mapToGlobal(QPoint(0, header.height())).y()
        assert preferred_side(render_host, bottom_btn_pos) == "above"

        top_btn_pos = QPoint(140, 36)
        assert preferred_side(render_host, top_btn_pos) == "below"

        # 右侧面板网页视口边界不能越过顶栏或左侧聊天栏。
        bounds = window_bounds(render_host)
        view_global = QRect(view.mapToGlobal(QPoint(0, 0)), view.size())
        assert bounds == view_global
        left_edge_anchor = anchor_rect(render_host, QPoint(8, render_host.height() - 24))
        pos = anchored_position(QSize(180, 28), left_edge_anchor, "above", bounds=bounds)
        assert pos.x() >= view_global.left()
    finally:
        view.close()
        window.close()
        window.deleteLater()


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
def test_real_web_engine_tooltip_stays_near_hovered_button(qapp):
    """真走 QHelpEvent：网页底部按钮的提示窗必须停在按钮附近，绝不能跑到右侧面板顶栏。"""
    from PySide6.QtWebEngineWidgets import QWebEngineView

    configure_tooltips()
    window = QWidget()
    window.resize(520, 760)
    header = QWidget(window)
    header.setGeometry(0, 0, 520, 40)
    view = QWebEngineView(window)
    view.setGeometry(0, 40, 520, 720)
    window.show()
    QApplication.processEvents()
    try:
        render_host = next((c for c in view.findChildren(QWidget) if c.parentWidget() is view), view)
        bottom_btn_pos = QPoint(210, render_host.height() - 42)
        render_host.setToolTip("当前 1.5×，点击切换（S）")
        QApplication.sendEvent(
            render_host,
            QHelpEvent(QEvent.Type.ToolTip, bottom_btn_pos, render_host.mapToGlobal(bottom_btn_pos)),
        )
        QTest.qWait(150)
        tip = _the_tip()
        assert tip is not None, "WebEngine 提示窗未弹出"
        geom = tip.geometry()
        header_bottom = header.mapToGlobal(QPoint(0, header.height())).y()
        btn_global = render_host.mapToGlobal(bottom_btn_pos)
        assert geom.top() > header_bottom, f"提示窗跑到了顶栏区域：tip={geom} header_bottom={header_bottom}"
        assert geom.bottom() < btn_global.y(), f"底部按钮提示应落在按钮上方：tip={geom} btn={btn_global}"
        assert abs(geom.center().x() - btn_global.x()) <= 2, (
            f"提示窗未对齐按钮水平位置：tip_cx={geom.center().x()} btn_x={btn_global.x()}"
        )
    finally:
        QToolTip.hideText()
        view.close()
        window.close()
        window.deleteLater()


# ── 条目视图：提示必须钉在鼠标下那一行，且不许探出窗口 ────────────────
#
# 用户截图：悬停「变更」列表里的 `plan.json`，完整路径的提示条从窗口右边探出去，
# 一直盖到桌面壁纸上。根因不在换行（路径确实换行了），而在**锚点丢了**：
# `QListWidget` 把条目的提示事件发给 `viewport()`，而守卫只认 `itemAt` 这一层，
# viewport 上既没有 `itemAt` 也没有 `toolTip()`，于是被当成"没有提示"丢弃。
# 锚点一空，Qt 就按光标摆，宽度上限也只剩 `TIP_MAX_WIDTH`，窗口一窄必然越界。


def test_item_view_anchor_rect_targets_the_hovered_row(qapp):
    """`anchor_rect` 对条目视图要返回**那一行**的矩形，不是整块列表。"""
    from PySide6.QtWidgets import QListWidget, QListWidgetItem
    from codepulse.desktop.theme.desktop_tooltip import anchor_rect

    window = QWidget()
    window.resize(420, 300)
    view = QListWidget(window)
    view.setGeometry(16, 40, 388, 160)
    rows = [QListWidgetItem(f"file-{i}.json") for i in range(4)]
    for row in rows:
        view.addItem(row)
    window.show()
    QApplication.processEvents()
    try:
        first = view.visualItemRect(rows[0]).center()
        second = view.visualItemRect(rows[1]).center()
        r0 = anchor_rect(view, first)
        r1 = anchor_rect(view, second)
        assert r0 != r1, "不同行的锚点算成了同一个矩形"
        assert r0.height() == view.visualItemRect(rows[0]).height()
        assert view.viewport().mapToGlobal(QPoint(0, 0)).x() == r0.left()
        assert abs(r0.center().y() - view.viewport().mapToGlobal(first).y()) <= 1
    finally:
        window.close()
        window.deleteLater()


@pytest.mark.skipif(not has_real_windowing(), reason="离屏平台没有窗口合成")
@pytest.mark.parametrize("window_width", [460, 240])
def test_item_view_tip_stays_inside_the_window(qapp, window_width):
    """长路径的条目提示：钉在行上、整条收在窗口里——窗口再窄也不许探出去。

    `window_width=240` 时 `TIP_MAX_WIDTH` 比窗口还宽，宽度上限必须跟着窗口走；
    只把位置夹回来是不够的（气泡比窗口宽时，夹左边就露右边）。
    """
    from PySide6.QtWidgets import QListWidget, QListWidgetItem
    from codepulse.desktop.theme.desktop_tooltip import anchor_rect

    configure_tooltips()
    window = QWidget()
    window.resize(window_width, 360)
    view = QListWidget(window)
    view.setGeometry(12, 200, window_width - 24, 80)
    item = QListWidgetItem("plan.json")
    item.setToolTip(r"C:\Users\admin\.codepulse\users\0db0f91525639196\spaces\1\plan.json")
    view.addItem(item)
    window.show()
    QApplication.processEvents()
    try:
        local = view.visualItemRect(item).center()
        QApplication.sendEvent(view.viewport(), QHelpEvent(QEvent.Type.ToolTip, local,
                                                          view.viewport().mapToGlobal(local)))
        QTest.qWait(250)
        tip = _the_tip()
        assert tip is not None, "条目提示没弹出来"

        bounds = QRect(window.mapToGlobal(QPoint(0, 0)), window.size())
        geometry = tip.geometry()
        assert bounds.contains(geometry), (
            f"提示条探出了窗口：tip={geometry} 窗口={bounds}")
        assert geometry.width() <= bounds.width(), (
            f"提示条比窗口还宽：tip_w={geometry.width()} 窗口_w={bounds.width()}")

        row = anchor_rect(view, local)
        assert abs(geometry.center().x() - row.center().x()) <= 2, (
            f"提示没有钉在悬停那一行上：tip_cx={geometry.center().x()} row_cx={row.center().x()}")
    finally:
        QToolTip.hideText()
        window.close()
        window.deleteLater()



