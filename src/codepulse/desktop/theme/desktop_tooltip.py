"""Consistent native hover tips: same look, same place, every time.

这个模块管两件事——**长什么样**和**弹在哪**。两件都有过"代码看着对、屏幕上是
另一回事"的坑，只能靠实测发现。

## 一、长什么样

**圆角要靠窗口本身带 alpha。** `TOOLTIP_STYLE` 里的 `border-radius` 只在窗口带
alpha 时才成立：圆角之外那圈像素 alpha=0，合成时应当露出底下的界面。Windows
后端只在窗口 flags 含 `FramelessWindowHint` 时才建分层窗口（`WS_EX_LAYERED`），
而 Qt 给 `QTipLabel` 的 flags 是 `ToolTip | BypassGraphicsProxyWidget` 加一串
title-bar 提示位——**没有**那一位。于是窗口是个普通不透明窗口，那圈 alpha=0 的
像素按 RGB(0,0,0) 合成，看上去就是气泡四角顶着四个黑方块。补位要赶在原生窗口
创建之前，所以挂在 `Polish`。

**Qt 还会主动把样式表擦掉。** `QTipLabel` 是**进程级单例**，Qt 复用同一个窗口弹
每一条提示，并且在 `reuseTip()` / `updateSize()` 里写一句空样式
`setStyleSheet("/* */")`（实测：我们的模板 350 字符 → 被换成 5 字符的 `/* */`），
把圆角与内边距整个抹平。于是**同一次悬停有两种结果**：

* 提示还没弹出来 → 走完整 `show()`：`Polish` 补标志位、`Show` 补样式 → 圆角带内边距；
* 提示已经开着、鼠标换到另一行 → 走**复用路径**：既不发 `Polish` 也不发 `Show`，
  Qt 写完 `/* */` 就按**未套样式**的字身去 `resize()` → 方角、零内边距。

复用路径只在 `StyleChange` 上留痕（`setStyleSheet` 必然发这个事件），所以补样式
必须同时挂 `StyleChange`——只挂 `Polish`/`Show` 就是漏的。

## 二、弹在哪

Qt 默认把提示摆在**光标**附近，并且在"这一侧没地方了"时自己翻到另一侧——同一个
组件因为光标落在里面哪个角落、或者窗口高度变了，就会一次在下方、一次在右下方、
一次在上方。用户看到的正是这种漂移：同一个「完全访问」胶囊，气泡一会儿在下面、
一会儿在右下、一会儿在上面。

这里改成**按锚点定位**：位置只由锚点控件的几何算出，跟光标无关。

* 控件（或任一祖先）用 `codepulseTipSide` 属性显式声明方向（`above` / `below` /
  `right` / `left`），用于"这个组件的气泡必须固定在哪一侧"的场景；
* 没声明就按**锚点在窗口里的位置**推：下半部弹上方、上半部弹下方。判据是控件的
  位置而不是光标位置，所以同一组件每次都在同一侧。

**气泡永远不许探出窗口。** 两个地方一起保证：宽度上限跟着窗口宽度走（窗口比
`TIP_MAX_WIDTH` 还窄时按窗口收），位置再按窗口矩形夹一次。锚点认不出来时也一样
——条目视图的提示事件落在 `viewport()` 上，早先没认这一层，锚点一空，Qt 就按光标
摆、宽度也不收，长路径直接顶出窗口右边（用户截图里那条 `…\\spaces\\1\\plan.json`）。

本模块只管**原生提示**（`QToolTip`）。需要富内容（图标、多行布局）的悬停卡走
`desktop_popup.HoverCard`，两者共用同一个 `anchored_position()` 定位规则——这就是
"其他组件也采用同样的固定定位方式"。
"""
import inspect
import weakref

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFontMetrics, QGuiApplication, QPainter, QPalette, QTextLayout, QTextOption
from PySide6.QtWidgets import QAbstractItemView, QApplication, QLabel, QTabBar, QToolTip, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.desktop.theme.desktop_typography import control_font


TOOLTIP_BG = "#ffffff"
TOOLTIP_FG = "#1f2328"
TOOLTIP_EDGE = "rgba(0, 0, 0, 0.07)"
TOOLTIP_DARK_BG = "#22272f"
TOOLTIP_DARK_FG = "#eef2f7"
TOOLTIP_DARK_EDGE = "rgba(255, 255, 255, 0.09)"
TOOLTIP_FONT_SIZE = 11
TOOLTIP_RADIUS = 12
# CJK 字形偏下（Qt 按 ascent+descent 行盒居中）：上略少、下略多才能让文字墨迹上下对称。
TOOLTIP_PADDING_TOP = 2
TOOLTIP_PADDING_BOTTOM = 4
TOOLTIP_PADDING_Y = 3
TOOLTIP_PADDING_X = 9
TIP_SHADOW_RING = 4


def _tip_stylesheet(bg: str, fg: str, edge: str) -> str:
    ring = TIP_SHADOW_RING
    return f"""
QToolTip, QLabel {{
    background-color: transparent;
    color: {fg};
    border: none;
    border-radius: {TOOLTIP_RADIUS}px;
    padding: {TOOLTIP_PADDING_TOP + ring}px {TOOLTIP_PADDING_X + ring}px {TOOLTIP_PADDING_BOTTOM + ring}px {TOOLTIP_PADDING_X + ring}px;
    font-family: {UI_FONT_STACK_CSS};
    font-size:{TOOLTIP_FONT_SIZE}px;
    font-weight: 400;
    opacity: 255;
}}
"""


TOOLTIP_STYLE = _tip_stylesheet(TOOLTIP_BG, TOOLTIP_FG, TOOLTIP_EDGE)

# 提示窗要认的三个事件，缺一不可：
#   Polish      —— 原生窗口还没建，补 `FramelessWindowHint` 只有这一次机会；
#   Show        —— 首次弹出，样式已就位，按套了样式的字身重量一次尺寸；
#   StyleChange —— 复用路径：Qt 用 `/* */` 擦掉样式，只有这个事件会响。
TIP_STYLE_EVENTS = frozenset({
    QEvent.Type.Polish,
    QEvent.Type.Show,
    QEvent.Type.StyleChange,
})

# 定位要在尺寸定下来之后再做：复用路径里 Qt 是在写完 `/* */` 之后才 resize 的，
# 所以 `Resize` 也要跟着重摆一次，否则气泡会停在按旧尺寸算出来的位置上。
TIP_PLACE_EVENTS = frozenset({
    QEvent.Type.Show,
    QEvent.Type.Resize,
    QEvent.Type.StyleChange,
    # Qt 自己也会摆一次（`QTipLabel::placeTip`，按光标算），谁后动手取决于内部顺序。
    # 盯住 `Move` 就能把这一手纠回来：气泡一旦被挪到非锚点位置就再摆回去。自己
    # `move()` 会再触发一次 `Move`，但那时 `pos()` 已经等于目标值，`_place` 里的
    # 相等短路会立刻收手，不会打转。
    QEvent.Type.Move,
})

# 过滤器要处理的全部事件。**必须取并集**：`Resize` 只在定位集合里，不在这份样式集合
# 里，早先用 `kind not in TIP_STYLE_EVENTS` 做闸门时它会被直接拦掉，"尺寸变了再摆一次"
# 这条就形同虚设。
TIP_EVENTS = TIP_STYLE_EVENTS | TIP_PLACE_EVENTS
_TIP_WATCH_EVENTS = TIP_EVENTS | frozenset((QEvent.Type.ToolTip, QEvent.Type.Hide, QEvent.Type.Paint))
# Global QApplication event filter skips Paint events on normal widgets (which fire
# thousands of times per second during scrolling/animations); per-tooltip Paint
# is handled via _TipWindowFilter attached to the active QToolTip widget.
_GLOBAL_TIP_WATCH_EVENTS = _TIP_WATCH_EVENTS - frozenset((QEvent.Type.Paint,))

# 控件用这个属性声明提示固定在哪一侧；缺省按锚点在窗口里的上下半部推。
TIP_SIDE_PROPERTY = "codepulseTipSide"
TIP_SIDES = ("above", "below", "right", "left")
TIP_GAP = 8
TIP_MAX_WIDTH = 360
TIP_MAX_LINES = 5


def _first_line_len(text: str, font, width: int, wrap_mode: QTextOption.WrapMode) -> int:
    layout = QTextLayout(text, font)
    option = QTextOption()
    option.setWrapMode(wrap_mode)
    layout.setTextOption(option)
    layout.beginLayout()
    line = layout.createLine()
    length = 0
    if line.isValid():
        line.setLineWidth(max(1, width))
        length = line.textLength()
    layout.endLayout()
    return length


def _pick_line_cut(rem: str, font, width: int, metrics: QFontMetrics) -> int:
    encoded = rem.encode("utf-16-le")
    word_u16 = _first_line_len(rem, font, width, QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    word_len = len(encoded[:word_u16 * 2].decode("utf-16-le"))
    any_u16 = _first_line_len(rem, font, width, QTextOption.WrapMode.WrapAnywhere)
    any_len = max(1, len(encoded[:any_u16 * 2].decode("utf-16-le")))
    chunk = rem[:word_len]
    # Qt treats ":" before "\" or "/" as a word boundary, stranding "C:" or "https:" on its own line.
    bad_colon = word_len < len(rem) and chunk.endswith(":") and rem[word_len:word_len + 1] in ("\\", "/")
    if bad_colon:
        ws = max(chunk.rfind(" "), chunk.rfind("\t"))
        cut = ws + 1 if ws > 0 and metrics.horizontalAdvance(rem[:ws]) >= width * 0.35 else any_len
    else:
        cut = word_len or any_len
    # When wrapping inside an unbroken path/URL token, prefer breaking after "/" or "\".
    if cut < len(rem) and not rem[cut - 1].isspace() and not rem[cut].isspace():
        prefix = rem[:any_len]
        token_start = max(prefix.rfind(" "), prefix.rfind("\t")) + 1
        best_sep = -1
        for sep in ("\\", "/"):
            idx = prefix.rfind(sep, token_start)
            while idx > token_start:
                if prefix[idx - 1] not in (":", sep):
                    best_sep = max(best_sep, idx + 1)
                    break
                idx = prefix.rfind(sep, token_start, idx)
        if best_sep > token_start and metrics.horizontalAdvance(rem[:best_sep]) >= width * 0.45:
            return best_sep
    return cut


def wrap_clamped_lines(text: str, font, width: int, *, max_lines: int | None = None) -> tuple[list[str], bool]:
    """Wrap *text* within *width* and *max_lines*, keeping paths and URLs intact."""
    width = max(1, int(width))
    metrics = QFontMetrics(font)
    lines: list[str] = []
    truncated = False
    for paragraph in text.splitlines() or [""]:
        if max_lines is not None and len(lines) >= max_lines:
            truncated = True
            break
        if not paragraph:
            lines.append("")
            continue
        pos = 0
        while pos < len(paragraph):
            if max_lines is not None and len(lines) >= max_lines:
                truncated = True
                break
            rem = paragraph[pos:]
            if metrics.horizontalAdvance(rem) <= width:
                lines.append(rem.rstrip())
                pos = len(paragraph)
                break
            cut = _pick_line_cut(rem, font, width, metrics)
            lines.append(rem[:cut].rstrip())
            pos += cut
            while pos < len(paragraph) and paragraph[pos] in (" ", "\t"):
                pos += 1
        if truncated:
            break
    if truncated and lines:
        last = lines[-1].rstrip()
        while last and metrics.horizontalAdvance(last + "…") > width:
            last = last[:-1]
        lines[-1] = last + "…"
    return lines, truncated


def wrap_tip_text(text, font, width, *, max_lines=None):
    """Wrap paths and commands as well as prose, without interpreting markup."""
    lines, _ = wrap_clamped_lines(text, font, width, max_lines=max_lines)
    return "\n".join(lines)


def make_tip_bubble(tip: QWidget) -> None:
    """让原生提示窗真的支持逐像素透明——否则圆角是画不出来的。

    实测（同一块屏幕、同一条抓屏路径，只差这一个标志位）：

        flags=0x2800f00d  exstyle=0x88     → 四角 rgb(0,0,0)
        flags=0x2800f80d  exstyle=0x80088  → 四角是底下的界面（已分层）

    补这个位要赶在原生窗口创建之前，所以调用点挂在 `Polish`——它早于
    `PlatformSurface` / `WinIdChange`。`Show` 时窗口已经建好，再改 flags 只会让
    Qt 走一遍 hide/show，所以那里只做兜底（正常情况下标志位已经在了，是空操作）。
    """
    needed = Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint
    flags = tip.windowFlags()
    if (flags & needed) != needed:
        tip.setWindowFlags(flags | needed)


def _current_tip_colors() -> tuple[str, str, str]:
    dark = theme.is_dark()
    edge = TOOLTIP_DARK_EDGE if dark else TOOLTIP_EDGE
    if theme.animation_enabled():
        return theme.token('glass_bg'), theme.token('ink'), edge
    if dark:
        return TOOLTIP_DARK_BG, TOOLTIP_DARK_FG, TOOLTIP_DARK_EDGE
    return TOOLTIP_BG, TOOLTIP_FG, TOOLTIP_EDGE


def active_tip_stylesheet() -> str:
    """Return the scaled tooltip stylesheet for the active light/dark/glass theme."""
    from codepulse.desktop.theme.desktop_scaling import scaled_stylesheet
    return scaled_stylesheet(_tip_stylesheet(*_current_tip_colors()))


def ensure_tip_style(tip: QWidget) -> bool:
    """把提示窗校成当前主题的卡片样式，返回**是否真的补过**（即样式被别人擦掉过）。

    幂等：样式已经对的时候一个字节都不动。这一点很要紧——它让这个函数可以挂在
    每一个相关事件上而不会递归：`setStyleSheet()` 自己会发 `StyleChange`，但那次
    进来时样式已经等于模板，直接原路返回。
    """
    sheet = active_tip_stylesheet()
    if tip.styleSheet() == sheet:
        return False
    # 主题刷新或白色菜单祖先的样式都可能顺手改到这个气泡，所以模板由我们自己持有。
    tip.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    # QTipLabel is a reused native singleton and may be styled before Polish.
    # Give it the final size here, and exclude it from a second global scaling.
    tip.setProperty("codepulseAbsoluteTypography", True)
    tip.setProperty("_codepulseStandaloneStyle", True)
    tip.setFont(control_font(TOOLTIP_FONT_SIZE))
    theme.style_widget(tip, sheet, light=True)
    return True


def refresh_tooltip_theme():
    """Qt reuses one detached tip; update it on either theme transition."""
    app = QApplication.instance()
    if app is None:
        return
    for tip in app.topLevelWidgets():
        if tip.windowType() == Qt.WindowType.ToolTip:
            ensure_tip_style(tip)


def anchored_position(size: QSize, anchor: QRect, side: str, *,
                      gap: int = TIP_GAP, bounds: QRect | None = None,
                      align: str = "center") -> QPoint:
    """按锚点算弹层左上角——**只看锚点几何，不看光标**。

    `size` 是弹层尺寸（调用前先 `adjustSize()`），`anchor` 是锚点在全局坐标里的
    矩形，`bounds` 是允许摆放的范围（一般是窗口客户区），越界就贴边收回来。

    `align` 只管**垂直于 side 的那根轴**：`above`/`below` 时是水平对齐，`right`/`left`
    时是垂直对齐。`center` 居中对齐，`start` 与锚点起始边对齐（`right` 侧就是"顶对齐"），
    `end` 与锚点结束边对齐。

    坐标一律按**半开区间**算（`left()+width()` 才是外沿）。`QRect.right()` 是闭区间的
    末列，直接拿它加缝会少 1px：`above` 留满 `gap` 行、`below` 只留 `gap-1` 行，四个方向
    不对称。这里统一成"远侧恰好空出 gap 像素"，跟 `above`/`left` 的既有表现对齐。
    """
    if side in ("above", "below"):
        if align == "start":
            x = anchor.left()
        elif align == "end":
            x = anchor.right() - size.width() + 1
        else:
            # 别用 QRect.center()：它按**闭区间**的 right()/bottom() 取中点，
            # 偶数宽度会偏 1px（90 宽的胶囊中点算成 144 而不是 145），
            # 结果左右留白 4px/2px 不对称。直接用"两侧均分余量"的写法。
            x = anchor.left() + (anchor.width() - size.width()) // 2
        y = (anchor.top() - gap - size.height() if side == "above"
             else anchor.top() + anchor.height() + gap)
    elif side in ("right", "left"):
        if align == "start":
            y = anchor.top()
        elif align == "end":
            y = anchor.bottom() - size.height() + 1
        else:
            y = anchor.top() + (anchor.height() - size.height()) // 2
        x = (anchor.left() + anchor.width() + gap if side == "right"
             else anchor.left() - gap - size.width())
    else:
        raise ValueError(f"未知的提示方向：{side!r}（可选 {TIP_SIDES}）")
    if bounds is not None:
        x = max(bounds.left(), min(x, bounds.right() - size.width() + 1))
        y = max(bounds.top(), min(y, bounds.bottom() - size.height() + 1))
    return QPoint(int(x), int(y))


def _custom_anchor_rect(anchor: QWidget, pos: QPoint | None) -> QRect | None:
    content = getattr(anchor, 'tooltip_anchor_rect', None)
    if not callable(content):
        return None
    if pos is not None:
        try:
            params = inspect.signature(content).parameters
        except (TypeError, ValueError):
            params = {}
        if any(p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                          inspect.Parameter.POSITIONAL_OR_KEYWORD,
                          inspect.Parameter.VAR_POSITIONAL)
               for p in params.values()):
            return content(pos)
    return content()


def _item_view_of(widget: QWidget | None) -> QAbstractItemView | None:
    """`widget` 若是某个条目视图的 viewport，返回那个视图。

    QListWidget / QTreeView / QTableView 把**条目的**提示事件发给 `viewport()`，
    不是发给视图自己（`QAbstractItemView::viewportEvent` 才认识 `indexAt`）。早先
    只认 `itemAt` 这层，viewport 上既没有 `itemAt` 也没有 `toolTip()`，于是被当成
    "没有提示"直接丢弃：锚点丢了 → 气泡既没按行定位、也没按窗口宽度收窄，Qt 按
    光标一摆，长路径就顶出窗口右边（用户截图里那条 `…\\spaces\\1\\plan.json`）。
    """
    parent = widget.parentWidget() if widget is not None else None
    if isinstance(parent, QAbstractItemView) and widget is parent.viewport():
        return parent
    return None


def _web_engine_view(widget: QWidget | None) -> QWidget | None:
    """Return the enclosing `QWebEngineView` for `widget` or its render host."""
    current = widget
    while current is not None:
        if current.inherits("QWebEngineView"):
            return current
        current = current.parentWidget()
    return None


def _web_engine_local_pos(anchor: QWidget, pos: QPoint | None) -> QPoint:
    """Resolve cursor position inside a web view in `anchor` local coordinates."""
    if pos is not None:
        return pos
    local = anchor.mapFromGlobal(QCursor.pos())
    if anchor.rect().contains(local):
        return local
    return anchor.rect().center()


def anchor_rect(anchor: QWidget, pos: QPoint | None = None) -> QRect:
    """锚点控件在全局坐标里的矩形。

    容器型控件（如 `QTabBar` 的多个页签、`QWebEngineView` 内部网页元素）会把
    `QEvent.Type.ToolTip` 发给整条容器；传入事件局部坐标 `pos` 后优先定位到
    当前命中的子项或光标附近区域，避免提示被推到整块面板顶边。
    """
    rect = _custom_anchor_rect(anchor, pos)
    if rect is not None and not rect.isEmpty():
        return QRect(anchor.mapToGlobal(rect.topLeft()), rect.size())
    if isinstance(anchor, QAbstractItemView) and pos is not None:
        # 条目视图：锚到**鼠标下那一行**，而不是整块列表。行只露一半时裁到
        # viewport 内，避免气泡被半行推到列表外面去。
        index = anchor.indexAt(pos)
        if index.isValid():
            viewport = anchor.viewport()
            visible = QRect(0, 0, viewport.width(), viewport.height())
            row = anchor.visualRect(index).intersected(visible)
            if not row.isEmpty():
                return QRect(viewport.mapToGlobal(row.topLeft()), row.size())
    if isinstance(anchor, QTabBar) and pos is not None:
        index = anchor.tabAt(pos)
        if 0 <= index < anchor.count():
            tab_rect = anchor.tabRect(index)
            if not tab_rect.isEmpty():
                return QRect(anchor.mapToGlobal(tab_rect.topLeft()), tab_rect.size())
    if _web_engine_view(anchor) is not None and anchor.width() > 0 and anchor.height() > 0:
        local_pos = _web_engine_local_pos(anchor, pos)
        x = max(0, min(anchor.width() - 1, local_pos.x()))
        y = max(0, min(anchor.height() - 1, local_pos.y()))
        top = max(0, y - 8)
        bottom = min(anchor.height() - 1, y + 8)
        local = QRect(x, top, 1, max(1, bottom - top + 1))
        return QRect(anchor.mapToGlobal(local.topLeft()), local.size())
    return QRect(anchor.mapToGlobal(QPoint(0, 0)), anchor.size())


def window_bounds(anchor: QWidget) -> QRect | None:
    """允许弹层摆放的范围（全局坐标）——弹层不许摆到窗口外面去。

    锚点**本身**就是顶层窗口时（自己的提示挂在整块面板上），拿它自己的矩形当边界
    等于把"上方"这条路封死了：气泡会被压到锚点顶边上，看着就是没定位。这种情形
    退回屏幕可用区；若锚点在 `QWebEngineView` 内，则进一步收束在网页视口矩形内，
    防止靠近边缘的网页提示压到面板顶栏或跨出分隔条。
    """
    window = anchor.window()
    if window is not None and window is not anchor:
        bounds = QRect(window.mapToGlobal(QPoint(0, 0)), window.size())
    else:
        screen = QGuiApplication.screenAt(anchor.mapToGlobal(QPoint(0, 0))) or QGuiApplication.primaryScreen()
        bounds = screen.availableGeometry() if screen is not None else None
    view = _web_engine_view(anchor)
    if bounds is not None and view is not None and view is not window and view.width() > 0 and view.height() > 0:
        view_rect = QRect(view.mapToGlobal(QPoint(0, 0)), view.size())
        clipped = bounds.intersected(view_rect)
        if not clipped.isEmpty():
            return clipped
    return bounds


def _tip_bounds(anchor: QWidget | None, window_ref=None) -> QRect | None:
    """提示气泡允许摆在哪：锚点所在窗口 → 触发提示的窗口 → 光标所在屏幕。

    **一定要有一条能兜住的退路**：锚点没认出来时（Qt 自己弹的提示、条目视图的
    viewport、触发控件在提示弹出前被换掉），`window_bounds` 无从算起，早先这里
    直接返回 None，宽度上限就只剩 `TIP_MAX_WIDTH`——窗口比它窄时气泡必然顶出
    右边界。用户截图里那条长路径就是这么越界的。
    """
    if anchor is not None:
        try:
            bounds = window_bounds(anchor)
        except RuntimeError:
            bounds = None
        if bounds is not None:
            return bounds
    window = window_ref() if window_ref is not None else None
    if window is None:
        # 程序化 `QToolTip.showText()`（没有经过 ToolTip 事件）时连触发窗口都
        # 没有；退到当前活动窗口，总比直接落到屏幕上宽。
        window = QApplication.activeWindow()
    if window is not None:
        try:
            if window.isVisible() and window.width() > 0 and window.height() > 0:
                return QRect(window.mapToGlobal(QPoint(0, 0)), window.size())
        except RuntimeError:
            pass
    screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
    return screen.availableGeometry() if screen is not None else None


def preferred_side(anchor: QWidget, pos: QPoint | None = None) -> str:
    """这个控件的提示固定在哪一侧。

    控件（或任一祖先）可以用 `codepulseTipSide` 显式指定；没指定就按**控件的形状和
    位置**推：

    * 网页视图（`QWebEngineView` 及其渲染宿主）的提示来自内部元素，按触发光标
      `pos` 所在网页视口上下半部决定弹上方还是下方，避免被当作整块面板推到标题栏；
    * 竖长条（侧栏分隔条那种 4x820 的把手）弹左右——它上下都够不着边，硬按"上下半部"
      判会判到"下方"，再被窗口边界一夹，气泡就跑到窗口底边去了，跟把手毫无关系；
    * 其余（按钮、芯片、输入框）按在窗口上下半部决定弹上方还是下方。

    普通原生组件判据全是**控件几何**，不是光标位置——所以同一组件每次都在同一侧，
    不会因为光标落在组件哪个角落而左右横跳。
    """
    widget = anchor
    while widget is not None:
        declared = widget.property(TIP_SIDE_PROPERTY)
        if declared in TIP_SIDES:
            return declared
        widget = widget.parentWidget()
    window = anchor.window()
    if window is None or window.height() <= 0:
        return "below"
    view = _web_engine_view(anchor)
    if view is not None and view.height() > 0:
        local_pos = _web_engine_local_pos(anchor, pos)
        cursor_y = anchor.mapTo(view, local_pos).y()
        return "above" if cursor_y > view.height() / 2 else "below"
    if isinstance(anchor, QAbstractItemView) and pos is not None:
        # 条目视图按**悬停那一行**判上下：整块列表可能横跨窗口中线，用列表
        # 自己的中心判会让上半部的行也弹到上方去。
        index = anchor.indexAt(pos)
        if index.isValid():
            row = anchor.visualRect(index)
            if not row.isEmpty():
                middle = anchor.viewport().mapTo(window, row.center()).y()
                return "above" if middle > window.height() / 2 else "below"
    # 竖长条：宽不到高的三分之一。分隔条把手是最典型的一个（宽 4、高等于整窗）。
    if anchor.height() >= anchor.width() * 3:
        middle_x = anchor.mapTo(window, QPoint(anchor.width() // 2, 0)).x()
        return "right" if middle_x < window.width() / 2 else "left"
    middle = anchor.mapTo(window, QPoint(0, anchor.height() // 2)).y()
    return "above" if middle > window.height() / 2 else "below"


class _TipWindowFilter(QObject):
    """Per-tooltip filter handling Paint without global QApplication Paint dispatch."""

    def __init__(self, owner):
        super().__init__(owner)
        self._owner = owner

    def eventFilter(self, watched, event):
        if event.type() != QEvent.Type.Paint:
            return False
        return self._owner._handle_tip_event(watched, event)


class _TooltipStyle(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        # 最近一次请求提示的控件与事件局部坐标。Qt 不对外暴露 `QTipLabel` 的锚点，
        # 只能自己记：应用级事件过滤器早于接收者自己的 `event()`，所以提示窗弹出时
        # 这里已经记好了。局部坐标用于 `QTabBar` 这类一控件多子项的锚点细分。
        self._anchor = None
        self._anchor_pos = None
        # 触发提示的窗口：锚点认不出来时用它兜住气泡的摆放范围。弱引用，
        # 提示窗比窗口活得久也不会把旧窗口钉在内存里。
        self._tip_window = None
        self._active_tip = None
        self._fitting = False
        self._hooked_tips = weakref.WeakSet()
        self._tip_filter = _TipWindowFilter(self)

    def eventFilter(self, watched, event):
        if event.type() not in _GLOBAL_TIP_WATCH_EVENTS:
            return False
        return self._handle_tip_event(watched, event)

    def _handle_tip_event(self, watched, event):
        kind = event.type()
        if kind not in _TIP_WATCH_EVENTS or not isinstance(watched, QWidget):
            return False
        if kind == QEvent.Type.ToolTip:
            try:
                win = QWidget.window(watched)
                self._tip_window = weakref.ref(win) if win is not None else None
            except (RuntimeError, TypeError):
                self._tip_window = None
            view = _item_view_of(watched)
            if view is None and isinstance(watched, QAbstractItemView):
                # 视图自己挂了 tooltip（而不是条目）时也会走到这里。
                view = watched
            if view is not None:
                # 条目视图把条目的提示事件发给 viewport。认下这一层，锚点才是
                # "鼠标下那一行"；否则 Qt 会按光标摆，长路径直接顶出窗口。
                # 坐标统一换成 viewport 系：`indexAt` / `visualRect` 都按它算。
                pos = QPoint(event.pos()) if hasattr(event, "pos") else None
                local = view.viewport().mapFrom(watched, pos) if pos is not None else None
                index = view.indexAt(local) if local is not None else None
                has_tip = bool(watched.toolTip())
                if not has_tip and index is not None and index.isValid():
                    has_tip = bool(view.model().data(index, Qt.ItemDataRole.ToolTipRole))
                if has_tip:
                    self._anchor = view
                    self._anchor_pos = local
                    if self._active_tip is not None or QToolTip.isVisible():
                        QTimer.singleShot(0, self, self._reposition_active_tip)
                    return False
                # 条目没有提示：把上一条收掉，别让它挂在空处。
                self.hide_active()
                return False
            if not watched.toolTip() and not hasattr(watched, "tabToolTip") and not hasattr(watched, "itemAt"):
                self.hide_active()
                return False
            self._anchor = watched
            self._anchor_pos = QPoint(event.pos()) if hasattr(event, "pos") else None
            # 同一控件内不同子项（例如两枚都叫「新标签页」的页签）文案相同时，
            # Qt 的 `QToolTip::showText` 会因文案未变跳过 `placeTip()`，不会再发
            # `Show`/`Move`。挂一拍 0ms 复核，若提示仍可见就按新锚点挪过去。
            if self._active_tip is not None or QToolTip.isVisible():
                QTimer.singleShot(0, self, self._reposition_active_tip)
            return False
        if kind == QEvent.Type.Hide:
            if watched.windowType() == Qt.WindowType.ToolTip:
                self._anchor = None
                self._anchor_pos = None
                if watched is self._active_tip:
                    self._active_tip = None
            return False
        if kind == QEvent.Type.Paint and watched.windowType() == Qt.WindowType.ToolTip:
            self._paint_tip(watched)
            return False
        if watched.windowType() != Qt.WindowType.ToolTip:
            return False
        if watched not in self._hooked_tips:
            self._hooked_tips.add(watched)
            watched.installEventFilter(self._tip_filter)
        self._active_tip = watched
        if self._fitting:
            return False

        make_tip_bubble(watched)
        if kind in TIP_STYLE_EVENTS:
            ensure_tip_style(watched)
            if isinstance(watched, QLabel):
                # 原生提示的 label margin/indent 会和 QSS padding 叠加，把文字挤进一条
                # 很窄的内容矩形；CSS 的 padding 已经提供留白了，原生那份必须清零。
                # 两个 setter 自带相等短路，重复调用不产生额外重排。
                watched.setMargin(0)
                watched.setIndent(0)
        if isinstance(watched, QLabel):
            self._fit_text(watched)
        if kind in TIP_PLACE_EVENTS:
            self._place(watched)
        return False

    @staticmethod
    def _parse_tip_color(spec: str) -> QColor:
        color = QColor(spec)
        if color.isValid():
            return color
        text = spec.strip()
        if text.startswith("rgba(") and text.endswith(")"):
            parts = [part.strip() for part in text[5:-1].split(",")]
            if len(parts) == 4:
                r, g, b = (int(float(parts[i])) for i in range(3))
                a_raw = float(parts[3])
                a = round(a_raw * 255) if a_raw <= 1.0 else round(a_raw)
                return QColor(r, g, b, max(0, min(255, a)))
        return QColor(0, 0, 0, 20)

    def _paint_tip(self, tip: QWidget) -> None:
        """Paint smooth antialiased capsule/card fill, border, and soft shadow."""
        from codepulse.desktop.theme.desktop_popup import paint_popup_shadow

        bg, _fg, edge = _current_tip_colors()
        bg_color = theme.token_color('glass_bg') if theme.animation_enabled() else self._parse_tip_color(bg)
        edge_color = self._parse_tip_color(edge)
        ring = TIP_SHADOW_RING
        surface = QRectF(tip.rect()).adjusted(ring, ring, -ring, -ring)
        if surface.width() <= 0 or surface.height() <= 0:
            return
        radius = min(surface.height() / 2.0, float(TOOLTIP_RADIUS) if surface.height() <= 30.0 else 10.0)
        with QPainter(tip) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if not theme.animation_enabled():
                paint_popup_shadow(painter, surface, radius, ring=ring, peak=26.0 if theme.is_dark() else 20.0)
            theme.paint_surface(painter, surface, radius, fill=bg_color, border=edge_color)

    def _fit_text(self, tip):
        """Bound the native singleton on both first display and Qt's reuse path."""
        from codepulse.desktop.theme.desktop_typography import ui_px
        self._fitting = True
        try:
            source = tip.property("_codepulseTipSource")
            if source is None or tip.text() != tip.property("_codepulseTipDisplay"):
                source = tip.text()
                tip.setProperty("_codepulseTipSource", source)
            limit = ui_px(TIP_MAX_WIDTH)
            try:
                bounds = _tip_bounds(self._anchor, self._tip_window)
            except RuntimeError:
                bounds = None
            if bounds is not None:
                # 窗口比 TIP_MAX_WIDTH 还窄时，上限必须跟着窗口走——否则气泡
                # 再"摆得对"也会从右边探出去。至少留 1px，不设下限：
                # 窗口真窄到 20px 时，宁可竖排也不越界。
                limit = min(limit, max(1, bounds.width() - 2 * TIP_GAP))
            margins = tip.contentsMargins()
            inner_width = max(1, limit - margins.left() - margins.right() - 4)
            display = wrap_tip_text(source, tip.font(), inner_width, max_lines=TIP_MAX_LINES)
            tip.setProperty("_codepulseTipDisplay", display)
            # Commands can contain <, > and &, which are literal tooltip text.
            tip.setTextFormat(Qt.TextFormat.PlainText)
            tip.setWordWrap(False)
            tip.setMaximumWidth(limit)
            if tip.text() != display:
                tip.setText(display)
            tip.adjustSize()
        finally:
            self._fitting = False

    def _reposition_active_tip(self) -> None:
        tip = self._active_tip
        if tip is None:
            app = QApplication.instance()
            if app is not None:
                for widget in app.topLevelWidgets():
                    if widget.windowType() == Qt.WindowType.ToolTip and widget.isVisible():
                        tip = widget
                        self._active_tip = tip
                        break
        if tip is None:
            return
        try:
            if not tip.isVisible():
                return
        except RuntimeError:
            self._active_tip = None
            return
        self._place(tip)

    @staticmethod
    def _clamp_into(tip: QWidget, bounds: QRect) -> None:
        """把气泡整体收进 *bounds*；已经在内就一个像素都不动。

        没有锚点可算时（Qt 自己弹的提示、触发控件已被换掉），这是最后一道
        保险：宁可位置不完美，也不许探到窗口外面去。
        """
        x = max(bounds.left(), min(tip.x(), bounds.left() + max(0, bounds.width() - tip.width())))
        y = max(bounds.top(), min(tip.y(), bounds.top() + max(0, bounds.height() - tip.height())))
        target = QPoint(int(x), int(y))
        if tip.pos() != target:
            tip.move(target)

    def _place(self, tip: QWidget) -> None:
        """按锚点把提示摆到固定的一侧；锚点不可用时至少收进窗口内。"""
        anchor = self._anchor
        try:
            bounds = _tip_bounds(anchor, self._tip_window)
        except RuntimeError:
            bounds = None
        if bounds is None:
            return
        if anchor is None:
            self._clamp_into(tip, bounds)
            return
        try:
            if not anchor.isVisible():
                return
            position = anchored_position(tip.size(), anchor_rect(anchor, self._anchor_pos),
                                         preferred_side(anchor, self._anchor_pos),
                                         gap=max(2, TIP_GAP - TIP_SHADOW_RING), bounds=bounds)
        except RuntimeError:
            # 锚点或提示窗的 C++ 对象已经析构（列表刷新把行换掉了是常见原因）。
            self._anchor = None
            self._anchor_pos = None
            self._clamp_into(tip, bounds)
            return
        if tip.pos() != position:
            tip.move(position)

    def hide_active(self) -> None:
        """立刻关闭活跃的原生提示窗口，绕过 QToolTip.hideText() 的 300ms 延迟。"""
        self._anchor = None
        self._anchor_pos = None
        tip = self._active_tip
        self._active_tip = None
        if tip is not None:
            try:
                tip.hide()
            except RuntimeError:
                pass
        app = QApplication.instance()
        if app is not None:
            for widget in app.topLevelWidgets():
                try:
                    if widget.windowType() == Qt.WindowType.ToolTip and widget.isVisible():
                        widget.hide()
                except RuntimeError:
                    pass
        QToolTip.hideText()


def hide_active_tooltip(app=None) -> None:
    """立即隐藏当前任何可见的 Qt ToolTip 气泡（用于弹出自定义浮层前清场）。"""
    application = app if app is not None else QApplication.instance()
    guard = getattr(application, "_codepulse_tooltips", None) if application is not None else None
    if guard is not None:
        guard.hide_active()
        return
    if application is not None:
        for widget in application.topLevelWidgets():
            try:
                if widget.windowType() == Qt.WindowType.ToolTip and widget.isVisible():
                    widget.hide()
            except RuntimeError:
                pass
    QToolTip.hideText()


def configure_tooltips():
    app = QApplication.instance()
    if app is None or getattr(app, "_codepulse_tooltips", None) is not None:
        return
    palette = QToolTip.palette()
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
        palette.setColor(group, QPalette.ColorRole.ToolTipBase, QColor(TOOLTIP_BG))
        for role in (QPalette.ColorRole.ToolTipText, QPalette.ColorRole.WindowText, QPalette.ColorRole.Text):
            palette.setColor(group, role, QColor(TOOLTIP_FG))
    QToolTip.setPalette(palette)
    QToolTip.setFont(control_font(TOOLTIP_FONT_SIZE))
    guard = _TooltipStyle(app)
    guard._suspend_depth = 0
    guard._installed = True
    app.installEventFilter(guard)
    app._codepulse_tooltips = guard


def suspend_tooltip_filter(app=None) -> None:
    """在同步批量构树期间暂摘应用级提示过滤器，避免数十万次 C++→Python 事件空转。"""
    application = app if app is not None else QApplication.instance()
    guard = getattr(application, "_codepulse_tooltips", None) if application is not None else None
    if guard is None:
        return
    depth = getattr(guard, "_suspend_depth", 0) + 1
    guard._suspend_depth = depth
    if depth == 1 and getattr(guard, "_installed", True):
        application.removeEventFilter(guard)
        guard._installed = False


def resume_tooltip_filter(app=None) -> None:
    """与 `suspend_tooltip_filter` 配对：最外层结束时重新挂回过滤器。"""
    application = app if app is not None else QApplication.instance()
    guard = getattr(application, "_codepulse_tooltips", None) if application is not None else None
    if guard is None:
        return
    depth = max(0, getattr(guard, "_suspend_depth", 0) - 1)
    guard._suspend_depth = depth
    if depth == 0 and not getattr(guard, "_installed", True):
        application.installEventFilter(guard)
        guard._installed = True
