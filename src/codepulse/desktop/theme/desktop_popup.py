"""Opaque menus and hover details using the shared semantic surface palette."""
from __future__ import annotations

from pathlib import Path

from codepulse.desktop import ASSETS
from math import ceil

from PySide6.QtCore import QByteArray, QEvent, QObject, QRect, QRectF, QSize, Qt, QTimer, QPointF, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette, QPen, QPixmap, QTextLayout, QTextOption
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import BODY_SIZE, LIGHT_MUTED, SIDEBAR_TITLE_SIZE, apply_font_weight, control_font, ui_px, ui_scale, remember_font


# 窗口边缘到卡片的透明环 = 投影的可用宽度。参考稿（2026-11-21）的浮层边缘是
# 一圈**轻而短**的灰晕（约 8~12px、贴卡处 5~8% 黑）加一道浅灰描边——8px 的环画
# 不开这套衰减，16px 又会让影子重成一坨泛光（用户两轮反馈后标定到 12px）。
# 布局内边距、卡面对齐的定位数学都从本常量推导，改这里即全线生效；个别按
# 窗口边定位的调用点见各自的 POPUP_MARGIN 补偿注释。
POPUP_MARGIN = 12
POPUP_ROW_HEIGHT = 30
POPUP_MAX_WIDTH = 320
# 投影相对卡片向下的坠量：层次感主要来自"影子整体往下沉"——上缘短、下缘长，
# 卡片才像被托在半空而不是贴在纸面（参考稿的底边晕比顶边略长一截）。
SHADOW_DROP = 3


def paint_popup_shadow(painter, surface, radius, *, ring=POPUP_MARGIN, peak=26):
    """在卡片四周的透明环里画柔和投影；卡片本体由调用方接着画。

    `surface` 是卡片矩形，`ring` 是窗口边缘到卡片的透明环宽度。做法是沿环宽
    画一圈圈 1px 的同心圆角矩形，每层的透明度让**累计**覆盖度沿外向内按平方
    曲线上升（逐层做差，telescoping）——肉眼看是一条平滑衰减的模糊影子，
    而不是一圈圈色带。贴卡处的累计不透明度约 peak×0.84（ring=12）≈ 22/255，
    对齐参考稿那圈"看得见但不压内容"的轻晕（2026-11-21 用户标定）。

    `WhitePopup` / `HoverCard` / `RoundedMenu`（desktop_menu）三处共用这一套，
    新浮层不要再自己写阴影循环：各处影子深浅不一，同一个界面读起来就不是
    同一个高度。

    动态壁纸模式下浮层每帧都在重绘，同心圆环只跟尺寸/圆角有关——按
    `cached_overlay_pixmap` 渲一次成位图，之后每次只是贴图。
    """
    from codepulse.desktop.theme.desktop_ui import cached_overlay_pixmap, paint_device_ratio
    dpr = paint_device_ratio(painter)
    pad = ring - 1
    card = QRectF(pad, pad - SHADOW_DROP, surface.width(), surface.height())
    image = cached_overlay_pixmap(
        ('popupShadow', round(radius), ring, peak, round(dpr, 3)),
        card.size() + QSize(2 * pad, 2 * pad), dpr,
        lambda p: _popup_shadow_layers(p, card, radius, ring, peak))
    painter.drawImage(QPointF(surface.left() - pad, surface.top() - pad + SHADOW_DROP), image)


def _popup_shadow_layers(painter, card, radius, ring, peak):
    previous = 0
    painter.setPen(Qt.PenStyle.NoPen)
    for spread in range(ring - 1, 0, -1):
        edge = (ring - spread) / ring
        current = round(peak * edge * edge)
        painter.setBrush(QColor(0, 0, 0, max(0, current - previous)))
        painter.drawRoundedRect(card.adjusted(-spread, -spread + SHADOW_DROP, spread, spread + SHADOW_DROP),
                                radius + spread, radius + spread)
        previous = current
# 弹层被"点触发器"那一下收起后，触发器上那道一次性闸门的存活时间（毫秒）。
# 只用来兜住 Qt 的重放（实测比收起晚不止一轮事件循环），远短于用户再点一次
# 的正常间隔，不会让人"点了没反应"。
REPLAY_GUARD_MS = 250
POPUP_INK = "#202124"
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
QScrollBar:vertical {{ background: transparent; width: 8px; }}
QScrollBar::handle:vertical {{ background: #c4c9ce; border-radius: 3px; min-height: 25px; }}
QScrollBar::handle:vertical:hover {{ background: {POPUP_MUTED}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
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
 border-radius: 9px; padding: 5px; selection-background-color: {POPUP_HOVER};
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


def _bold(size: int) -> QFont:
    font = control_font(size)
    apply_font_weight(font, 700)
    return font


def popup_font(size: int, weight: int = 400, *, scaled=True) -> QFont:
    """Use the interface face for menu text, including custom-painted rows."""
    font = control_font(size, scaled=scaled)
    apply_font_weight(font, weight)
    return font


def refresh_popup_fonts(root):
    """Restore outline rendering after Qt's font stylesheet has been polished."""
    from codepulse.desktop.theme.desktop_ui import MONO_STACK

    root.ensurePolished()
    for widget in (root, *root.findChildren(QWidget)):
        current = widget.font()
        font = popup_font(current.pixelSize() if current.pixelSize() > 0 else 14,
                          int(current.weight()), scaled=False)
        font.setItalic(current.italic())
        if current.fixedPitch() or any(name in MONO_STACK for name in current.families()):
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
        QApplication.sendEvent(trigger, QEvent(QEvent.Type.Leave))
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


class WhitePopup(QWidget):
    """Opaque themed menu with a small neutral shadow inside its own bounds."""
    corner_radius = 9
    # 谁点开的这个弹层：按下落在它身上时，用来判断"这一下其实点在触发器上"。
    # 子类在构造里显式登记——`parentWidget()` 不一定就是触发器（顶栏菜单挂在窗口上）。
    trigger = None

    def __init__(self, owner, flags=Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint):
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
                if minimum != maximum or minimum <= 0:
                    continue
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
        if self.isVisible() and self.screen() is not None:
            bounds = self.screen().availableGeometry()
            self.move(max(bounds.left(), min(self.x(), bounds.right() + 1 - self.width())),
                      max(bounds.top(), min(self.y(), bounds.bottom() + 1 - self.height())))
        return True

    def showEvent(self, event):
        # 重放开关是**一次性**的：每次弹出都从"允许重放"起算。同一个弹层对象被
        # 复用（不重建）时，上一次点触发器留下的开关不能带到下一次。
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay, False)
        self._dismissed_by_mouse = False
        super().showEvent(event)
        self._refresh_fonts()

    def hideEvent(self, event):
        """收起时把触发器拉回静止态（设计说明见 `settle_popup_trigger`）。

        这里是所有玻璃弹层的唯一收起咽喉：不管弹层是"自己吃掉外面的按下"关的
        （WA_NoMouseReplay 生效时触发器那一次点击什么都收不到）、被 `PopupToggle`
        关的、Esc 关的、还是点了菜单动作项关的，都会走到这里。`_dismissed_by_mouse`
        只在"有鼠标按下进过这个弹层"时为真——用它区分 Esc 的键盘收起，键盘流程
        不清焦点。
        """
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
        # 先排除"点在弹层自己身上"：那是菜单行，不是触发器。不加这条的话，菜单行
        # 恰好压在触发器上方时也会上闸门，紧跟着的那次点击就被白白吞掉。
        if self.rect().contains(event.position().toPoint()):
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
    """弹层统一描边色：所有浮层的卡面轮廓都取这里。

    卡面与投影之间有个分界，整张卡的轮廓才浮出来——不然像「添加」菜单有
    一道、旁边的子面板没有，同一层浮层两种轮廓（2026-11-20 用户要求铺开到
    全部弹窗）。深色档白 ~10%；浅色档原是黑 ~10%，压在白卡上读成 #e6e6e6，
    用户反馈「没有边缘没有颜色」（白底弹窗整个糊进白背景），加深到 ~18%，
    与参考稿的浅灰描边对齐。个别弹层想换颜色或去掉，覆写 `_card_border` 即可。
    """
    return QColor(255, 255, 255, 26) if theme.is_dark() else QColor(13, 13, 16, 45)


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
        theme.style_widget(container, "QFrame { background: @sheet; border: none; border-radius: 6px; }", light=False)


# ── 悬停信息卡 ────────────────────────────────────────────────
#
# 白色信息卡，固定在锚点旁边。和 `WhitePopup` 的关键区别：
#
# * 它是**子控件**，画在窗口自己的 backing store 里，不是独立顶层窗口——没有焦点 /
#   激活 / 层级问题，也不会被 Windows 的 popup 语义当成菜单抢走点击；
# * 卡片本身可点击：悬停先看摘要，点一下直接打开对应会话并跟到最新消息。列表和
#   卡片之间留出的那条窄走廊由 SidebarNavigation 用短定时器兜住，避免鼠标刚离开
#   列表、还没进卡片时就被收起；
# * 尺寸是**算出来的**（宽度有上限、标题最多两行），不是让内容撑开——用户明确要求
#   "不要这么长"：把整条项目路径铺开会把卡片撑到四百多像素。

CARD_MAX_TITLE_W = 280
CARD_PAD_X = 12
CARD_PAD_Y = 10
CARD_ROW_GAP = 6
CARD_TITLE_MIN_W = 160
# 卡片与锚点（会话行）之间的缝。跟原生提示的 `TIP_GAP` 同源：两处都是"贴着锚点
# 留一口气"，数值一致才不会看起来是两套东西。
CARD_GAP = 10

HOVER_CARD_STYLE = f"""
QWidget {{ background: transparent; color: {POPUP_INK}; font-family: {UI_FONT_STACK_CSS}; }}
QLabel {{ border: none; background: transparent; }}
"""

_GLYPH_CACHE = {}


def glyph_pixmap(name: str, colour: str, size: int = 14, dpr: float = 1.0) -> QPixmap:
    """把 assets 下的字形按指定颜色渲染成位图。

    和 `desktop_glass.permission_icon()` 是同一套做法（SVG 里 `currentColor` 占位），
    但没有复用它——`desktop_glass` 反过来 import 本模块，顶层互相 import 会成环。
    """
    ratio = max(1.0, float(dpr))
    key = (name, colour, size, ratio)
    cached = _GLYPH_CACHE.get(key)
    if cached is not None:
        return cached
    source = ASSETS / f"{name}.svg"
    svg = source.read_text(encoding="utf-8").replace("currentColor", colour)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(0, 0, size, size))
    _GLYPH_CACHE[key] = pixmap
    return pixmap


class HoverCard(QWidget):
    """一张固定在锚点旁边的白色信息卡；位置由锚点几何算出，不跟光标。"""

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
        # 和它所描述的那一行同字号（`SIDEBAR_TITLE_SIZE`）：行里的标题和卡片上的
        # 标题是同一段文字，差一档字号鼠标一移上去就露馅。层次靠字重区分。
        self.title.setFont(_bold(SIDEBAR_TITLE_SIZE))
        # Local size declarations survive the window's QWidget font rule.
        # setFont() alone is overridden when Qt repolishes a cached card.
        theme.style_widget(self.title, f"color:@ink; font-size:{SIDEBAR_TITLE_SIZE}px; font-weight:700;")
        layout.addWidget(self.title)
        self.meta = QWidget()
        meta = QHBoxLayout(self.meta)
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(5)
        self.device = QLabel()
        meta.addWidget(self.device)
        self.time = QLabel("")
        self.time.setFont(control_font(12))
        theme.style_widget(self.time, "color:@muted; font-size:12px;")
        meta.addWidget(self.time)

        self.preview = QLabel("")
        self.preview.setWordWrap(True)
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.setFont(control_font(13))
        theme.style_widget(self.preview, "color:@activity_ink; font-size:13px;")
        self.preview.setVisible(False)
        layout.addWidget(self.preview)

        row = QHBoxLayout()
        row.setSpacing(7)
        self.folder = QLabel()
        row.addWidget(self.folder)
        self.project = QLabel("")
        self.project.setTextFormat(Qt.TextFormat.PlainText)
        self.project.setFont(control_font(13))
        theme.style_widget(self.project, "color:@ink; font-size:13px; font-weight:500;")
        row.addWidget(self.project)
        row.addStretch(1)
        row.addWidget(self.meta)
        layout.addLayout(row)

        # The card itself owns the click; labels must not swallow it.
        for label in (self.title, self.time, self.device, self.preview,
                      self.project, self.folder):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def show_for(self, title: str, meta: str, project: str, anchor: QRect,
                 preview: str = "") -> None:
        """填内容、按锚点摆好再显示。`anchor` 是锚点在**父控件坐标**里的矩形。"""
        self.title.setText(title)
        self.title.setAccessibleName(title)
        self.time.setText(meta)
        self.project.setText(project)
        self.project.setAccessibleName(project)
        self._refresh_theme_palette()
        self.preview.setText(preview or "")
        self.preview.setAccessibleName(preview or "")
        self.preview.setVisible(bool(preview))
        # Polish fonts before measuring: stylesheet/inherited fonts can otherwise
        # reserve several lines that disappear after the card is shown.
        refresh_popup_fonts(self)
        self._fit(title, preview)
        self._place(anchor)
        self.raise_()
        self.show()

    def _refresh_theme_palette(self):
        dpr = self.devicePixelRatioF()
        self.device.setPixmap(glyph_pixmap("card-monitor", theme.token("muted"), 14, dpr))
        self.folder.setPixmap(glyph_pixmap("card-folder", theme.token("muted"), 15, dpr))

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

    def _fit(self, title: str, preview: str | None = None) -> None:
        """Bound the card width and measure just the visible lines, without stretch."""
        natural = QFontMetrics(self.title.font()).horizontalAdvance(title)
        content_width = max(ui_px(CARD_TITLE_MIN_W), min(natural, ui_px(CARD_MAX_TITLE_W)))
        title_height = self._fit_text(self.title, title, content_width)

        meta_width = self.meta.sizeHint().width()
        project_width = max(1, content_width - self.folder.sizeHint().width() - 14 - meta_width)
        project = self.project.text()
        self.project.setText(self.project.fontMetrics().elidedText(project, Qt.TextElideMode.ElideRight, project_width))
        self.project.setMaximumWidth(project_width)
        if preview is None:
            preview = self.preview.text()
        preview_block = 0
        if preview:
            preview_height = self._fit_text(self.preview, preview, content_width)
            preview_block = CARD_ROW_GAP + preview_height

        row_height = max(self.folder.sizeHint().height(),
                         self.project.sizeHint().height(),
                         self.project.fontMetrics().height(), self.meta.sizeHint().height())
        self.setFixedSize(POPUP_MARGIN * 2 + CARD_PAD_X * 2 + content_width,
                          POPUP_MARGIN * 2 + CARD_PAD_Y * 2 + title_height
                          + preview_block + CARD_ROW_GAP + row_height)

    @staticmethod
    def _fit_text(label: QLabel, text: str, width: int) -> int:
        text = " ".join(text.split())
        shaped = QTextLayout(text, label.font())
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        shaped.setTextOption(option)
        shaped.beginLayout()
        lines = []
        for _ in range(3):
            line = shaped.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            lines.append(line)
        shaped.endLayout()
        if len(lines) > 2:
            last = lines[1]
            start, end = last.textStart(), last.textStart() + last.textLength()
            # Qt positions count UTF-16 units, including two units for emoji.
            encoded = text.encode("utf-16-le")
            prefix = encoded[:start*2].decode("utf-16-le")
            tail = encoded[start*2:end*2].decode("utf-16-le")
            tail = label.fontMetrics().elidedText(tail.rstrip() + "…", Qt.TextElideMode.ElideRight, width)
            text = prefix.rstrip() + "\n" + tail
        label.setText(text)
        label.setFixedWidth(width)
        # QLabel's heightForWidth can retain the previous fixed height when
        # reusing a card. Measure shaped lines so a short preview shrinks again.
        height = max(label.fontMetrics().height(), ceil(sum(line.height() for line in lines[:2])))
        height = min(height, label.fontMetrics().lineSpacing() * 2 + 2)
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
            paint_popup_shadow(painter, surface, 9)
            if theme.paint_animation_surface(self, painter, surface, 9, backdrop=True):
                return
            theme.paint_surface(painter, surface, 9, fill=theme.token_color("sheet"),
                                border=popup_card_border())


