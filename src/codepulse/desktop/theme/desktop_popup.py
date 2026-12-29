"""Opaque menus and hover details using the shared semantic surface palette."""
from __future__ import annotations

from pathlib import Path
import re
import weakref

from codepulse.desktop import ASSETS
from math import ceil

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, QPointF, Signal
from PySide6.QtGui import QColor, QEnterEvent, QFont, QFontMetrics, QHoverEvent, QMouseEvent, QPainter, QPalette, QPixmap, QTextLayout, QWheelEvent
from PySide6.QtWidgets import QAbstractItemView, QAbstractScrollArea, QApplication, QHBoxLayout, QLabel, QVBoxLayout, QWidget
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.desktop.theme.svg_icon import render_svg
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, LIGHT_INK, LIGHT_MUTED, SIDEBAR_TITLE_SIZE, apply_font_weight, control_font, ui_px, ui_scale, remember_font


# 窗口边缘到卡片的透明环 = 投影的可用宽度。参考稿（2026-11-21）的浮层边缘是
# 一圈**轻而短**的灰晕（约 8~12px、贴卡处 5~8% 黑）加一道浅灰描边——8px 的环画
# 不开这套衰减，16px 又会让影子重成一坨泛光（用户两轮反馈后标定到 12px）。
# 布局内边距、卡面对齐的定位数学都从本常量推导，改这里即全线生效；个别按
# 窗口边定位的调用点见各自的 POPUP_MARGIN 补偿注释。
POPUP_MARGIN = 16
POPUP_ROW_HEIGHT = 30
POPUP_MAX_WIDTH = 320
SHADOW_DROP = 4


def paint_popup_shadow(painter, surface, radius, *, ring=POPUP_MARGIN, peak=None):
    """在卡片 *surface* 四周的透明环里画平滑高斯环境投影；卡片本体由调用方接着画。

    `WhitePopup` / `HoverCard` / `RoundedMenu` / `ShortcutsDialog` /
    `ImageLightbox` 共用这一套，保证全项目所有浮层阴影轻重一致、四边无断层。
    """
    from codepulse.desktop.theme.desktop_ui import cached_overlay_pixmap, paint_device_ratio
    dpr = paint_device_ratio(painter)
    resolved_peak = float((42.0 if theme.is_dark() else 26.0) if peak is None else peak)
    pad = int(ring)
    card = QRectF(pad, pad, surface.width(), surface.height())
    image = cached_overlay_pixmap(
        ('popupShadow', round(radius), ring, resolved_peak, theme.is_dark(), round(dpr, 3)),
        card.size() + QSize(2 * pad, 2 * pad), dpr,
        lambda p: _popup_shadow_layers(p, card, radius, ring, resolved_peak))
    painter.drawImage(QPointF(surface.left() - pad, surface.top() - pad), image)


def _popup_shadow_layers(painter, card, radius, ring, peak):
    theme.paint_gaussian_shadow_layers(painter, card, float(radius), float(ring), float(peak))
# 弹层被"点触发器"那一下收起后，触发器上那道一次性闸门的存活时间（毫秒）。
# 只用来兜住 Qt 的重放（实测比收起晚不止一轮事件循环），远短于用户再点一次
# 的正常间隔，不会让人"点了没反应"。
REPLAY_GUARD_MS = 250
POPUP_INK = LIGHT_INK
POPUP_MUTED = LIGHT_MUTED
POPUP_HOVER = "#f0f2f5"
POPUP_RULE = "#e4e9f1"
POPUP_STYLE = f"""
QWidget {{ background: transparent; color: {POPUP_INK}; font-family: {UI_FONT_STACK_CSS}; font-size:{BODY_SIZE}px; font-weight:500; }}
QLabel {{ border: none; }}
QPushButton {{ background: transparent; color: {POPUP_INK}; border: none; border-radius: 5px; padding: 0; }}
QPushButton:hover, QPushButton:focus {{ background: {POPUP_HOVER}; }}
QPushButton:pressed {{ background: #e9edef; }}
QPushButton:disabled {{ color: #a0a4aa; }}
QScrollArea, QAbstractItemView {{ background: transparent; border: none; outline: none; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0; padding: 0; border: none; }}
QScrollBar::handle:vertical {{ background: #c4c9ce; border-radius: 4px; min-height: 25px; margin: 0; border: none; }}
QScrollBar::handle:vertical:hover {{ background: {POPUP_MUTED}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; border: none; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
"""
MENU_ROW_STYLE = f"""
QPushButton {{ background: transparent; border: none; border-radius: 5px;
 text-align: left; padding: 0 12px; color: {POPUP_INK};
 font-family:{UI_FONT_STACK_CSS}; font-size:{BODY_SIZE}px; font-weight:500; }}
QPushButton:hover, QPushButton:focus {{ background: {POPUP_HOVER}; }}
QPushButton:pressed {{ background: #e9edef; }}
QPushButton:disabled {{ color: #a0a4aa; }}
"""
COMBO_VIEW_STYLE = f"""
QAbstractItemView {{ background: #ffffff; color: {POPUP_INK}; border: 1px solid {POPUP_RULE};
 border-radius: 14px; padding: 5px; selection-background-color: {POPUP_HOVER};
 selection-color: {POPUP_INK}; outline: none; }}
QAbstractItemView::item {{ min-height: 30px; border: none; padding: 3px 10px; }}
QAbstractItemView::item:selected {{ background: {POPUP_HOVER}; color: {POPUP_INK}; }}
"""


# Store semantic templates, so detached popup windows refresh with their owner.
def _semantic(sheet):
    replacements = {POPUP_INK: "@ink", POPUP_MUTED: "@muted", POPUP_HOVER: "@hover",
                    POPUP_RULE: "@border", "#ffffff": "@sheet", "#a0a4aa": "@faint",
                    "#e9edef": "@selected", "#c4c9ce": "@border_strong"}
    for source, target in replacements.items():
        sheet = sheet.replace(source, target)
    return sheet

POPUP_STYLE = _semantic(POPUP_STYLE)
MENU_ROW_STYLE = _semantic(MENU_ROW_STYLE)
COMBO_VIEW_STYLE = _semantic(COMBO_VIEW_STYLE)

# 原生菜单（QMenu）的字体、圆角卡片和阴影统一在 `desktop/theme/desktop_menu.py`：外形和字体
# 必须一起给，只贴字体的话菜单依旧是直角方窗。


def _medium(size: int) -> QFont:
    font = control_font(size)
    apply_font_weight(font, 500)
    return font


def popup_font(size: int, weight: int = 400, *, scaled=True) -> QFont:
    """Use the interface face for menu text, including custom-painted rows."""
    font = control_font(size, scaled=scaled)
    apply_font_weight(font, weight)
    return font


def refresh_popup_fonts(root):
    """Restore outline rendering after Qt's font stylesheet has been polished."""
    from codepulse.desktop.theme.desktop_ui import MONO_STACK, UI_STACK

    mono_only = set(MONO_STACK) - set(UI_STACK)
    root.ensurePolished()
    for widget in (root, *root.findChildren(QWidget)):
        current = widget.font()
        font = popup_font(current.pixelSize() if current.pixelSize() > 0 else ui_px(14),
                          int(current.weight()), scaled=False)
        font.setItalic(current.italic())
        if current.fixedPitch() or any(name in mono_only for name in current.families()):
            continue
        if current != font:
            remember_font(font, font.pixelSize() / ui_scale())
            widget.setFont(font)


def white_palette(widget):
    palette = widget.palette()
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
        for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Base, QPalette.ColorRole.Button):
            palette.setColor(group, role, theme.token_color("sheet"))
        for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText, QPalette.ColorRole.ButtonText):
            palette.setColor(group, role, theme.token_color("faint" if group == QPalette.ColorGroup.Disabled else "ink"))
        palette.setColor(group, QPalette.ColorRole.Highlight, theme.token_color("hover"))
        palette.setColor(group, QPalette.ColorRole.HighlightedText, theme.token_color("ink"))
    widget.setPalette(palette)


def popup_screen_area(widget: QWidget | None) -> QRect:
    """Return available screen geometry for *widget*, falling back to primary screen."""
    screen = widget.screen() if widget is not None else None
    if screen is None:
        screen = QApplication.primaryScreen()
    return screen.availableGeometry() if screen is not None else QRect()


def popup_window_bounds(owner: QWidget | None) -> QRect:
    """Return usable bounds constrained to the owning main window and screen."""
    area = popup_screen_area(owner)
    if owner is None:
        return area
    win = owner.window()
    frame = win.geometry() if win is not None else QRect()
    if area.isNull() or not frame.isValid():
        return area if not area.isNull() else frame
    overlap = area.intersected(frame)
    if overlap.width() < 320 or overlap.height() < 260:
        return area
    return overlap


def conversation_bounds_widget(owner: QWidget | None) -> QWidget | None:
    """Return the active conversation pane (``stage`` or ``chat_panel``) for *owner*."""
    if owner is None:
        return None
    win = owner.window()
    if win is None:
        return None
    for attr in ("stage", "chat_panel"):
        pane = getattr(win, attr, None)
        if pane is None or not isValid(pane):
            continue
        try:
            if pane.width() >= 120 and pane.height() >= 120 and pane.isVisibleTo(win):
                return pane
        except RuntimeError:
            continue
    return None


def popup_conversation_bounds(owner: QWidget | None) -> QRect:
    """Return usable global bounds constrained to the conversation pane, window, and screen."""
    fallback = popup_window_bounds(owner)
    pane = conversation_bounds_widget(owner)
    if pane is None:
        return fallback
    pane_rect = QRect(pane.mapToGlobal(QPoint(0, 0)), pane.size())
    if fallback.isNull():
        return pane_rect
    overlap = fallback.intersected(pane_rect)
    if overlap.width() < 120 or overlap.height() < 120:
        return fallback
    return overlap


def clamp_popup_to_screen(popup: QWidget) -> None:
    """Ensure a popup never overflows outside the available screen geometry."""
    area = popup_screen_area(popup)
    if area.isNull():
        return
    x, y = popup.x(), popup.y()
    if popup.width() <= area.width():
        x = max(area.left(), min(x, area.right() + 1 - popup.width()))
    else:
        x = area.left()
    if popup.height() <= area.height():
        y = max(area.top(), min(y, area.bottom() + 1 - popup.height()))
    else:
        y = area.top()
    if x != popup.x() or y != popup.y():
        popup.move(x, y)


def popup_open(popup) -> bool:
    """弹层还开着吗？

    持有已被 `WA_DeleteOnClose` 销毁的包装对象时按"已关闭"处理——直接问
    `isVisible()` 会抛 RuntimeError，那会让触发器永远开不出菜单。
    """
    if popup is None:
        return False
    try:
        return bool(popup.isVisible())
    except RuntimeError:
        return False


def settle_popup_trigger(trigger, *, mouse_dismissed: bool = True) -> None:
    """弹层收起后，把触发器从 `:hover` / `:focus` 的灰底里拉回**静止态**。

    这是本项目的统一设计约定：**任何"点击开合的弹层触发器"，在弹层关闭后的
    下一轮事件循环里必须回到静止外观**——不残留悬停灰底，也不残留焦点灰底。
    写新的弹层触发器时不需要（也不应该）自己实现这套清理：

    * 弹层是 `WhitePopup` 子类 → 构造时登记 `trigger` 属性即可，收起路径在
      基类 `hideEvent` 里统一走本函数；
    * 用原生 `QMenu` 的 → 调 `attach_popup_trigger_reset(menu, trigger)`。

    ── 为什么要专门做这件事 ─────────────────────────────────────────────

    这个问题历史上反复出现（artifact ⋯、侧栏 ⋯、模型行 ⋯ 各修过一轮），
    根因是 Qt 的两套状态在弹层场景下都会"卡住"：

    1. **悬停状态**。`Qt::Popup` 打开期间持有鼠标抓取，触发器的 Enter /
       Leave 事件流被冻结；收起时 Qt 是否补发合成 Enter、之后指针离开是否
       有 Leave，**取决于平台的输入路由**（同一套代码在不同环境能观测到
       相反结果）。QSS 的 `:hover` 等的就是那一次 Leave——等不到，灰底就
       一直亮着，`underMouse()` 这个属性本身也已经是错的。
    2. **焦点状态**。收起弹层时 Qt 会把焦点还给触发器，而按钮样式普遍是
       `:hover, :focus` 共用一层灰底（artifactMore / providerAction 都这
       样）——焦点不清，鼠标移开灰底同样不走。

    所以不能指望 Qt 的悬停事件流自己恢复，必须在收起后**主动**：抹掉
    `WA_UnderMouse`、补发一次 `Leave`（让 QSS 样式把 hover 态卸掉）、并
    把鼠标流程带回来的焦点清掉。`singleShot(0)` 延后一轮执行：排在 Qt 收
    起弹层时补发的合成 Enter 之后，否则会被它重新点亮。

    收起后指针若仍停在触发器上：外观保持静止，等指针真正离开再进入才重新
    悬停——与自绘控件的 `HoverSuppressionMixin`（desktop/theme/desktop_ui.py）是同一条
    产品语义，两套实现表现一致。

    `mouse_dismissed=False` 表示键盘 / 程序收起（Esc、点了动作项）：悬停
    照常归位，但**不清焦点**——键盘用户 Esc 关掉菜单后焦点要留在触发器上，
    这条语义与 `PopupToggle` 收起分支里的注释一致。
    """
    if trigger is None:
        return
    try:
        # underMouse() 本身就是坏掉的那个属性，不能拿它做判断；这里无条件归位。
        trigger.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
        trigger._settling_hover_leave = True
        try:
            QApplication.sendEvent(trigger, QEvent(QEvent.Type.Leave))
        finally:
            trigger._settling_hover_leave = False
        if mouse_dismissed and QApplication.focusWidget() is trigger:
            trigger.clearFocus()
        trigger.update()
    except RuntimeError:          # 触发器已被销毁
        return


def attach_popup_trigger_reset(menu, trigger) -> None:
    """给原生 `QMenu` 的触发器挂上同一套收起归位（设计说明见 `settle_popup_trigger`）。

    QMenu 收起没有 hideEvent 钩子可子类化，走 `aboutToHide`；鼠标与 Esc 收起
    无法区分，焦点按鼠标流程处理——QMenu 场景的触发器通常是 TabFocus 策略的
    按钮，键盘流程根本不会把焦点落在它身上，不受影响。
    """
    menu.aboutToHide.connect(
        lambda: QTimer.singleShot(0, trigger, lambda: settle_popup_trigger(trigger)))


class PopupToggle(QObject):
    """让"再点一次触发器"稳定地收起弹层，而不是关掉又立刻打开。

    Qt::Popup 打开时，在触发器上按下有两条路径：

    * **按下直接落到触发器**（弹层的鼠标 grab 还没建立、合成事件）：弹层根本
      不知道，得由触发器自己关。这类触发器常写成"弹层已存在就 return"
      （`AnimatedComboBox.showPopup`），于是第二下毫无反应。
    * **按下先落到弹层窗口**：Qt 收起弹层，然后把这次按下**重放**给触发器；
      重放的那一下会在弹层已经关掉之后又跑一遍打开逻辑，看上去还是"没反应"。
      这条靠两道保险：`WhitePopup.mousePressEvent` 先设 `WA_NoMouseReplay` 从
      源头掐掉重放；真被重放了，再由下面的 `arm()` 闸门吞掉那一下。

    两条路径都要求"吞掉这次按下"，否则 `clicked` / `showPopup` 会再跑一遍打开
    逻辑。两种按下事件都要认——连点两下时系统只发 `MouseButtonDblClick`。
    """

    def __init__(self, trigger, is_open, close):
        super().__init__(trigger)
        self._trigger = trigger
        self._is_open = is_open
        self._close = close
        self._armed = False
        self._guard = QTimer(self)
        self._guard.setSingleShot(True)
        self._guard.timeout.connect(self._expire)
        trigger.installEventFilter(self)

    @classmethod
    def attach(cls, trigger, is_open, close):
        """一个触发器只挂一个开关；顶栏按钮每次弹菜单都重新登记取状态的方法。"""
        toggle = getattr(trigger, "_popup_toggle", None)
        if toggle is None:
            toggle = cls(trigger, is_open, close)
            trigger._popup_toggle = toggle
        else:
            toggle._is_open, toggle._close = is_open, close
        return toggle

    def arm(self, ms: int | None = None) -> None:
        """弹层刚被"点触发器"的那一下收起，给触发器上一道一次性闸门。

        为什么不按事件循环轮次过期：实测重放会比收起晚不止一轮（按下→hide→
        release→重放按下），`singleShot(0)` 式的标记到那时已经失效。所以按"刚收起
        之后的紧接着一次按下"来认，窗口取得很短（见 `REPLAY_GUARD_MS`）——用户
        自己再点一次的正常间隔远大于它，不会被误吞。
        """
        self._armed = True
        self._guard.start(REPLAY_GUARD_MS if ms is None else ms)

    def _expire(self) -> None:
        self._armed = False
        self._guard.stop()

    def eventFilter(self, watched, event):
        # **双击必须一起处理**：用户"点开→马上再点同一个位置"时，第二下在系统看来
        # 不是 MouseButtonPress 而是 MouseButtonDblClick（默认 500ms 内、同一位置）。
        # 只认 press 的话这一下会漏到 `QWidget::mouseDoubleClickEvent`，而它的默认
        # 实现就是转调 mousePressEvent——弹层刚收起又被打开，看起来就是"点了没反应"。
        if (event.type() not in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                or event.button() != Qt.MouseButton.LeftButton):
            return False
        if self._is_open():
            self._close()
            self._expire()
            # The pointer is still on the trigger after this "click again to
            # close" gesture. Let custom-painted chips fall back to rest
            # instead of keeping the hover pill until the pointer leaves.
            suppress = getattr(self._trigger, "suppress_hover_until_leave", None)
            if callable(suppress):
                suppress()
            # Also drop the focus Qt handed back when the popup closed. Mouse
            # users should not keep a focus ring/shade on a dismissed trigger;
            # keyboard dismissal (Escape) never takes this branch.
            self._trigger.clearFocus()
            return True
        if self._armed:
            # 这就是被重放回来的那一下：弹层已经被它自己关掉了，不能再开回来。
            self._expire()
            return True
        return False


def arm_trigger_replay_guard(trigger, ms: int | None = None) -> None:
    """让触发器的开关进入"下一按下作废"状态；没挂开关就什么也不做。"""
    try:
        toggle = getattr(trigger, "_popup_toggle", None)
    except RuntimeError:          # 触发器已被销毁
        return
    if toggle is not None:
        toggle.arm(ms)


class _PopupHoverForwarder(QObject):
    """在 Qt::Popup 抓取鼠标期间，把卡面外的悬停、移动与滚轮事件同步给底下窗口里的控件。

    Qt::Popup 打开时会全局抓取鼠标，导致主窗口里的会话行、侧栏按钮等控件收不到
    Enter / Leave / HoverMove / MouseMove，且滚动聊天上下文等滚轮事件也会被弹层
    吞掉。这里在保持 Qt::Popup 语义（activePopupWidget、级联守卫、点击外部收起）
    的前提下，把落在所有已开弹层卡面之外的指针移动与滚轮事件转发给下方控件，
    并在弹层关闭时清理手动写入的悬停态避免残留。
    """

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._popups: dict[int, tuple[weakref.ref[QWidget], int]] = {}
        self._connected_destroy: set[int] = set()
        self._installed = False
        self._forwarding = False
        self._forwarding_wheel = False
        self._entered_chain: list[weakref.ref[QWidget]] = []
        self._last_local_pos: QPointF | None = None

    def register(self, popup: QWidget, *, inset: int = POPUP_MARGIN) -> None:
        key = id(popup)
        if key not in self._connected_destroy:
            self._connected_destroy.add(key)
            popup.destroyed.connect(lambda *_args, target_key=key: self._on_destroyed(target_key))
        self._popups[key] = (weakref.ref(popup), int(inset))
        self._sync_filter()

    def unregister(self, popup: QWidget) -> None:
        self._popups.pop(id(popup), None)
        self._prune_popups()
        if not self._visible_popups():
            self._clear_target(settling=True)
        self._sync_filter()

    def _on_destroyed(self, key: int) -> None:
        self._connected_destroy.discard(key)
        self._popups.pop(key, None)
        self._prune_popups()
        if not self._visible_popups():
            self._clear_target(settling=True)
        self._sync_filter()

    def _prune_popups(self) -> None:
        stale = []
        for key, (ref, _inset) in self._popups.items():
            popup = ref()
            if popup is None or not isValid(popup):
                stale.append(key)
        for key in stale:
            self._popups.pop(key, None)
            self._connected_destroy.discard(key)

    def _visible_popups(self) -> list[tuple[QWidget, int]]:
        self._prune_popups()
        visible: list[tuple[QWidget, int]] = []
        for ref, inset in self._popups.values():
            popup = ref()
            if popup is not None and isValid(popup) and popup.isVisible():
                visible.append((popup, inset))
        return visible

    def _sync_filter(self) -> None:
        app = QApplication.instance()
        if app is None:
            return
        want = bool(self._visible_popups())
        if want and not self._installed:
            app.installEventFilter(self)
            self._installed = True
        elif not want and self._installed:
            app.removeEventFilter(self)
            self._installed = False

    def _inside_any_popup_card(self, global_pos: QPoint) -> bool:
        for popup, inset in self._visible_popups():
            card = popup.rect().adjusted(inset, inset, -inset, -inset)
            if card.isValid() and QRect(popup.mapToGlobal(card.topLeft()), card.size()).contains(global_pos):
                return True
        return False

    def _in_popup_window(self, widget: QWidget | None) -> bool:
        if widget is None or not isValid(widget):
            return False
        win = QWidget.window(widget) if isinstance(widget, QWidget) else None
        if win is None or not isValid(win):
            return False
        if id(win) in self._popups:
            return True
        return win.windowType() == Qt.WindowType.Popup

    @staticmethod
    def _host_window(popup: QWidget) -> QWidget | None:
        trigger = getattr(popup, "trigger", None)
        if isinstance(trigger, QWidget) and isValid(trigger):
            win = QWidget.window(trigger)
            if win is not None and isValid(win) and win is not popup:
                return win
        parent = popup.parentWidget()
        if parent is not None and isValid(parent):
            win = QWidget.window(parent)
            if win is not None and isValid(win) and win is not popup:
                return win
        return None

    @staticmethod
    def _deepest_child_at(root: QWidget, global_pos: QPoint) -> QWidget | None:
        pos = root.mapFromGlobal(global_pos)
        if not root.rect().contains(pos):
            return None
        current = root
        while True:
            child = current.childAt(pos)
            if child is None:
                return current
            pos = child.mapFrom(current, pos)
            current = child

    def _target_at(self, global_pos: QPoint, active: QWidget) -> QWidget | None:
        widget_at = QApplication.widgetAt(global_pos)
        if widget_at is not None and not self._in_popup_window(widget_at):
            return widget_at
        host = self._host_window(active)
        if host is not None and host.isVisible():
            return self._deepest_child_at(host, global_pos)
        return None

    def _live_entered_chain(self) -> list[QWidget]:
        live: list[QWidget] = []
        for ref in self._entered_chain:
            w = ref()
            if w is not None and isValid(w):
                live.append(w)
        return live

    def _current_target(self) -> QWidget | None:
        live = self._live_entered_chain()
        return live[-1] if live else None

    @staticmethod
    def _chain_for(target: QWidget | None) -> list[QWidget]:
        if target is None or not isValid(target) or not target.isVisible():
            return []
        chain: list[QWidget] = []
        top = target.window()
        current: QWidget | None = target
        while current is not None and isValid(current):
            chain.append(current)
            if current is top:
                break
            current = current.parentWidget()
        chain.reverse()
        return chain

    def _leave_widget(self, widget: QWidget, global_pos: QPoint, *, settling: bool, is_leaf: bool) -> None:
        if not isValid(widget):
            return
        widget.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
        had_settling = getattr(widget, "_settling_hover_leave", False)
        if settling:
            widget._settling_hover_leave = True
        try:
            QApplication.sendEvent(widget, QEvent(QEvent.Type.Leave))
            if widget.testAttribute(Qt.WidgetAttribute.WA_Hover) or isinstance(widget.parentWidget(), QAbstractItemView):
                old_lp = self._last_local_pos if (is_leaf and self._last_local_pos is not None) else QPointF(-1, -1)
                QApplication.sendEvent(
                    widget,
                    QHoverEvent(QEvent.Type.HoverLeave, QPointF(-1, -1), QPointF(global_pos), old_lp),
                )
        finally:
            if settling:
                widget._settling_hover_leave = had_settling
        if is_leaf:
            widget.update()

    @staticmethod
    def _enter_widget(widget: QWidget, global_pos: QPoint, *, is_leaf: bool) -> None:
        if not isValid(widget) or not widget.isVisible():
            return
        widget.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
        lp = QPointF(widget.mapFromGlobal(global_pos))
        QApplication.sendEvent(widget, QEnterEvent(lp, lp, QPointF(global_pos)))
        if widget.testAttribute(Qt.WidgetAttribute.WA_Hover) or isinstance(widget.parentWidget(), QAbstractItemView):
            QApplication.sendEvent(
                widget,
                QHoverEvent(QEvent.Type.HoverEnter, lp, QPointF(global_pos), lp),
            )
        if is_leaf:
            widget.update()

    def _clear_target(self, global_pos: QPoint | None = None, *, settling: bool = False) -> None:
        if not self._entered_chain:
            self._last_local_pos = None
            return
        pos = global_pos if global_pos is not None else QPoint(-1, -1)
        old_chain = self._live_entered_chain()
        self._entered_chain = []
        leaf = old_chain[-1] if old_chain else None
        was_forwarding = self._forwarding
        self._forwarding = True
        try:
            for w in reversed(old_chain):
                self._leave_widget(w, pos, settling=settling, is_leaf=(w is leaf))
        finally:
            self._forwarding = was_forwarding
            self._last_local_pos = None

    def _forward_to(self, target: QWidget | None, global_pos: QPoint, modifiers: Qt.KeyboardModifier) -> None:
        old_chain = self._live_entered_chain()
        old_target = old_chain[-1] if old_chain else None
        new_chain = self._chain_for(target)
        new_target = new_chain[-1] if new_chain else None

        prefix = 0
        limit = min(len(old_chain), len(new_chain))
        while prefix < limit and old_chain[prefix] is new_chain[prefix]:
            prefix += 1

        to_leave = list(reversed(old_chain[prefix:]))
        to_enter = new_chain[prefix:]

        self._forwarding = True
        try:
            for w in to_leave:
                self._leave_widget(w, global_pos, settling=False, is_leaf=(w is old_target))
            self._entered_chain = [weakref.ref(w) for w in new_chain]
            for w in to_enter:
                self._enter_widget(w, global_pos, is_leaf=(w is new_target))

            if new_target is None or not isValid(new_target):
                self._last_local_pos = None
                return

            lp = QPointF(new_target.mapFromGlobal(global_pos))
            old_lp = self._last_local_pos if (old_target is new_target and self._last_local_pos is not None) else lp
            self._last_local_pos = lp
            for w in new_chain:
                if not isValid(w):
                    continue
                if w is new_target or w.testAttribute(Qt.WidgetAttribute.WA_Hover):
                    w_lp = lp if w is new_target else QPointF(w.mapFromGlobal(global_pos))
                    w_old = old_lp if w is new_target else w_lp
                    QApplication.sendEvent(
                        w,
                        QHoverEvent(QEvent.Type.HoverMove, w_lp, QPointF(global_pos), w_old),
                    )
            if isValid(new_target) and new_target.hasMouseTracking():
                QApplication.sendEvent(
                    new_target,
                    QMouseEvent(
                        QEvent.Type.MouseMove,
                        lp,
                        QPointF(global_pos),
                        Qt.MouseButton.NoButton,
                        Qt.MouseButton.NoButton,
                        modifiers,
                    ),
                )
        finally:
            self._forwarding = False

    @staticmethod
    def _make_wheel_event(widget: QWidget, global_pos: QPoint, event: QWheelEvent) -> QWheelEvent:
        forwarded = QWheelEvent(
            QPointF(widget.mapFromGlobal(global_pos)),
            event.globalPosition(),
            event.pixelDelta(),
            event.angleDelta(),
            event.buttons(),
            event.modifiers(),
            event.phase(),
            event.inverted(),
            event.source(),
        )
        forwarded.ignore()
        return forwarded

    def _forward_bar_wheel(self, area: QAbstractScrollArea, global_pos: QPoint, event: QWheelEvent) -> bool:
        angle = event.angleDelta()
        pixel = event.pixelDelta()
        dx = pixel.x() if pixel.x() else angle.x()
        dy = pixel.y() if pixel.y() else angle.y()
        if event.modifiers() & Qt.KeyboardModifier.AltModifier:
            dx, dy = dy, dx
        if not dx and not dy:
            return False
        candidates: list[tuple[object, Qt.ScrollBarPolicy, bool]] = []
        if dy:
            candidates.append((area.verticalScrollBar(), area.verticalScrollBarPolicy(), True))
        if dx and (not dy or abs(dx) > abs(dy)):
            candidates.insert(0, (area.horizontalScrollBar(), area.horizontalScrollBarPolicy(), False))
        for bar, policy, is_vertical in candidates:
            if (
                bar is None
                or not isValid(bar)
                or not bar.isEnabled()
                or policy == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                or bar.maximum() <= bar.minimum()
            ):
                continue
            # Call bar.wheelEvent directly: QAbstractScrollArea.wheelEvent uses
            # sendEvent, which Qt's activePopupWidget grab drops across windows.
            bar_ev = self._make_wheel_event(bar, global_pos, event)
            bar.wheelEvent(bar_ev)
            if bar_ev.isAccepted():
                return True
            px_delta = pixel.y() if is_vertical else pixel.x()
            ang_delta = angle.y() if is_vertical else angle.x()
            if px_delta and not ang_delta:
                new_val = max(bar.minimum(), min(bar.maximum(), bar.value() - px_delta))
                if new_val != bar.value():
                    bar.setValue(new_val)
                    return True
        return False

    def _forward_wheel(self, active: QWidget, event: QWheelEvent) -> bool:
        from codepulse.desktop.theme.desktop_scrollbars import ContainWheelMixin, contain_boundary_wheel

        global_pos = event.globalPosition().toPoint()
        if self._inside_any_popup_card(global_pos):
            return False
        target = self._target_at(global_pos, active)
        if target is None:
            return False
        has_ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        self._forwarding_wheel = True
        try:
            current: QWidget | None = target
            while current is not None and isValid(current):
                if current.isVisible() and current.isEnabled():
                    if isinstance(current, QAbstractScrollArea):
                        wheel_helper = getattr(current, "_wheel_scroll", None)
                        if wheel_helper is not None:
                            forwarded = self._make_wheel_event(current, global_pos, event)
                            current.wheelEvent(forwarded)
                            if forwarded.isAccepted():
                                event.accept()
                                return True
                            if not has_ctrl and self._forward_bar_wheel(current, global_pos, event):
                                event.accept()
                                return True
                        else:
                            if not has_ctrl and self._forward_bar_wheel(current, global_pos, event):
                                event.accept()
                                return True
                            if isinstance(current, ContainWheelMixin):
                                boundary_ev = self._make_wheel_event(current, global_pos, event)
                                if contain_boundary_wheel(current, boundary_ev):
                                    event.accept()
                                    return True
                            elif has_ctrl:
                                forwarded = self._make_wheel_event(current, global_pos, event)
                                current.wheelEvent(forwarded)
                                if forwarded.isAccepted():
                                    event.accept()
                                    return True
                    else:
                        forwarded = self._make_wheel_event(current, global_pos, event)
                        current.wheelEvent(forwarded)
                        if forwarded.isAccepted():
                            event.accept()
                            return True
                current = current.parentWidget()
        finally:
            self._forwarding_wheel = False
        return False

    def eventFilter(self, watched, event):
        etype = event.type()
        if etype == QEvent.Type.Wheel:
            if self._forwarding or self._forwarding_wheel:
                return False
            if not isinstance(watched, QWidget) or not isValid(watched):
                return False
            active = QApplication.activePopupWidget()
            if active is None or id(active) not in self._popups or not active.isVisible():
                return False
            if watched.window() is not active:
                return False
            return self._forward_wheel(active, event)
        if self._forwarding or etype != QEvent.Type.MouseMove:
            return False
        if not isinstance(watched, QWidget) or not isValid(watched):
            return False
        active = QApplication.activePopupWidget()
        if active is None or id(active) not in self._popups or not active.isVisible():
            return False
        if watched.window() is not active:
            return False
        global_pos = event.globalPosition().toPoint()
        if event.buttons() != Qt.MouseButton.NoButton:
            if not self._inside_any_popup_card(global_pos):
                self._clear_target(global_pos)
            return False
        if self._inside_any_popup_card(global_pos):
            self._clear_target(global_pos)
            return False
        target = self._target_at(global_pos, active)
        self._forward_to(target, global_pos, event.modifiers())
        return False


_HOVER_FORWARDER: _PopupHoverForwarder | None = None


def _hover_forwarder() -> _PopupHoverForwarder | None:
    global _HOVER_FORWARDER
    app = QApplication.instance()
    if app is None:
        return None
    if _HOVER_FORWARDER is None or not isValid(_HOVER_FORWARDER) or _HOVER_FORWARDER.parent() is not app:
        _HOVER_FORWARDER = _PopupHoverForwarder(app)
    return _HOVER_FORWARDER


def register_hover_popup(popup: QWidget, *, inset: int = POPUP_MARGIN) -> None:
    """在弹层可见期间登记指针悬停转发。"""
    forwarder = _hover_forwarder()
    if forwarder is not None:
        forwarder.register(popup, inset=inset)


def unregister_hover_popup(popup: QWidget) -> None:
    """弹层收起后注销指针悬停转发并清理残留的悬停状态。"""
    forwarder = _hover_forwarder()
    if forwarder is not None:
        forwarder.unregister(popup)


class WhitePopup(QWidget):
    """Opaque themed menu with a small neutral shadow inside its own bounds."""
    corner_radius = 14
    # 谁点开的这个弹层：按下落在它身上时，用来判断"这一下其实点在触发器上"。
    # 子类在构造里显式登记——`parentWidget()` 不一定就是触发器（顶栏菜单挂在窗口上）。
    trigger = None

    def __init__(self, owner, flags=Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint):
        if flags & Qt.WindowType.FramelessWindowHint:
            flags |= Qt.WindowType.NoDropShadowWindowHint
        super().__init__(owner, flags)
        self._font_refresh_pending = False
        self._typography_ready = False
        self._typography_scale = ui_scale()
        self._typography_prepared = False
        self._dismissed_by_mouse = False
        self.trigger = owner
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setFont(control_font(14))
        white_palette(self)
        theme.style_widget(self, POPUP_STYLE, light=False)
        self._typography_ready = True

    def _refresh_theme_palette(self):
        white_palette(self)

    def changeEvent(self, event):
        super().changeEvent(event)
        if (event.type() == QEvent.Type.StyleChange and getattr(self, '_typography_ready', False)
                and not self._font_refresh_pending):
            self._font_refresh_pending = True
            QTimer.singleShot(0, self, self._refresh_fonts)

    def _refresh_fonts(self):
        self._font_refresh_pending = False
        self.refresh_typography()

    def prepare_typography(self, scale=None):
        """Remember design dimensions before the application changes its scale."""
        self._typography_prepared = True
        scale = scale or self._typography_scale
        for widget in (self, *self.findChildren(QWidget)):
            for axis in ('Width', 'Height'):
                if widget is self and axis == 'Height':
                    continue  # The popup's final height comes from its layout.
                minimum = getattr(widget, 'minimum' + axis)()
                maximum = getattr(widget, 'maximum' + axis)()
                if minimum != maximum or minimum <= 1:
                    continue  # Keep 1px hairline dividers unscaled across UI scales.
                key = '_popupTypography' + axis
                rendered = widget.property(key + 'Rendered')
                if rendered != minimum:
                    widget.setProperty(key, minimum / scale)
                    widget.setProperty(key + 'Rendered', minimum)

    def refresh_typography(self) -> bool:
        # 同一缩放档 + 同一主题下排过版就不再重复：showEvent 每次弹出都会调
        # _refresh_fonts → 这里，原来的三遍 findChildren + setFont 风暴全部落在
        # 点击打开弹层的路径上。档位/主题变了（或首次）才真正重排。
        # 返回是否真的动了布局：子类靠它决定要不要跟着重摆——构造期 StyleChange
        # 挂起的延迟调用恰好落在 show 之后一拍，无变化时跟着动一下就会把刚开始
        # 的滑入/淡入掐成硬切。
        signature = (ui_scale(), theme.current())
        if getattr(self, '_typography_applied', None) == signature and not self._typography_prepared:
            return False
        if not self._typography_prepared:
            self.prepare_typography()
        refresh_popup_fonts(self)
        for widget in (self, *self.findChildren(QWidget)):
            for axis in ('Width', 'Height'):
                key = '_popupTypography' + axis
                base = widget.property(key)
                if base is None or getattr(widget, 'minimum' + axis)() != getattr(widget, 'maximum' + axis)():
                    continue
                if getattr(widget, 'minimum' + axis)() == 1 or base <= 1:
                    continue
                target = ui_px(base)
                widget.setProperty(key + 'Rendered', target)
                getattr(widget, 'setFixed' + axis)(target)
        self._typography_scale = ui_scale()
        self._typography_applied = signature
        self._typography_prepared = False
        layout = self.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
            if self.minimumHeight() == self.maximumHeight():
                height = layout.totalHeightForWidth(self.width())
                self.setFixedHeight(height if height >= 0 else layout.totalSizeHint().height())
            else:
                self.adjustSize()
        if self.isVisible():
            clamp_popup_to_screen(self)
        return True

    def showEvent(self, event):
        # 重放开关是**一次性**的：每次弹出都从"允许重放"起算。同一个弹层对象被
        # 复用（不重建）时，上一次点触发器留下的开关不能带到下一次。
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay, False)
        self._dismissed_by_mouse = False
        super().showEvent(event)
        self._refresh_fonts()
        clamp_popup_to_screen(self)
        if self.windowType() == Qt.WindowType.Popup:
            register_hover_popup(self, inset=POPUP_MARGIN)

    def hideEvent(self, event):
        """收起时把触发器拉回静止态（设计说明见 `settle_popup_trigger`）。

        这里是所有玻璃弹层的唯一收起咽喉：不管弹层是"自己吃掉外面的按下"关的
        （WA_NoMouseReplay 生效时触发器那一次点击什么都收不到）、被 `PopupToggle`
        关的、Esc 关的、还是点了菜单动作项关的，都会走到这里。`_dismissed_by_mouse`
        只在"有鼠标按下进过这个弹层"时为真——用它区分 Esc 的键盘收起，键盘流程
        不清焦点。
        """
        unregister_hover_popup(self)
        super().hideEvent(event)
        trigger = self.trigger
        if not isinstance(trigger, QWidget):
            return
        # trigger 未登记成具体按钮时默认是 owner——那可能是整个窗口。对窗口归位
        # 也无害：窗口自身没有 :hover 规则，子控件的悬停状态是各自的属性，不受
        # 父级的 Leave 影响。
        mouse_dismissed = self._dismissed_by_mouse
        # 绑定 receiver=trigger：触发器若在定时器触发前被销毁，这一下自动作废。
        QTimer.singleShot(0, trigger, lambda: settle_popup_trigger(trigger, mouse_dismissed=mouse_dismissed))

    def mousePressEvent(self, event):
        """点在**触发器**上时，别让 Qt 把这次按下重放回触发器。

        Qt::Popup 会抢走所有按下：点触发器时，按下先到弹层窗口，Qt 随即用
        `QApplicationPrivate::closePopup` 收起弹层（只 `hide()`，不发 QCloseEvent），
        然后把这一下**重放**给触发器。触发器的打开逻辑（`showPopup` / `clicked`）
        正好就挂在那次按下上——弹层刚收起，重放的那一下又把它打开，用户看到的就是
        "再点一次没反应"。

        两道保险，因为重放是否发生取决于平台的输入路由（同一套代码在不同环境下
        能观测到"有重放"和"没重放"两种结果）：

        * `WA_NoMouseReplay`——Qt 为这个场景准备的开关，设上之后收起弹层时不再
          重放。它必须**在处理这次按下时**就设好，重放与否紧跟着这次按下决定；
        * 触发器上的闸门（`PopupToggle.arm`）——万一还是重放了，那一下也会被吞掉。

        **只处理左键**：右键上下文菜单的重放是期望行为——在别处再右键 = 把菜单
        挪过去；拦掉的话用户得右键两次才看得到菜单。
        """
        if event.button() == Qt.MouseButton.LeftButton:
            # 鼠标按下进过弹层 = 这次收起（无论落在触发器还是别处）是鼠标流程。
            self._dismissed_by_mouse = True
        if event.button() == Qt.MouseButton.LeftButton and self._press_on_trigger(event):
            self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
            arm_trigger_replay_guard(self.trigger)
        super().mousePressEvent(event)

    def _press_on_trigger(self, event) -> bool:
        # 先排除"点在弹层卡面自己身上"：外圈 POPUP_MARGIN 是透明投影环，若恰好
        # 搭在触发器上，点到透明环上仍应算"点在触发器上"，不能拦住收起判断。
        surface = self.rect().adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
        if surface.contains(event.position().toPoint()):
            return False
        trigger = self.trigger
        try:
            if not isinstance(trigger, QWidget):
                return False
            return trigger.rect().contains(trigger.mapFromGlobal(event.globalPosition().toPoint()))
        except RuntimeError:          # 触发器已销毁，谈不上"点在它上面"
            return False

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            # The outer pixels stay transparent. The shadow lives in that ring;
            # the solid card prevents wallpaper from muddying text.
            paint_popup_shadow(painter, surface, self.corner_radius)
            if theme.paint_animation_surface(self, painter, surface, self.corner_radius, backdrop=True):
                return
            theme.paint_surface(painter, surface, self.corner_radius,
                                fill=theme.token_color("sheet"),
                                border=self._card_border())

    def _card_border(self) -> QColor:
        """卡面细亮边（2026-11-20 铺开到全部弹窗的统一轮廓）。

        默认取 `popup_card_border()`；个别弹层想换色或去掉，覆写这里即可
        （GlassAddPopup 那条注释说的"已提升为 WhitePopup 基类默认"就是它）。
        """
        return popup_card_border()

def popup_card_border() -> QColor:
    """弹层统一描边色：全项目浮层卡面的清晰轮廓。

    浅色档用克制的中性细边（alpha 34 ≈ #dddddd）配合高斯阴影托起白卡边界；
    深色档用微弱白边托起暗面边缘。
    """
    return QColor(255, 255, 255, 22) if theme.is_dark() else QColor(0, 0, 0, 22)


def style_combo_popup(combo):
    """Keep the settings combo's detached list white across theme refreshes."""
    view = combo.view()
    white_palette(view)
    white_palette(view.viewport())
    # 列表描边与别的弹层同源（COMBO_VIEW_STYLE 里那道 @border 压白卡太淡）：
    # 后写的规则覆盖前面的 border，浅色档才有一圈看得见的浅灰边。
    edge = popup_card_border()
    theme.style_widget(view, COMBO_VIEW_STYLE +
                       f"QAbstractItemView {{ border: 1px solid rgba({edge.red()}, {edge.green()}, "
                       f"{edge.blue()}, {round(edge.alpha() / 255, 3)}) }}", light=False)
    container = view.parentWidget()
    if container is not None:
        white_palette(container)
        theme.style_widget(container, "QFrame { background: @sheet; border: none; border-radius: 14px; }", light=False)


# ── 悬停信息卡 ────────────────────────────────────────────────
#
# 白色信息卡，固定在锚点旁边。和 `WhitePopup` 的关键区别：
#
# * 它是**子控件**，画在窗口自己的 backing store 里，不是独立顶层窗口——没有焦点 /
#   激活 / 层级问题，也不会被 Windows 的 popup 语义当成菜单抢走点击；
# * 卡片本身可点击：悬停先看摘要，点一下直接打开对应会话并跟到最新消息。列表和
#   工作区按钮（包括「默认工作区」）共用这一张卡，鼠标沿项目移过时只切换内容和位置。

CARD_MAX_TITLE_W = 232
CARD_PAD_X = 14
CARD_PAD_Y = 11
CARD_ROW_GAP = 6
CARD_TITLE_MIN_W = 136
CARD_GUTTER_GAP = 14
CARD_MIN_GUTTER_SURFACE = 140
CARD_RADIUS = 12
# 卡片与锚点（会话行）之间的缝。跟原生提示的 `TIP_GAP` 同源：两处都是"贴着锚点
# 留一口气"，数值一致才不会看起来是两套东西。
CARD_GAP = 10

HOVER_CARD_STYLE = f"""
QWidget {{ background: transparent; color: {POPUP_INK}; font-family: {UI_FONT_STACK_CSS}; }}
QLabel {{ border: none; background: transparent; }}
"""

from functools import lru_cache


@lru_cache(maxsize=256)
def _read_popup_svg(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def glyph_pixmap(name: str, colour: str, size: int = 14, dpr: float = 1.0) -> QPixmap:
    """把 assets 下的字形按指定颜色渲染成位图；栅格与缓存在 desktop.theme.svg_icon 统一。"""
    source = ASSETS / f"{name}.svg"
    svg = _read_popup_svg(source).replace("currentColor", colour)
    return render_svg(svg, dpr=dpr, width=size, height=size)


def _strip_inline_code_ticks(text: str) -> str:
    """Strip paired Markdown inline-code backticks for plain-text title displays."""
    return re.sub(r"(`+)([^`\n]+?)\1", r"\2", text or "")


def _shaped_height(label: QLabel, text: str, width: int) -> int:
    """Measure real shaped height (including CJK fallback fonts such as Noto Sans SC)."""
    if not text:
        return label.fontMetrics().height()
    shaped = QTextLayout(text.replace("\n", "\u2028"), label.font())
    shaped.beginLayout()
    lines = []
    while (line := shaped.createLine()).isValid():
        line.setLineWidth(max(1, width))
        lines.append(line)
    shaped.endLayout()
    return max(label.fontMetrics().height(), ceil(sum(line.height() for line in lines)))


class HoverCard(QWidget):
    """一张固定在锚点旁边的简约信息卡；仅呈现完整标题与单行元信息，位置由锚点算出。"""

    entered = Signal()
    left = Signal()
    activated = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVisible(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        theme.style_widget(self, _semantic(HOVER_CARD_STYLE))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN + CARD_PAD_X, POPUP_MARGIN + CARD_PAD_Y,
                                  POPUP_MARGIN + CARD_PAD_X, POPUP_MARGIN + CARD_PAD_Y)
        layout.setSpacing(CARD_ROW_GAP)

        self.title = QLabel("")
        self.title.setWordWrap(True)
        self.title.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        # 和它所描述的那一行同字号（`SIDEBAR_TITLE_SIZE`）：用轻盈一档的中等字重，
        # 既从下方灰阶元信息里提出来，又不显得死板压重。
        self.title.setFont(_medium(SIDEBAR_TITLE_SIZE))
        # Local size declarations survive the window's QWidget font rule.
        # setFont() alone is overridden when Qt repolishes a cached card.
        theme.style_widget(self.title, f"color:@ink; font-size:{SIDEBAR_TITLE_SIZE}px; font-weight:500;")
        layout.addWidget(self.title)

        self.meta = QWidget()
        meta = QHBoxLayout(self.meta)
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(5)
        self.project = QLabel("")
        self.project.setTextFormat(Qt.TextFormat.PlainText)
        self.project.setFont(control_font(12))
        theme.style_widget(self.project, "color:@muted; font-size:12px; font-weight:400;")
        meta.addWidget(self.project)

        self.separator = QLabel("·")
        self.separator.setTextFormat(Qt.TextFormat.PlainText)
        self.separator.setFont(control_font(12))
        theme.style_widget(self.separator, "color:@faint; font-size:12px; font-weight:400;")
        meta.addWidget(self.separator)

        self.time = QLabel("")
        self.time.setTextFormat(Qt.TextFormat.PlainText)
        self.time.setFont(control_font(12))
        theme.style_widget(self.time, "color:@muted; font-size:12px; font-weight:400;")
        meta.addWidget(self.time)
        meta.addStretch(1)
        layout.addWidget(self.meta)

        # The card itself owns the click; labels must not swallow it.
        for child in (self.title, self.project, self.separator, self.time, self.meta):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def show_for(self, title: str, meta: str, project: str, anchor: QRect,
                 preview: str = "", *, max_width: int | None = None) -> None:
        """填内容、按锚点摆好再显示。`anchor` 是锚点在**父控件坐标**里的矩形。"""
        del preview
        clean_title = " ".join(_strip_inline_code_ticks(title).split())
        clean_project = " ".join(project.split())
        clean_time = " ".join(meta.split())
        self.title.setText(clean_title)
        self.title.setAccessibleName(clean_title)
        self.project.setText(clean_project)
        self.project.setAccessibleName(clean_project)
        self.time.setText(clean_time)
        self.time.setAccessibleName(clean_time)
        # Polish fonts before measuring: stylesheet/inherited fonts can otherwise
        # reserve several lines that disappear after the card is shown.
        refresh_popup_fonts(self)
        self._fit(clean_title, clean_project, clean_time, max_width=max_width)
        self._place(anchor)
        self.raise_()
        self.show()

    def enterEvent(self, event):
        super().enterEvent(event)
        self.entered.emit()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.left.emit()

    def mousePressEvent(self, event):
        # QWidget ignores mouse presses by default. Accepting the press is what
        # makes the matching release land on the card instead of the window
        # underneath, so the whole card behaves as one click target.
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.activated.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _fit(self, title: str, project: str = "", time_text: str = "",
             *, max_width: int | None = None) -> None:
        """Keep a fixed card width (clamped to the reading gutter when provided) and fit visible lines."""
        proj_metrics = QFontMetrics(self.project.font())
        time_metrics = QFontMetrics(self.time.font())
        sep_metrics = QFontMetrics(self.separator.font())

        has_project = bool(project)
        has_time = bool(time_text)
        has_meta = has_project or has_time
        self.project.setVisible(has_project)
        self.separator.setVisible(has_project and has_time)
        self.time.setVisible(has_time)
        self.meta.setVisible(has_meta)

        sep_w = sep_metrics.horizontalAdvance("·") + 10 if (has_project and has_time) else 0
        time_w = time_metrics.horizontalAdvance(time_text) if has_time else 0

        content_width = ui_px(CARD_MAX_TITLE_W)
        if max_width is not None:
            max_content = max(1, int(max_width) - POPUP_MARGIN * 2 - CARD_PAD_X * 2)
            content_width = min(content_width, max_content)
        title_height = self._fit_text(self.title, title, content_width)

        if has_project:
            project_max = max(1, content_width - sep_w - time_w)
            elided_project = proj_metrics.elidedText(project, Qt.TextElideMode.ElideRight, project_max)
            self.project.setText(elided_project)
            self.project.setMaximumWidth(project_max)
        else:
            self.project.setMaximumWidth(content_width)

        if has_meta:
            meta_height = max(
                _shaped_height(self.project, self.project.text(), project_max) if has_project else 0,
                _shaped_height(self.time, time_text, max(1, time_w + 2)) if has_time else 0,
                _shaped_height(self.separator, "·", max(1, sep_w + 2)) if (has_project and has_time) else 0,
            )
            self.meta.setFixedHeight(meta_height)
            meta_block = CARD_ROW_GAP + meta_height
        else:
            self.meta.setFixedHeight(0)
            meta_block = 0

        self.setFixedSize(POPUP_MARGIN * 2 + CARD_PAD_X * 2 + content_width,
                          POPUP_MARGIN * 2 + CARD_PAD_Y * 2 + title_height + meta_block)

    @staticmethod
    def _fit_text(label: QLabel, text: str, width: int) -> int:
        from codepulse.desktop.theme.desktop_tooltip import wrap_clamped_lines
        clean = " ".join(text.split())
        rows, _ = wrap_clamped_lines(clean, label.font(), width, max_lines=2)
        display = "\n".join(rows)
        label.setText(display)
        label.setFixedWidth(width)
        # QLabel's heightForWidth can retain the previous fixed height when
        # reusing a card, and Latin primary fontMetrics().lineSpacing() is shorter
        # than CJK fallback lines (Noto Sans SC). Measure shaped lines directly so
        # neither short previews leave stale height nor CJK lines clip vertically.
        height = _shaped_height(label, display, width)
        label.setFixedHeight(height)
        return height

    def _place(self, anchor: QRect) -> None:
        # 顶对齐锚点行：卡片和它标注的那一行从同一条上边线开始，视线不用来回找。
        # gap 按卡面到锚点的缝给（与 tooltip 的 TIP_GAP 同源），减掉窗口自带的
        # POPUP_MARGIN 透明投影环，否则卡面会被环推远一圈。
        position = anchored_position(self.size(), anchor, "right", gap=CARD_GAP - POPUP_MARGIN,
                                     bounds=self.parentWidget().rect(), align="start")
        self.move(position)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(POPUP_MARGIN, POPUP_MARGIN, -POPUP_MARGIN, -POPUP_MARGIN)
            paint_popup_shadow(painter, surface, CARD_RADIUS)
            if theme.paint_animation_surface(self, painter, surface, CARD_RADIUS, backdrop=True):
                return
            theme.paint_surface(painter, surface, CARD_RADIUS, fill=theme.token_color("sheet"),
                                border=popup_card_border())


