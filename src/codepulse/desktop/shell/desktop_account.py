"""侧栏底部的账号入口与它的账号菜单。

参考实现（用户给的截图）把原来那行「设置」换成一枚账号胶囊：圆形头像 + 号码。
点它弹出账号面板，面板里才有「个人资料 / 设置 / 退出登录」。

**未登录也是一等身份**：胶囊显示「未登录」，面板里则是「登录 / 设置」。登录不是进客户端的门槛，只是把这些数据归到某个手机号名下。

两条设计约定：

* 胶囊与面板都用**语义色板**，深浅两档自动跟随；不要写死灰色，否则浅色档
  的侧栏上会出现一块比输入框更重的灰。
* 面板是 `WhitePopup` 子类，收起时的悬停/焦点归位由基类统一处理
  （见 `desktop_popup.settle_popup_trigger`），这里不重复实现。
"""

from __future__ import annotations


from codepulse.desktop import ASSETS

from PySide6.QtCore import (
    QEvent, QEasingCurve, QParallelAnimationGroup, QPoint, QPointF,
    QPropertyAnimation, QRect, QRectF, Qt,
)
from PySide6.QtGui import QFontMetricsF, QPainter
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel,
    QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse import __version__
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.settings import desktop_profile_page as profile_page
from codepulse.account import AccountStore, AuthAccount
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, WhitePopup, popup_open
from codepulse.desktop.theme.desktop_tooltip import window_bounds
from codepulse.desktop.theme.desktop_typography import draw_text_centred, set_ui_height, set_ui_size, ui_px
from codepulse.desktop.theme.desktop_ui import KeyboardFocusMixin, elide, ui_font
from codepulse.desktop.settings.desktop_avatar import paint_avatar
from codepulse.desktop.workspace.desktop_workspace import ICONS, paint_icon
from codepulse.glass.dialog import GlassDialog
from codepulse.glass.surface import window_corner_radius, window_surface_path

# 账号相关的字形都在这里注册，避免污染 desktop_workspace 的主图标表；四个来源
# 共用同一套 24×24 描边风格，和侧栏其它图标摆一起不会显得两种笔画。
# 「设置」直接用侧栏原来那枚齿轮（settings-general.svg），换成自绘的圆点+辐条
# 画出来是一颗太阳，和侧栏其它入口不是同一套线条。
_GEAR = (ASSETS / "settings-general.svg").read_text(
    encoding="utf-8").split("\n")[1]
ICONS.update({
    "account_mark": '<rect x="3" y="4" width="7.6" height="6.2" rx="1.8"/>'
                    '<rect x="14.4" y="4" width="6.6" height="6.2" rx="1.8"/>'
                    '<rect x="3" y="14.4" width="6.6" height="5.6" rx="1.8"/>'
                    '<circle cx="17.6" cy="17.2" r="2.9"/>',
    "account_person": '<circle cx="12" cy="8.2" r="3.5"/>'
                      '<path d="M5.4 20v-1.2a6.2 6.2 0 0 1 6.2-6.2h.8a6.2 6.2 0 0 1 6.2 6.2V20"/>',
    "account_gear": _GEAR,
    "account_help": '<circle cx="12" cy="12" r="8.6"/>'
                    '<path d="M9.7 9.6a2.4 2.4 0 1 1 3.3 2.2c-.6.3-.9.8-.9 1.4v.4"/>'
                    '<circle cx="12" cy="16.6" r=".75"/>',
    "account_logout": '<path d="M13.6 4.4H6.4a2 2 0 0 0-2 2v11.2a2 2 0 0 0 2 2h7.2"/>'
                      '<path d="m16.6 8.2 3.8 3.8-3.8 3.8M9.4 12h10.4"/>',
    # 「登录」用的就是「退出登录」那枚箭头，只是方向朝里：进门 = 进到账号里。
    "account_login": '<path d="M10.4 4.4h7.2a2 2 0 0 1 2 2v11.2a2 2 0 0 1-2 2h-7.2"/>'
                     '<path d="m9.4 8.2-3.8 3.8 3.8 3.8M14.6 12H4.2"/>',
    # 「切换账号」：两个方向的箭头，语义就是「在同一个人/不同企业之间换身份」。
    "account_switch": '<path d="M4.6 8.4h12.2l-2.6-2.6M19.4 15.6H7.2l2.6 2.6"/>',
    "account_qr": '<rect x="3.4" y="3.4" width="6" height="6" rx="1.6"/>'
                  '<rect x="14.6" y="3.4" width="6" height="6" rx="1.6"/>'
                  '<rect x="3.4" y="14.6" width="6" height="6" rx="1.6"/>'
                  '<path d="M14.6 14.6h2.4v2.4h-2.4zM19.6 14.6h1v6h-3M14.6 19.6v1h2"/>',
})

# 账号入口对齐参考侧栏尺寸（适度压缩高度并保留胶囊内留白）。
CHIP_HEIGHT = 37
CHIP_AVATAR = 26
# 面板头部头像与侧栏入口保持同尺寸。
AVATAR_SIZE = CHIP_AVATAR
# 卡片下缘贴齐账号栏上缘（与 AccountFooter 上边距 FOOTER_PAD = 8 对齐）。
MENU_GAP = 8
# 滑入动画参数。淡入必须走**内容重绘**（QGraphicsOpacityEffect），不能动
# `windowOpacity`：Windows 上 Qt 6 对带半透明背景的 Popup 顶窗不把窗口级
# 透明度逐帧提交给合成器——属性值在跑，上屏的像素第一帧之后就是全亮，
# 200ms 的淡入实测只剩一帧，观感是硬切。
MENU_REVEAL_MS = 200
MENU_REVEAL_DISTANCE = 12


def _avatar_fill():
    """头像圆的底色：浅色档是纯白（截图里就是这样）；深色档要**提亮**一档——
    直接用 `field` 会和胶囊底几乎同色，圆圈整个消失。"""
    color = theme.token_color("sheet")
    return color.lighter(126) if theme.is_dark() else color


def _avatar_ink():
    return theme.token("muted" if theme.is_dark() else "ink_soft")


class _Rule(QWidget):
    """1px 分隔线。

    不用 `QFrame` + 样式表：弹层自己的 QSS 已经把 `QWidget` 背景设成透明，
    1px 的 QFrame 在这个上下文里不出线（实测整条消失）。自绘一行像素最稳。

    `token` 缺省沿用弹层那套（深色 `border_strong`、浅色 `border`）。
    """

    def __init__(self, parent=None, *, token="", hairline=False):
        super().__init__(parent)
        self._token = token
        self._hairline = hairline
        self.setFixedHeight(1)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event):
        # 深色档的 `border` 压在弹层纸面 `sheet` 上太淡（2026-11-20 卡面压深后
        # 差 10 个灰阶，此前几乎同色）；分隔线用 `border_strong` 才看得出来。
        token = self._token or ("border_strong" if theme.is_dark() else "border")
        with QPainter(self) as painter:
            if self._hairline:
                # 侧栏边界只画一个物理像素，150%/200% 缩放时也不变粗。
                painter.setOpacity(.8)
                painter.setPen(theme.border_pen(token))
                # 向内对齐半个物理像素，避免分数缩放下描边落到控件裁切范围外。
                edge = .5 / self.devicePixelRatioF()
                painter.drawLine(QPointF(0, edge), QPointF(self.width(), edge))
            else:
                painter.fillRect(self.rect(), theme.token_color(token))


class AccountFooter(QWidget):
    """固定在侧栏底部的账号栏，与列表共用平铺底色。

    表面与列表共用 `sidebar` 底色，不画硬分隔线（列表底端靠滚动视口自带的
    渐隐带平滑融入底部栏）；栏的锚定见 `NavigationSidebar._place_account_footer`，
    悬停反馈由账号胶囊自绘。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('accountFooter')

    def paintEvent(self, event):
        with QPainter(self) as painter:
            if getattr(self.window(), "_wallpaper_effects_active", False):
                from codepulse.glass.surface import paint_panel_surface
                paint_panel_surface(self, painter, "sidebar", divider=False)
                return
            painter.setRenderHint(QPainter.RenderHint.Antialiasing,
                                  bool(window_corner_radius(self)))
            # 表面沿窗口外形铺：左下角是窗口圆角，矩形填充会把它盖成直角。
            painter.fillPath(window_surface_path(self), theme.token_color("sidebar"))


class AccountChip(QPushButton):
    """侧栏底部那枚账号胶囊：浅底 + 圆形头像 + 昵称/号码。"""

    def __init__(self, account: AuthAccount | None = None, parent=None):
        super().__init__(parent)
        self._account = account
        self.popup = None
        self._hover_suppressed = False
        self._hovered = False
        self._login_pending = False
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # 设计值走 set_ui_height 登记：只 setFixedHeight(ui_px(...)) 的话，
        # polish 时的 fit_control 会把渲染值再当设计值缩一档（见 desktop_scaling）。
        set_ui_height(self, CHIP_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setProperty("accountChip", True)
        self.setAccessibleName("个人资料")
        self.set_state(account)

    # ── 状态 ────────────────────────────────────────────────────────────
    def set_state(self, account: AuthAccount | None):
        self._account = account
        # 不挂 tooltip：胶囊上本来就印着昵称，悬停再冒一条"昵称 · 邮箱"的
        # 气泡是纯噪音（账号菜单开着时它也会弹出来挡视线）。
        self.update()

    @property
    def label(self) -> str:
        return self._account.display_name if self._account is not None else ("正在登录…" if self._login_pending else "未登录")

    def set_login_pending(self, pending):
        self._login_pending = bool(pending)
        self.set_state(self._account)

    def suppress_hover_until_leave(self):
        self._hover_suppressed = True
        self.update()

    def leaveEvent(self, event):
        self._hovered = False
        self._hover_suppressed = False
        super().leaveEvent(event)
        self.update()

    def enterEvent(self, event):
        # 只记状态，**不**清 `_hover_suppressed`：关闭菜单时 Qt 会补一个合成
        # Enter（指针其实一直没离开），在那里解锁的话点「开→关」后底圈会一直亮着。
        # 和 `HoverSuppressionMixin` 同一条口径。
        self._hovered = True
        super().enterEvent(event)
        self.update()

    # ── 绘制 ────────────────────────────────────────────────────────────
    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # 只在鼠标悬停时铺底色，菜单打开与键盘焦点都不锁定背景。
            active = not self._hover_suppressed and (self._hovered or self.underMouse())
            painter.setPen(Qt.PenStyle.NoPen)
            if active:
                painter.setBrush(theme.token_color("account_card"))
                radius = ui_px(8)
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 0.0),
                                        radius, radius)

            size = ui_px(CHIP_AVATAR)
            left = ui_px(8)
            top = (self.height() - size) / 2
            painter.setBrush(theme.token_color("account_avatar"))
            painter.drawEllipse(QRectF(left, top, size, size))
            icon = ui_px(18)
            if not paint_avatar(painter, QRectF(left, top, size, size),
                                self._account.avatar_url if self._account is not None else ""):
                paint_icon(painter, "account_mark" if self._account is not None else "account_person",
                           theme.token("account_avatar_ink"),
                           QRectF(left + (size - icon) / 2, top + (size - icon) / 2, icon, icon))

            font = ui_font(13, 700)
            painter.setFont(font)
            painter.setPen(theme.token_color("ink"))
            text_left = left + size + ui_px(10)
            width = self.width() - text_left - ui_px(10)
            draw_text_centred(painter, QRectF(text_left, 0, width, self.height()),
                              elide(self.label, font, width))


class SettingsButton(KeyboardFocusMixin, QPushButton):
    """侧栏底部的设置入口：位于账号胶囊最右侧的齿轮图标按钮。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hovered = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        set_ui_size(self, CHIP_HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setObjectName("settingsButton")
        self.setToolTip("设置")
        self.setAccessibleName("设置")

    def enterEvent(self, event):
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            checked = self.isChecked()
            hovered = self._hovered or self.underMouse() or self.paints_keyboard_focus()
            if checked or hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                token = "session_selected" if checked else "account_card"
                painter.setBrush(theme.token_color(token))
                box = ui_px(28)
                box_rect = QRectF((self.width() - box) / 2, (self.height() - box) / 2, box, box)
                radius = ui_px(7)
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, box_rect, 0.0),
                                        radius, radius)
            icon = ui_px(18)
            ink = "ink" if (checked or hovered or self.isDown()) else "ink_soft"
            paint_icon(painter, "account_gear", theme.token(ink),
                       QRectF((self.width() - icon) / 2, (self.height() - icon) / 2, icon, icon))


class _Avatar(QWidget):
    """面板/资料页里那枚圆形头像（与胶囊同款字形）。"""

    def __init__(self, size=AVATAR_SIZE, parent=None, *, kind="account_mark", value=""):
        super().__init__(parent)
        self.kind = kind
        self.value = value
        self.setFixedSize(ui_px(size), ui_px(size))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_avatar_fill())
            painter.drawEllipse(QRectF(self.rect()))
            if paint_avatar(painter, self.rect(), self.value):
                return
            icon = self.width() * .52
            offset = (self.width() - icon) / 2
            paint_icon(painter, self.kind, _avatar_ink(), QRectF(offset, offset, icon, icon))


class AccountRow(QPushButton):
    """账号面板里的一行：图标 + 标题 +（可选）行尾快捷键。"""

    HEIGHT = 34
    _hovered = False

    def __init__(self, title, kind, *, trailing="", parent=None):
        super().__init__(title, parent)
        self.kind = kind
        self.trailing = trailing
        self.popup = parent
        set_ui_height(self, self.HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def enterEvent(self, event):
        # 与 `HoverSuppressionMixin` 同一条口径：`underMouse()` 变化不会自己
        # 换来重绘，悬停底色必须由事件写状态再主动 update。
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if self._hovered or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(area, 8, 8)
            icon = ui_px(18)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            paint_icon(painter, self.kind, theme.token("ink_soft"),
                       QRectF(ui_px(9), (self.height() - icon) / 2, icon, icon))
            font = ui_font(14, 400)
            painter.setFont(font)
            painter.setPen(theme.token_color("ink"))
            text_left = ui_px(9) + icon + ui_px(11)
            width = self.width() - text_left - ui_px(12 + (52 if self.trailing else 0))
            draw_text_centred(painter, QRectF(text_left, 0, width, self.height()),
                              elide(self.text(), font, width))
            if self.trailing:
                self._paint_trailing(painter)

    def _paint_trailing(self, painter):
        font = ui_font(11, 400)
        painter.setFont(font)
        text_width = QFontMetricsF(font).horizontalAdvance(self.trailing)
        height = ui_px(20)
        width = text_width + ui_px(14)
        right = self.width() - ui_px(8)
        rect = QRectF(right - width, (self.height() - height) / 2, width, height)
        theme.paint_surface(painter, rect, 6, fill=theme.token_color("field"))
        painter.setPen(theme.token_color("muted"))
        draw_text_centred(painter, rect, self.trailing,
                          Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)


class AccountPopup(WhitePopup):
    """账号面板：头部身份卡 + 动作列表（未登录时是登录 + 设置）。"""

    corner_radius = 14
    WIDTH = 300

    def __init__(self, chip, account, store, window):
        super().__init__(chip, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self._placing = False
        self._reveal = QParallelAnimationGroup(self)
        self._slide = QPropertyAnimation(self, b"pos")
        self._fade = QPropertyAnimation(self)
        self._fade.setPropertyName(b"opacity")
        for animation in (self._slide, self._fade):
            animation.setDuration(MENU_REVEAL_MS)
            animation.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._reveal.addAnimation(animation)
        # 动画结束（含中途被叫停）一律摘掉效果器，静止态回到直接绘制。
        self._reveal.finished.connect(self._end_fade)
        self.chip = chip
        self.account = account
        self.store = store
        self.window_ref = window
        self._login = getattr(window, "_browser_login", None)
        self.setFixedWidth(ui_px(self.WIDTH))
        layout = QVBoxLayout(self)
        margin = POPUP_MARGIN + 6
        layout.setContentsMargins(margin, margin, margin, margin)
        layout.setSpacing(0)

        header = QFrame(self)
        header.setObjectName("accountHeader")
        theme.style_widget(header, "QFrame#accountHeader { background:@field; border-radius:12px;"
                                   " border:none; }")
        head = QHBoxLayout(header)
        head.setContentsMargins(12, 10, 12, 10)
        head.setSpacing(10)
        head.addWidget(_Avatar(kind="account_mark" if account is not None else "account_person",
                              value=account.avatar_url if account is not None else ""))
        identity = QVBoxLayout()
        identity.setSpacing(2)
        title = QLabel(account.display_name if account is not None else "未登录", header)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        theme.style_widget(title, "color:@ink; background:transparent; border:none; font-size:15px;"
                                  " font-weight:700;")
        subtle = (account.subtitle if account is not None else "无需登录也能使用")
        subtitle = QLabel(subtle, header)
        subtitle.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.subtitle = subtitle
        theme.style_widget(subtitle, "color:@muted; background:transparent; border:none; font-size:12px;")
        identity.addWidget(title)
        identity.addWidget(subtitle)
        head.addLayout(identity, 1)
        layout.addWidget(header)
        layout.addSpacing(6)
        self._rule(layout)
        layout.addSpacing(2)

        self.rows = {}
        if account is None:
            # 未登录：面板里只留「能做的事」。个人资料/退出登录此时无对象可指，
            # 所以整行不出现——宁可少一行，也不留一个点了没反应的死入口。
            self._add_row(layout, "登录", "account_login", self.login)
            self._add_row(layout, "设置", "account_gear", self.settings, trailing="Ctrl+,")
        else:
            self._add_row(layout, "个人资料", "account_person", self.profile)
            # 多身份（同一个人 + 企业）才出现这一行：只有一个身份时它点了没有对象。
            if self._switchable():
                self._add_row(layout, "切换账号", "account_switch", self.switch)
            self._add_row(layout, "设置", "account_gear", self.settings, trailing="Ctrl+,")
            self._rule(layout)
            self._add_row(layout, "退出登录", "account_logout", self.sign_out)
        self.adjustSize()
        if account is None and self._login is not None:
            self._login.changed.connect(self._sync_login)
            self._sync_login()
        chip.installEventFilter(self)
        chip.window().installEventFilter(self)

    def showEvent(self, event):
        # WhitePopup 在 showEvent 中落实字体和布局；按最终尺寸定位后才开始动画。
        super().showEvent(event)
        place_account_menu(self, self.chip)
        target = self.pos()
        bounds = _menu_bounds(self.chip)
        distance = ui_px(MENU_REVEAL_DISTANCE)
        if bounds is not None:
            distance = min(distance, max(0, bounds.bottom() + 1 - target.y() - self.height()))
        start = target + QPoint(0, distance)
        self.move(start)
        self._begin_fade()
        self._slide.setStartValue(start)
        self._slide.setEndValue(target)
        self._fade.setStartValue(0.)
        self._fade.setEndValue(1.)
        self._reveal.start()

    def _begin_fade(self):
        """淡入走内容重绘，不动 `windowOpacity`（原因见 MENU_REVEAL_MS 注释）。"""
        effect = QGraphicsOpacityEffect(self)
        effect.setOpacity(0.)
        self.setGraphicsEffect(effect)
        self._fade.setTargetObject(effect)

    def _end_fade(self):
        self._fade.setTargetObject(None)
        self.setGraphicsEffect(None)

    def hideEvent(self, event):
        self._reveal.stop()
        super().hideEvent(event)
        # Qt 点击外部只 hide，不一定 close；隐藏的旧面板也必须释放。
        if getattr(self.chip, "popup", None) is self:
            self.chip.popup = None
            self.chip.update()
        self.deleteLater()

    def refresh_typography(self):
        # 基类在同一档位+主题下是空操作；此时不要跟着重摆——`place_account_menu`
        # 会停掉正在跑的滑入/淡入（见 `_place_account_menu`），而构造期 StyleChange
        # 挂起的延迟刷新恰好落在 show 之后一拍，等于弹层刚出现就被硬切。
        if not super().refresh_typography():
            return
        if self.isVisible() and hasattr(self, "chip"):
            place_account_menu(self, self.chip)

    def eventFilter(self, watched, event):
        if self.isVisible() and not self._placing:
            if event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
                place_account_menu(self, self.chip)
            elif event.type() == QEvent.Type.Hide:
                self.close()
        return super().eventFilter(watched, event)

    def _sync_login(self):
        login = self._login
        active = login is not None and login.running
        self.rows["登录"].setEnabled(not active or login.state != "syncing")
        self.subtitle.setText(login.status_text if active else "无需登录也能使用")
        self.adjustSize()
        if self.isVisible():
            place_account_menu(self, self.chip)

    def _switchable(self) -> bool:
        store = self.store
        if store is None:
            return False
        try:
            return len(store.accounts()) > 1
        except Exception:
            return False

    # ── 结构 ────────────────────────────────────────────────────────────
    def _add_row(self, layout, title, kind, handler, *, trailing=""):
        row = AccountRow(title, kind, trailing=trailing, parent=self)
        row.clicked.connect(handler)
        layout.addWidget(row)
        self.rows[title] = row
        return row

    def _rule(self, layout):
        inset = QHBoxLayout()
        inset.setContentsMargins(9, 6, 9, 6)
        inset.addWidget(_Rule(self))
        layout.addLayout(inset)

    # ── 动作 ────────────────────────────────────────────────────────────
    def _close(self):
        self.close()

    def profile(self):
        """「个人资料」落到设置里那一页，不再另开一扇独立弹窗。

        身份、令牌与数据目录是设置的一部分（同一处「看账号」的入口也就不会
        分裂成两个观感不同的窗口）；页面已经把账号层缺失的情况画成「未登录」
        空状态，所以这里不需要再判断有没有 store。
        """
        self._close()
        opener = getattr(self.window_ref, "open_settings", None)
        if callable(opener):
            opener(profile_page.NAME)
        else:
            self._notify("当前无法打开设置，看不到个人资料")

    def switch(self):
        self._close()
        handler = getattr(self.window_ref, "switch_account", None)
        if callable(handler):
            open_switch(self.window_ref, self.store, self.account, handler)
        else:
            self._notify("当前没有账号层，无法切换账号")

    def settings(self):
        self._close()
        opener = getattr(self.window_ref, "open_settings", None)
        if callable(opener):
            opener()

    def help(self):
        self._close()
        open_help(self.window_ref, self.store)

    def login(self):
        self._close()
        handler = getattr(self.window_ref, "sign_in", None)
        if callable(handler):
            handler()
        else:
            self._notify("当前没有账号层，无法登录")

    def sign_out(self):
        self._close()
        handler = getattr(self.window_ref, "sign_out", None)
        if callable(handler):
            handler()
        else:
            self._notify("当前没有账号层，无法退出登录")

    def _notify(self, text):
        status = getattr(self.window_ref, "_set_status", None)
        if callable(status):
            status(text, timeout_ms=2600)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        # 弹层由 `WA_DeleteOnClose` 销毁，胶囊上那根引用必须一起松掉：留着的话
        # 下次点击会去 `close()` 一个已经析构的 C++ 对象（libshiboken 直接抛错）。
        if getattr(self.chip, "popup", None) is self:
            self.chip.popup = None
            self.chip.update()
        super().closeEvent(event)


def _menu_bounds(chip) -> QRect | None:
    """面板允许摆放的范围：**胶囊所在的那个窗口**，不是整块屏幕。

    面板是 `Qt::Popup` 顶层窗口，能画到主窗口外面去，所以边界必须显式夹住。
    这里不能拿屏幕可用区兜底：胶囊贴在侧栏左缘，「右缘对齐胶囊」算出来的 x
    天生是负的（面板比"胶囊右缘到窗口左缘"的距离宽），用屏幕兜底的话，只要
    主窗口不在屏幕最左边，这一夹就等于没夹——面板有一角落到窗口外，压在
    桌面或别的窗口上。

    取不到窗口（胶囊还没上屏幕）时才退回屏幕可用区。
    """
    bounds = window_bounds(chip)
    if bounds is not None and bounds.width() > 0 and bounds.height() > 0:
        return bounds
    screen = chip.screen() or QApplication.primaryScreen()
    return screen.availableGeometry() if screen is not None else None


def place_account_menu(popup: "AccountPopup", chip, *, bounds: QRect | None = None) -> None:
    """固定菜单宽度，卡片左缘对齐账号入口；上方优先，并按窗口夹取。

    定位发生在最终布局之后。打开期间侧栏/字体/窗口变化时停止旧动画，直接
    回到新锚点，避免旧终点把菜单拉歪。bounds 供边界回归测试注入。
    """
    if popup._placing:
        return
    popup._placing = True
    try:
        _place_account_menu(popup, chip, bounds=bounds)
    finally:
        popup._placing = False


def _place_account_menu(popup: "AccountPopup", chip, *, bounds: QRect | None) -> None:
    popup._reveal.stop()
    popup._end_fade()
    if bounds is None:
        bounds = _menu_bounds(chip)
    width = ui_px(popup.WIDTH)
    if bounds is not None:
        width = min(width, bounds.width())
    width = max(2 * POPUP_MARGIN + 1, width)
    if popup.width() != width:
        popup.setFixedWidth(width)
        layout = popup.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
        popup.adjustSize()

    anchor = QRect(chip.mapToGlobal(QPoint(0, 0)), chip.size())
    x = anchor.left() - POPUP_MARGIN
    y = anchor.top() - ui_px(MENU_GAP) + POPUP_MARGIN - popup.height()
    if bounds is not None:
        below = anchor.bottom() + 1 + ui_px(MENU_GAP) - POPUP_MARGIN
        if y < bounds.top() and below + popup.height() <= bounds.bottom() + 1:
            y = below
        # 按**卡面**（扣掉透明投影环 POPUP_MARGIN）水平夹取：胶囊离窗口左缘仅 8px，
        # 小于 16px 环宽——按外框夹取会把卡面往右推 8px，导致卡面左缘与胶囊错位。
        min_x = bounds.left() - POPUP_MARGIN
        max_x = max(min_x, bounds.right() + 1 - popup.width() + POPUP_MARGIN)
        x = max(min_x, min(x, max_x))
        y = max(bounds.top(), min(y, bounds.bottom() + 1 - popup.height()))
    popup.move(x, y)


def open_account_menu(chip: AccountChip, store: AccountStore | None, window):
    """在胶囊上方弹出账号面板；已经开着就收起来（触发器开关语义）。"""
    if popup_open(chip.popup):
        chip.popup.close()
        return
    current_account = getattr(window, "current_account", None)
    account = current_account() if callable(current_account) else (store.current() if store is not None else None)
    popup = AccountPopup(chip, account, store, window)
    chip.popup = popup
    chip.update()
    place_account_menu(popup, chip)
    popup.show()
    popup.raise_()
    # 焦点落在弹层本身而不是第一行：行上的 `:focus` 底色会在刚弹出时就亮起一条
    # 灰带，看着像已经被选中了（参考图里没有这一条）。Tab 仍能逐行进。
    popup.setFocus(Qt.FocusReason.PopupFocusReason)


class SwitchDialog(GlassDialog):
    """切换账号：列出这个人在各企业/个人版下的身份。

    列表来自会话里的 ``allAccounts``（服务端账号档案），不是本地猜出来的——
    用户能切的只有服务端承认的那几个身份。
    """

    corner_radius = 20
    native_border = False

    def __init__(self, window, store, current, on_pick):
        super().__init__(window)
        self.store = store
        self.current = current
        self.on_pick = on_pick
        self.setWindowTitle("切换账号")
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(0)
        title = QLabel("切换账号", self)
        theme.style_widget(title, "color:@ink; background:transparent; border:none; font-size:17px;"
                                  " font-weight:700;")
        layout.addWidget(title)
        layout.addSpacing(4)
        note = QLabel("不同身份使用各自的数据目录，会话与权限不会互相串。", self)
        note.setWordWrap(True)
        theme.style_widget(note, "color:@muted; background:transparent; border:none; font-size:12px;")
        layout.addWidget(note)
        layout.addSpacing(14)

        self.rows: dict[str, QPushButton] = {}
        for account in store.accounts():
            self.rows[account.id] = self._row(layout, account)
            layout.addSpacing(6)
        layout.addSpacing(10)

        footer = QHBoxLayout()
        footer.addStretch()
        cancel = QPushButton("取消", self)
        cancel.setMinimumSize(ui_px(72), ui_px(34))
        theme.style_widget(cancel, "QPushButton { background:@sheet; color:@ink; border:1px solid @border;"
                                   " border-radius:9px; padding:5px 14px; font-size:13px; }"
                                   "QPushButton:hover { background:@hover; }")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        layout.addLayout(footer)
        self.set_responsive_width(400, scale_ui_px=True, min_floor=260)

    def _row(self, layout, account):
        active = account.identity == (self.current.identity if self.current else None)
        label = account.display_name + ("（当前）" if active else "")
        button = QPushButton(label, self)
        button.setMinimumHeight(ui_px(38))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setEnabled(not active)
        theme.style_widget(button,
            "QPushButton { background:@field; color:@ink; border:1px solid @border;"
            " border-radius:10px; padding:6px 12px; font-size:13px; text-align:left; }"
            "QPushButton:hover { background:@hover; }"
            "QPushButton:disabled { color:@muted; }")
        # 身份的副标题（邮箱/企业名）受控地印在行内右侧，不再走悬停气泡——
        # 多身份时它才是区分身份的关键信息，但该是"看得见的字"，不是悬停才
        # 冒出来的气泡（与账号胶囊去 tooltip 同一条口径）。
        hint = QLabel(account.subtitle, button)
        hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        theme.style_widget(hint,
            "QLabel { color:@muted; background:transparent; border:none; font-size:12px; }")
        hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row_layout = QHBoxLayout(button)
        row_layout.setContentsMargins(ui_px(10), 0, ui_px(10), 0)
        row_layout.addStretch()
        row_layout.addWidget(hint)
        button.clicked.connect(lambda _checked=False, item=account: self._pick(item))
        layout.addWidget(button)
        return button

    def _pick(self, account):
        self.accept()
        if callable(self.on_pick):
            self.on_pick(account)


class HelpDialog(GlassDialog):
    """帮助与建议：至少每条都是真的能点开的东西。"""

    corner_radius = 20
    native_border = False

    def __init__(self, window, store):
        super().__init__(window)
        self.window_ref = window
        self.setWindowTitle("帮助与建议")
        self.setModal(True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(0)
        title = QLabel("帮助与建议", self)
        theme.style_widget(title, "color:@ink; background:transparent; border:none; font-size:17px;"
                                  " font-weight:700;")
        layout.addWidget(title)
        layout.addSpacing(14)

        rows = QHBoxLayout()
        rows.setSpacing(10)
        rows.addWidget(self._action("查看键盘快捷键", self.shortcuts))
        rows.addWidget(self._action("复制诊断信息", self.copy_diagnostics))
        rows.addStretch()
        layout.addLayout(rows)
        layout.addSpacing(16)

        note = QLabel(f"CodePulse {__version__}", self)
        note.setWordWrap(True)
        note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        theme.style_widget(note, "color:@muted; background:transparent; border:none; font-size:12px;")
        layout.addWidget(note)
        layout.addSpacing(16)

        close = QPushButton("关闭", self)
        close.setMinimumSize(ui_px(72), ui_px(34))
        theme.style_widget(close, "QPushButton { background:@sheet; color:@ink; border:1px solid @border;"
                                  " border-radius:9px; padding:5px 14px; font-size:13px; }"
                                  "QPushButton:hover { background:@hover; }")
        close.clicked.connect(self.accept)
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(close)
        layout.addLayout(footer)
        self.set_responsive_width(420, scale_ui_px=True, min_floor=260)

    def _action(self, title, handler):
        button = QPushButton(title, self)
        button.setMinimumHeight(ui_px(34))
        theme.style_widget(button, "QPushButton { background:@field; color:@ink; border:1px solid @border;"
                                   " border-radius:9px; padding:5px 14px; font-size:13px; }"
                                   "QPushButton:hover { background:@hover; }")
        button.clicked.connect(handler)
        return button

    def shortcuts(self):
        self.accept()
        bar = getattr(self.window_ref, "window_bar", None)
        if bar is not None and callable(getattr(bar, "shortcuts", None)):
            bar.shortcuts()

    def copy_diagnostics(self):
        from codepulse.glass.editors import set_clipboard_text
        settings = getattr(self.window_ref, "_settings", None)
        target = settings.fileName() if settings is not None else str(self.store_root())
        set_clipboard_text(f"CodePulse {__version__}\n平台：{sys_platform()}\n数据目录：{target}")
        status = getattr(self.window_ref, "_set_status", None)
        if callable(status):
            status("诊断信息已复制到剪贴板", timeout_ms=2400)

    def store_root(self):
        getter = getattr(self.window_ref, "account_store", None)
        store = getter() if callable(getter) else None
        return getattr(store, "root", "")


def sys_platform() -> str:
    import platform
    return f"{platform.system()} {platform.release()}"


def open_switch(window, store, current, on_pick):
    dialog = SwitchDialog(window, store, current, on_pick)
    dialog.open()
    return dialog


def open_help(window, store):
    dialog = HelpDialog(window, store)
    dialog.open()
    return dialog
