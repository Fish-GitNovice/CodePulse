"""液态玻璃控件：面板、按钮、权限/模型弹窗与下拉选择器。"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from PySide6.QtCore import (
    QEvent, QPoint, QPointF, Property, QRect, QRectF,
    QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QCursor, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import ui_px, set_ui_height
from codepulse.desktop.theme.desktop_popup import (
    MENU_ROW_STYLE, POPUP_MARGIN, POPUP_MAX_WIDTH, POPUP_MUTED, POPUP_ROW_HEIGHT, POPUP_RULE,
    PopupToggle, WhitePopup, popup_font, popup_open,
)
from codepulse.desktop.theme.desktop_tooltip import TIP_SIDE_PROPERTY
from codepulse.desktop.theme.desktop_typography import control_font
from codepulse.desktop.theme.desktop_ui import (
    ChevronAnimator, HoverSuppressionMixin, KeyboardFocusMixin, elide, ui_font,
)
from .surface import ASSETS_DIR, label, paint_lens, paint_panel_surface, permission_icon

# 有可发送内容时加深蓝底；空输入等未就绪状态仍使用下方的浅色禁用样式。
# 浅色档维持原来那枚天蓝；深色档跟着新的中性色板走，用 @accent 的靛蓝，
# 免得整窗只剩这一处是"另一种蓝"。
SEND_FILL = QColor("#4f86e8")
SEND_FILL_HOVER = QColor("#3b73d4")
# 空输入时发送钮仍是一枚**看得见的**圆底：箭头用卡片色挖空，读起来是「还没
# 东西可发」。以前禁用态直接取 `field`，和 composer 卡片几乎同色，按钮在
# 空态下等于消失。
SEND_IDLE_DARK = QColor("#4b5e82")
SEND_IDLE_LIGHT = QColor("#cdd2d9")

# composer 卡片那一圈细线。深色档**不能**直接取 `@border`：它是 #2a2a2c，比
# 卡面 `@sheet`(#2c2c2e) 还暗两阶——线确实画了，但和卡面同色，屏幕上等于没线
# （用户 2026-11-03 截图：输入框没有边缘）。这跟深色 `@divider` 当初从
# `@border` 里独立出来是同一个毛病，取值也照它的口径：比卡面亮一档（#3f3f43，
# 灰阶差 19），刚好读成"这儿有一条边"，再亮就变成一道实线框。
# 浅色档沿用原来的 #e2e2e2——中性灰，不用带蓝调的 `@border`（白底上会泛冷色）。
COMPOSER_OUTLINE_DARK = QColor("#3f3f43")
COMPOSER_OUTLINE_LIGHT = QColor("#e2e2e2")


def composer_outline() -> QColor:
    """composer 卡片描边色：跟着当前档位走。"""
    return COMPOSER_OUTLINE_DARK if theme.is_dark() else COMPOSER_OUTLINE_LIGHT


def send_fill(hover: bool = False) -> QColor:
    """发送圆底的填充色：深色档取语义 accent，浅色档沿用天蓝。"""
    if theme.is_dark():
        return theme.token_color("accent_strong" if hover else "accent")
    return SEND_FILL_HOVER if hover else SEND_FILL

# composer 工具条上的裸选择器统一用同一套内边距。文字/图标作为一组在胶囊里
# 居中，避免「均匀」「完全访问」这类短标签贴着左边、看上去歪歪扭扭。
FLAT_SELECTOR_PAD = 10
FLAT_SELECTOR_ICON = 16
FLAT_SELECTOR_ICON_GAP = 6
FLAT_SELECTOR_ARROW = 16
# 字宽取整/字距会让「刚好等于 sizeHint」的文本被省略号截掉，留几像素余量。
FLAT_SELECTOR_SLACK = 4


class LiquidPanel(QFrame):
    def __init__(self, *, radius=25, strength=.8):
        super().__init__()
        self.radius, self.strength = radius, strength

    def paintEvent(self, event):
        with QPainter(self) as painter:
            name = self.objectName()
            if name == "fileAttachmentChip":
                if theme.paint_animation_surface(self, painter, self.rect(), self.radius):
                    return
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("field") if theme.is_dark() else QColor("#f2f2f2"))
                painter.drawRoundedRect(QRectF(self.rect()), self.radius, self.radius)
                return
            if paint_panel_surface(self, painter, name):
                return
            if name == "composer":
                self._paint_composer(painter)
                return
            # 附件芯片 / 文件夹芯片是画在白色卡上的玻璃，取色也得按浅色档来。
            lens = theme.light_surface() if self.property("lightIsland") else nullcontext()
            with lens:
                paint_lens(painter, self.rect(), self.radius, strength=self.strength, hover=self.underMouse())

    def _paint_composer(self, painter):
        """A uniform paper surface with a fine, neutral outline."""
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect())
        if theme.paint_animation_surface(self, painter, frame, self.radius, backdrop=True):
            if self.property("attachmentDropActive"):
                theme.paint_outline(painter, frame, self.radius, 'focus')
            return
        fill = theme.token_color("sheet")
        theme.paint_surface(painter, frame, self.radius, border=None, fill=fill)
        if self.property("attachmentDropActive"):
            theme.paint_surface(painter, frame, self.radius,
                                fill=theme.token_color("selected"), border="focus")
        else:
            theme.paint_outline(painter, frame, self.radius, composer_outline())

    def paint_composer_glow(self, painter, bounds):
        """Paint outside the card on its stage, keeping text sharp and layout intact."""
        # 14 层极淡的同心辉光只跟卡片尺寸/圆角/主题有关：动态壁纸模式下舞台
        # 每帧重绘都要重画一遍，先渲成位图再贴。
        from codepulse.desktop.theme.desktop_ui import cached_overlay_pixmap, paint_device_ratio
        card = theme.inside_stroke_rect(painter, bounds, 0).translated(0, 2)
        pad = 11  # 覆盖最外层 spread = 14 × .75 = 10.5 的外扩。
        dpr = paint_device_ratio(painter)
        image = cached_overlay_pixmap(
            ('composerGlow', round(card.width()), round(card.height()), self.radius,
             theme.is_dark(), round(dpr, 3)),
            card.size() + QSize(2 * pad, 2 * pad), dpr,
            lambda p: _paint_glow_layers(p, QRectF(pad, pad, card.width(), card.height()),
                                         self.radius, theme.is_dark()))
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(QPointF(card.left() - pad, card.top() - pad), image)
        painter.restore()


def _paint_glow_layers(painter, card, radius, dark):
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    shadow = theme.token_color("shadow")
    shadow.setAlpha(3 if dark else 1)
    painter.setBrush(shadow)
    for step in range(14, 0, -1):
        spread = step * .75
        painter.drawRoundedRect(card.adjusted(-spread, -spread, spread, spread),
                                radius + spread, radius + spread)


class LiquidButton(QPushButton):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._clicked_hover = False
        self._hover_reset_timer = None
        self.pressed.connect(self._hold_clicked_hover)

    def _hold_clicked_hover(self):
        if self.objectName() != "addAttachment" or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            return
        self._clicked_hover = True
        if self._hover_reset_timer is None:
            self._hover_reset_timer = QTimer(self)
            self._hover_reset_timer.setInterval(50)
            self._hover_reset_timer.timeout.connect(self._check_clicked_hover)
        self._hover_reset_timer.start()
        self.update()

    def _check_clicked_hover(self):
        # Popup grabs can emit Leave while the pointer is still over its button.
        # Track the actual pointer only while this click state is active.
        if not self.isVisible() or not self.isEnabled() \
                or not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self._reset_clicked_hover()

    def _reset_clicked_hover(self):
        self._clicked_hover = False
        if self._hover_reset_timer is not None:
            self._hover_reset_timer.stop()
        self.update()

    def leaveEvent(self, event):
        if self._clicked_hover:
            self._check_clicked_hover()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._reset_clicked_hover()
        super().hideEvent(event)

    def paintEvent(self, event):
        """`lightIsland` 属性的按钮画在 composer 白卡上，墨色按浅色档取。"""
        if self.property("lightIsland"):
            with theme.light_surface():
                self._paint_button(event)
            return
        self._paint_button(event)

    def _paint_button(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            name = self.objectName()
            if name in {"windowButton", "closeButton"}:
                # Clip full-height segments to the shared outer capsule. There
                # are no inset mini-capsules or spaces between the hit areas.
                panel = self.parentWidget()
                outline = QPainterPath()
                area = theme.inside_stroke_rect(
                    painter, QRectF(panel.rect()).translated(-self.x(), -self.y()), 2.0)
                outline.addRoundedRect(area, panel.radius, panel.radius)
                painter.setClipPath(outline)
                active = self.underMouse() or self.hasFocus()
                if active:
                    painter.fillRect(self.rect(), theme.color(198, 80, 90, 145) if name == "closeButton" else theme.color(255, 255, 255, 48))
                if self.x() > 0:
                    painter.setPen(QPen(theme.color(125, 144, 162, 38), .65))
                    painter.drawLine(QPointF(.5, 5), QPointF(.5, self.height()-5))
                painter.setPen(QPen(theme.color("white" if name == "closeButton" and active else typography.INK), 1.05))
                x, y = self.width()/2, self.height()/2
                if name == "closeButton":
                    painter.drawLine(QPointF(x-4, y-4), QPointF(x+4, y+4))
                    painter.drawLine(QPointF(x+4, y-4), QPointF(x-4, y+4))
                elif self.property("windowAction") == "minimize":
                    painter.drawLine(QPointF(x-5, y+2), QPointF(x+5, y+2))
                else:
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    if self.window().isMaximized():
                        painter.drawRect(QRectF(x-3, y-5, 8, 8))
                        painter.setBrush(theme.color(239, 244, 249, 95))
                        painter.drawRect(QRectF(x-5, y-3, 8, 8))
                    else:
                        painter.drawRect(QRectF(x-4.5, y-4.5, 9, 9))
                return
            if name in {"settingsPrimary", "settingsGhost"} or self.property("settingsControl"):
                from codepulse.desktop.settings.desktop_settings_style import palette
                colors = palette()
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if name == "settingsPrimary":
                    fill = colors["accent_end"] if hover else colors["accent"]
                    if self.isDown():
                        fill = colors["accent_end"]
                    if not self.isEnabled():
                        fill = colors["disabled"]
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(fill))
                    painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QColor(colors["primary_ink"]))
                else:
                    # 与 formOutline 同一条线脚：走 `paint_surface` 让面和线共用
                    # 设备像素网格，线整格压在边界里侧——直白的
                    # `outline_pen` + `drawRoundedRect` 会往形状外溢半像素，
                    # 圆角处就虚了。
                    theme.paint_surface(
                        painter, self.rect(), 8,
                        fill=QColor(colors["selected"] if self.isDown()
                                    else colors["hover"] if hover else colors["field"]),
                        border=QColor(colors["preview_border"] if hover else colors["line_strong"]))
                    painter.setPen(QColor(colors["sub"] if self.isEnabled() else colors["disabled"]))
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                return
            form_role = self.property("formActionRole") or name
            if form_role in {"formPrimary", "formGhost", "formDanger", "formDangerSolid",
                             "formOutline"}:
                # 紧凑表单窗的底部动作条（见 glass/form.py）：主按钮走墨色实心，
                # 取消是裸文字，危险动作是淡红底 + 红字，三档各司其职。
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                hover = self.underMouse() and self.isEnabled()
                painter.setFont(self.font())
                if not self.isEnabled():
                    # 禁用态不能继续沿用启用态（墨色实心 / 淡红底红字），否则按钮
                    # 看着还能点：权限确认框里「信任上述配置」在未变更时正是这个状态。
                    if form_role == "formPrimary":
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("line_strong"))
                        painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("faint"))
                    typography.draw_text_centred(painter, self.rect(), self.text(),
                                                 Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                    return
                if form_role == "formPrimary":
                    fill = theme.token_color("ink")
                    if self.isDown():
                        fill = fill.darker(114 if theme.is_dark() else 120)
                    elif hover:
                        fill = fill.darker(105 if theme.is_dark() else 112)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("sheet"))
                elif form_role == "formDangerSolid":
                    # 确认删除 / 清空这类不可逆动作：实心红 + 白字。
                    # 底色压到白字读得清的深度（浅色 #e5484d、深色 #bf3f4a）。
                    # 走 `paint_surface` 而不是自己 drawRoundedRect：面和线共用
                    # 同一张设备像素网格，线的圆角按 width/2 内缩，四角才不会
                    # 各露半个像素、整圈描边也不会糊成一团。
                    fill = QColor("#bf3f4a") if theme.is_dark() else QColor("#e5484d")
                    if self.isDown():
                        fill = fill.darker(112)
                    elif hover:
                        fill = fill.darker(106)
                    theme.paint_surface(painter, self.rect(), 10, fill=fill,
                                        border=fill.darker(114))
                    painter.setPen(QColor("#ffffff"))
                elif form_role == "formDanger":
                    painter.setPen(Qt.PenStyle.NoPen)
                    fill = theme.token_color("danger_soft")
                    if self.isDown() or hover:
                        fill = fill.lighter(103) if theme.is_dark() else fill.darker(103)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("danger"))
                elif form_role == "formOutline":
                    # 取消：白底 + 一圈细边。边色取 `border_strong` 而不是
                    # `line_strong`——后者压在纯白卡面上几乎看不见，按钮会读成
                    # "一行浮着的字"。字色用 ink_soft，和实心红并排时重量相当。
                    theme.paint_surface(
                        painter, self.rect(), 10,
                        fill=theme.token_color("hover" if (hover or self.isDown()) else "sheet"),
                        border=theme.token_color("border_strong"))
                    painter.setPen(theme.token_color("ink_soft"))
                else:
                    if hover or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 9, 9)
                    painter.setPen(theme.token_color("ink" if hover else "muted"))
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
                return
            if name in {"send", "stop"}:
                # 圆钮铺满 34px 的按钮盒：空态那枚浅底也要有存在感，否则工具条
                # 右端只剩一根悬空的箭头。
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                painter.setPen(Qt.PenStyle.NoPen)
                if name == "stop":
                    painter.setBrush(theme.token_color("danger"))
                elif not self.isEnabled():
                    painter.setBrush(SEND_IDLE_DARK if theme.is_dark() else SEND_IDLE_LIGHT)
                else:
                    painter.setBrush(send_fill(self.underMouse() or self.isDown()))
                painter.drawRoundedRect(area, area.height()/2, area.height()/2)
                ink = (theme.token_color("accent_ink") if self.isEnabled()
                       else theme.token_color("sheet"))
                pen = QPen(ink, 1.8)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                if name == "stop":
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(theme.token_color("accent_ink"))
                    painter.drawRoundedRect(QRectF(x-4.5, y-4.5, 9, 9), 1, 1)
                else:
                    painter.drawLine(QPointF(x, y+6), QPointF(x, y-6))
                    painter.drawLine(QPointF(x-4.5, y-1.5), QPointF(x, y-6))
                    painter.drawLine(QPointF(x+4.5, y-1.5), QPointF(x, y-6))
                return
            elif name == "addAttachment":
                # 参考图里「＋」是裸图标：静止时没有灰色圆底，只保留点击/悬停反馈。
                active = self._clicked_hover or self.underMouse()
                if active:
                    # 悬停底也吸到设备像素网格上：圆边才不会出现半格灰。
                    area = theme.inside_stroke_rect(painter, self.rect(), 0)
                    radius = min(area.width(), area.height()) / 2
                    theme.paint_surface(painter, area, radius, border=None,
                                        fill=theme.token_color("selected" if self._clicked_hover
                                                               else "hover"))
                pen = QPen(theme.token_color("ink" if self.isEnabled() else "faint"), 1.55)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                x, y = self.width()/2, self.height()/2
                painter.drawLine(QPointF(x-5.5, y), QPointF(x+5.5, y))
                painter.drawLine(QPointF(x, y-5.5), QPointF(x, y+5.5))
                return
            elif name == "sidebarNewChat" or name == "sidebarUtility" \
                    or (name == "projectButton" and self.property("sidebarProject")):
                area = theme.inside_stroke_rect(painter, self.rect(), 0.0)
                center = area.center()
                if name == "sidebarNewChat":
                    fill = theme.token_color("accent_strong" if self.underMouse() or self.isDown() else "accent")
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    painter.drawRoundedRect(area, 7, 7)
                    ink = theme.token_color("accent_ink")
                    pen = QPen(ink, 1.7)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    x, y = 15.0, center.y()
                    painter.drawLine(QPointF(x-4.5, y), QPointF(x+4.5, y))
                    painter.drawLine(QPointF(x, y-4.5), QPointF(x, y+4.5))
                    painter.setFont(self.font())
                    painter.setPen(ink)
                    text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                           self.width()-40)
                    typography.draw_text_centred(painter, QRectF(29, 0, self.width()-37, self.height()), text)
                elif name == "sidebarUtility":
                    if self.underMouse() or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 6, 6)
                    pen = QPen(theme.token_color("muted" if not self.underMouse() else "ink"), 1.35)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    painter.drawLine(center+QPointF(-4.5, 0), center+QPointF(4.5, 0))
                    painter.drawLine(center+QPointF(0, -4.5), center+QPointF(0, 4.5))
                else:
                    if self.underMouse() or self.isDown():
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(theme.token_color("hover"))
                        painter.drawRoundedRect(area, 6, 6)
                    painter.setPen(QPen(theme.token_color("ink"), 1.6))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    y = self.height()/2
                    painter.drawRoundedRect(QRectF(9, y-5, 16, 12), 2, 2)
                    painter.drawLine(QPointF(10, y-7), QPointF(16, y-7))
                    painter.drawLine(QPointF(16, y-7), QPointF(18, y-5))
                    painter.setFont(self.font())
                    text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight,
                                                           self.width()-35)
                    typography.draw_text_centred(painter, QRectF(35, 0, self.width()-39, self.height()), text)
                return
            elif name == "newChat":
                # 面与线分开：线走内侧一格，不再和填充共用同一条边界路径。
                theme.paint_surface(
                    painter, self.rect(), 10,
                    fill=theme.color(246, 251, 255, 188 if self.underMouse() else 115),
                    border=theme.color(126, 169, 214, 145 if self.underMouse() else 70))
            elif name not in {"projectButton", "attachmentRemove"}:
                radius = self.height()/2 if self.property("composerRounded") else 12
                paint_lens(painter, self.rect(), radius, strength=1.12 if self.underMouse() else .8)
            painter.setFont(self.font())
            painter.setPen(theme.token_color("faint") if not self.isEnabled()
                           else theme.token_color("ink"))
            if name == "projectButton":
                inset = 39 if self.property("sidebarProject") else 0
                text = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width()-inset-12)
                typography.draw_text_centred(painter, QRectF(inset, 0, self.width()-inset-12, self.height()),
                                             text)
            else:
                typography.draw_text_centred(painter, self.rect(), self.text(),
                                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)


def button(text, callback, name="", width=None):
    item = LiquidButton(text)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    if name:
        item.setObjectName(name)
    if width:
        item.setFixedWidth(width)
    item.clicked.connect(callback)
    return item


class CaptionButton(QPushButton):
    """窗口控制按钮（− □ ×）：样式表只画底色，图标按矢量几何画。

    以前这三枚按钮是用**字符**画的（`drawText("−" / "□" / "×")`），两个问题
    都在 2026-11-03 的用户截图里露出来了：

    1. 深色档 `□` 的两条竖边只有 1 物理像素宽，落在亚像素网格上被 ClearType
       染成一边蓝一边橙（实测 `#2a74b7` / `#b5742c`），笔画还上实下虚；
    2. 最大化时 `setText("❐")` 只换了 Qt 内部文本，`super().paintEvent()`
       会先把 ❐ 排一遍，紧接着 `drawText` 又把 `_glyph` 的 □ 画一遍——两个
       字形叠成一团花框；而且 ❐（右下带阴影）的朝向跟 Windows 标准的还原
       图标正好相反。

    现在统一走 `QPainter` 画几何图形：线条不受字体和子像素渲染影响，还原态
    按 Windows 惯例画成「前框左下完整、后框右上只露顶边和右边」。坐标取整数
    中心 + 半像素落笔，1px 线才落在单个设备像素上，不会糊成两行灰。
    """

    def __init__(self, glyph, *args, **kwargs):
        # 内部字符串留空：图标由 paintEvent 自己画，样式表别再按行盒排一遍。
        super().__init__("", *args, **kwargs)
        self._glyph = glyph

    def text(self):
        # `text()` 不是虚函数，只影响 Python 侧读数；Qt 内部仍看到空串。
        return self._glyph

    def setText(self, text):
        """只更新语义标记，Qt 内部文本恒为空。

        `toggle_maximized` 之类的老调用点仍会 setText；图标改由 paintEvent
        按窗口真实状态自绘后，这里必须把 Qt 的文本抹掉，否则样式表会再排一遍
        字，和矢量图标叠在一起（就是那个「上小框 + 下大框」的花框）。
        """
        if text:
            self._glyph = text
        super().setText("")
        self.update()

    def _window_corner_fill_path(self):
        """关闭钮悬停红块的外形：与窗口轮廓**同一条**圆角。

        关闭钮顶死窗口右上角。QSS 的方角底色会一直铺到窗口最外一格，窗口那
        1px 描边再压上去，圆弧处就变成「红 → 深红 → 描边 → 桌面」的两道边；
        四个角里只有这一块是亮色，于是只有右上角看着多一条线（2026-11-14
        截图）。红块改成走窗口自己的圆角路径，同时 `WindowBorder` 在它底下
        让出描边（见 `WindowBorder._frame_hole`），红块本身就是窗口的那条边。
        """
        window = self.window()
        radius_of = getattr(window, "_window_corner_radius", None)
        radius = radius_of() if callable(radius_of) else 0
        if radius <= 0:                     # 最大化 / 全屏：直角，不需要裁
            return None
        origin = self.mapTo(window, QPoint(0, 0))
        # 只有真正压在窗口右上角的那枚按钮才走这条路径。
        if origin.y() > 1 or origin.x() + self.width() < window.width() - 1:
            return None
        area = QRectF(window.rect()).adjusted(-.5, -.5, .5, .5)
        path = QPainterPath()
        path.addRoundedRect(area, radius, radius)
        path.translate(-origin.x(), -origin.y())
        bounds = QPainterPath()
        bounds.addRect(QRectF(self.rect()))
        return path.intersected(bounds)

    def paintEvent(self, event):
        super().paintEvent(event)  # 悬停块来自样式表；关闭钮红块自己画
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self.objectName() == "closeButton" and (self.underMouse() or self.isDown()):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("danger_solid"))
                corner = self._window_corner_fill_path()
                if corner is None:
                    painter.drawRect(self.rect())
                else:
                    painter.drawPath(corner)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # 平头端点 + 圆角接合，跟系统标题栏按钮的观感对齐。
            painter.setPen(QPen(self._glyph_color(), 1.0, Qt.PenStyle.SolidLine,
                                Qt.PenCapStyle.FlatCap, Qt.PenJoinStyle.RoundJoin))
            cx, cy = round(self.width() / 2), round(self.height() / 2)
            if self.objectName() == "closeButton":
                painter.drawLine(QPointF(cx - 5, cy - 5), QPointF(cx + 5, cy + 5))
                painter.drawLine(QPointF(cx + 5, cy - 5), QPointF(cx - 5, cy + 5))
            elif self._glyph in {"−", "-"}:
                painter.drawLine(QPointF(cx - 6, cy), QPointF(cx + 6, cy))
            elif self._window_maximized():
                self._paint_restore(painter, cx, cy)
            else:
                painter.drawRoundedRect(QRectF(cx - 5.5, cy - 5.5, 11, 11), 1.5, 1.5)

    def _window_maximized(self):
        window = self.window()
        return bool(window is not None and window.isMaximized())

    @staticmethod
    def _paint_restore(painter, cx, cy):
        """Windows 标准的「还原」：前框在左下完整，后框在右上只露顶边和右边。

        两个都是圆角框（2026-11-03 用户拿系统标题栏做参照：全屏态是「左下
        完整圆角框 + 右上圆角 L 形」，小屏态是单个圆角框）。后框只画 L 形的
        两条边，左边和下边被前框挡住；它在前框右沿之外，不会穿进前框内部。
        这跟 ❐ 字符的「方框 + 右下阴影块」是两回事：❐ 把阴影画在右下，方向
        整个反了，而且它和 □ 会叠在一起变成花框。

        前框 9px + 偏移 3px = 整体 12px，和最大化态那个 11px 单框基本等大——
        切换时图标不会忽大忽小（参照图里两种状态的墨迹盒也是等大的）。
        """
        radius = 1.5
        painter.drawRoundedRect(QRectF(cx - 5.5, cy - 3.5, 9, 9), radius, radius)
        left, top = cx - 2.5, cy - 6.5
        right, bottom = cx + 5.5, cy + 2.5
        path = QPainterPath()
        path.moveTo(left, top + radius)
        path.quadTo(left, top, left + radius, top)
        path.lineTo(right - radius, top)
        path.quadTo(right, top, right, top + radius)
        path.lineTo(right, bottom)
        painter.drawPath(path)

    def _glyph_color(self):
        # 与样式表同款语义色：常态 @muted，悬停 @ink，关闭钮悬停时白字压红底。
        active = self.underMouse() or self.isDown()
        if self.objectName() == "closeButton":
            return QColor("white") if active else theme.token_color("muted")
        return theme.token_color("ink") if active else theme.token_color("muted")


def flat_button(text, callback, name, *, size=None, focus_policy=Qt.FocusPolicy.NoFocus):
    """顶栏和面板工具栏共用的扁平按钮（普通 QPushButton）。

    顶栏是不透明实体条：``LiquidButton`` 那套 paint_lens 玻璃透镜压上去会显脏，
    所以这里交给样式表画（描边胶囊 / 悬停块），主题切换由 ``style_widget`` 负责。
    """
    if name in {"windowButton", "closeButton"}:
        item = CaptionButton(text)
    else:
        item = QPushButton(text)
    item.setObjectName(name)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    item.setFocusPolicy(focus_policy)
    if name not in {"windowButton", "closeButton"}:
        # Toolbars share the ordinary button states. A checked action keeps
        # its behavior without leaving a selected tile behind the icon.
        theme.style_widget(item,
            'QPushButton { background:transparent; border:0; border-radius:6px; padding:0; color:@muted; }'
            'QPushButton:hover, QPushButton:focus { background:@hover; color:@ink; }'
            'QPushButton:pressed { background:@selected; }'
            'QPushButton:disabled { background:transparent; color:@faint; }')
    if size is not None:
        item.setFixedSize(size, size)
    if callback is not None:
        item.clicked.connect(callback)
    return item


class GlassChoiceRow(QPushButton):
    def __init__(self, popup, index, title, description, icon=""):
        super().__init__(popup)
        self.popup, self.index = popup, index
        self.title, self.description = title, description
        self.icon = icon
        self.title_font = popup_font(14, 500)
        self.selected_title_font = popup_font(14, 700)
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        width = popup.choice_width - 2*(POPUP_MARGIN+6) - 20
        bounds = QFontMetricsF(self.detail_font).boundingRect(
            QRectF(0, 0, width, 1000), int(Qt.TextFlag.TextWordWrap), description)
        self.setFixedHeight(max(ui_px(48), ui_px(32) + round(bounds.height())) if description else ui_px(POPUP_ROW_HEIGHT))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setToolTip(title + ("\n" + description if description else ""))
        self.clicked.connect(lambda: popup.choose(index))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            selected = self.popup.selector.currentIndex() == self.index
            if selected or self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover" if self.underMouse() or self.hasFocus() else "selected"))
                painter.drawRoundedRect(theme.inside_stroke_rect(painter, self.rect(), 2.0), 5, 5)
            # 强调色只留给「完全访问权限」这一档（高风险提示）：选中它整行走橙色，
            # 其余档位无论是否选中一律普通黑，选中与否只靠右侧的勾选标记区分。
            selected = self.popup.selector.currentIndex() == self.index
            highlight = selected and self.popup.selector.itemData(self.index) == "bypassPermissions"
            accent = theme.token_color("warning" if highlight else "ink")
            title_color = accent
            left = 10
            if self.icon:
                painter.drawPixmap(left + 1, ui_px(4) + (ui_px(24)-18)//2 if self.description else (self.height()-18)//2,
                                   permission_icon(self.icon,
                                                   theme.accent() if highlight else typography.INK,
                                                   dpr=self.devicePixelRatioF()))
                left += 24
            painter.setFont(self.selected_title_font if selected else self.title_font)
            painter.setPen(title_color)
            typography.draw_text_centred(
                painter,
                QRectF(left, ui_px(4) if self.description else 0, self.width()-left-33,
                       ui_px(24) if self.description else self.height()),
                self.title)
            if self.description:
                painter.setFont(self.detail_font)
                painter.setPen(theme.token_color("muted"))
                # 说明与图标左缘对齐，不缩进到标题那一列（参考图就是这个排布），
                # 顺带把整行宽度都让给长句，避免「可不受限制地访问…」被截断。
                painter.drawText(QRectF(10, ui_px(28), self.width()-20, self.height()-ui_px(30)),
                                 int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap),
                                 self.description)
            if selected:
                x, y = self.width()-22, ui_px(18) if self.description else self.height()/2
                painter.setPen(QPen(accent, 1.5))
                painter.drawLine(QPointF(x-4, y), QPointF(x-1, y+3))
                painter.drawLine(QPointF(x-1, y+3), QPointF(x+5, y-4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Escape}:
            self.popup.keyPressEvent(event)
        elif event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.popup.choose(self.index)
        else:
            super().keyPressEvent(event)


class GlassPopup(WhitePopup):
    """玻璃弹层基类。

    不再自己拦"再点触发器"的那一下：`WhitePopup.mousePressEvent` 统一按
    `trigger` 判断并设 `WA_NoMouseReplay`，对所有弹层生效（这里原先只认
    `QPushButton` 作触发器，选择器那种自绘控件就漏掉了）。
    """


class GlassChoicePopup(GlassPopup):
    corner_radius = 12

    def __init__(self, selector):
        super().__init__(selector, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.selector = selector
        detail_metrics = QFontMetricsF(popup_font(13))
        content_width = max((detail_metrics.horizontalAdvance(item[2]) for item in selector.items), default=0)
        minimum = 260 if selector.heading == "工具权限" else 240
        self.choice_width = min(ui_px(POPUP_MAX_WIDTH), max(ui_px(minimum), round(content_width)+2*(POPUP_MARGIN+6)+22))
        self.setFont(control_font(15))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(POPUP_MARGIN+6, POPUP_MARGIN+7, POPUP_MARGIN+6, POPUP_MARGIN+6)
        layout.setSpacing(5)
        heading = label(selector.heading, "muted")
        heading.setContentsMargins(10, 0, 0, 0)
        theme.style_widget(heading, "color:@muted; font-size:13px;")
        layout.addWidget(heading)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        choices = QVBoxLayout(content)
        choices.setContentsMargins(0, 0, 0, 0)
        choices.setSpacing(3)
        self.rows = []
        for index, (title, _data, description, icon, _short) in enumerate(selector.items):
            row = GlassChoiceRow(self, index, title, description, icon)
            self.rows.append(row)
            choices.addWidget(row)
        self.scroll.setWidget(content)
        content.setAutoFillBackground(False)
        row_height = sum(row.height() for row in self.rows)+3*max(0, len(self.rows)-1)
        self.scroll.setFixedHeight(min(330, row_height))
        layout.addWidget(self.scroll)
        self.setFixedWidth(self.choice_width)
        self.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        if self.rows:
            self.rows[max(0, self.selector.currentIndex())].setFocus()

    def choose(self, index):
        self.selector.setCurrentIndex(index)
        self.close()
        self.selector.setFocus()

    def keyPressEvent(self, event):
        current = next((i for i, row in enumerate(self.rows) if row.hasFocus()), max(0, self.selector.currentIndex()))
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            self.selector.setFocus()
            return
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            target = 0 if event.key() == Qt.Key.Key_Home else len(self.rows)-1 if event.key() == Qt.Key.Key_End else (current+(1 if event.key() == Qt.Key.Key_Down else -1)) % len(self.rows)
            self.rows[target].setFocus()
            self.scroll.ensureWidgetVisible(self.rows[target])
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if self.selector.popup is self:
            self.selector.popup = None
            self.selector._set_popup_open(False)
        super().closeEvent(event)


# ── 「添加」菜单 ────────────────────────────────────────────────
#
# 参考稿（2026-11-16）是一张**紧凑卡**：顶上只有一行 muted 的「添加」当分组
# 标签，下面几段「＋ 标题」。它不用分隔线与分组块，靠留白和色阶分段，强调色只
# 出现在段首那个「＋」上。
#
# 2026-11-16 之后行里**只有标题**：右侧那列灰色说明（「图片、PDF、Word、Excel」
# 「进入或退出计划模式」）用户明确不要——它们是每行都在重复同一件事的解释性文
# 字，把一张动作菜单读成了一页说明。原来的说明文本没有删，降级成 tooltip 与无障
# 碍描述：禁用行为什么禁用、连接器有几条，悬停时才说。
#
# 没有说明列以后宽度改成**贴内容**：卡宽 = 最长标题 + 图标列 + 两侧留白，只在
# [ADD_CARD_MIN_WIDTH, ADD_CARD_WIDTH] 之间夹一次。仍是浮层而不是输入区的延伸，
# 长文件名（引用列表）最多撑到上限后被省略。
ADD_CARD_WIDTH = 320
ADD_CARD_MIN_WIDTH = 176
ADD_ROW_HEIGHT = 34
# 行块（悬停/焦点底色）相对卡内沿的额外内缩：灰块要比卡片小一圈才读成"行"。
ADD_ROW_INSET = 6
ADD_ROW_RADIUS = 8
# 段首「＋」占的列宽，以及它到标题的间距。
ADD_ICON_COLUMN = 22
ADD_ICON_GAP = 10
# 标题右侧的留白（没有说明列了，这段就是纯留白）；有状态点再让出一格。
ADD_TITLE_PAD = 14
ADD_STATE_DOT = 12
# 分组线的上下留白：比行内距大一档，菜单才读成"几段"而不是"一串"。
ADD_RULE_MARGIN = 4
ADD_RULE_HEIGHT = 1 + 2 * ADD_RULE_MARGIN


class AddMenuRule(QWidget):
    """段与段之间的细分隔线：只画一条 hairline，不参与命中与焦点。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        set_ui_height(self, ADD_RULE_HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            y = self.height() / 2
            painter.setPen(QPen(theme.token_color("hairline"), 1))
            painter.drawLine(QPointF(12, y), QPointF(self.width() - 12, y))


class GlassAddRow(QPushButton):
    """一行「＋ 标题」，行尾可选一枚状态点。

    背景、加号、标题与状态点全部自绘：QPushButton 的样式表画不了"标题随可用
    宽度省略"，也画不了行尾那枚状态点。`state="on"` 时行尾点一枚强调色圆点
    ——计划模式这类"开着"的状态要回显在入口上，不能只留在工具条的徽标里。

    构造参数里的 `detail` 不再画在行里（用户 2026-11-16 砍掉了右侧的说明列），
    只作为 tooltip 与无障碍描述：悬停能读到"为什么这一行是灰的"、"连接器有几
    条"，屏幕上则保持一行一个动作。
    """

    def __init__(self, icon, title, english, detail, callback, parent, *,
                 enabled=True, state=None):
        super().__init__(parent)
        self.title, self.english, self.detail = title, english, detail
        self.state = state
        self.title_font = popup_font(14, 500)
        # `theme.refresh_popup_fonts` 按行内 font 的 pixelSize 重算字号；detail_font
        # 留着是给刷新路径与既有测试用的同一个量（说明文字本身不再绘制）。
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        set_ui_height(self, ADD_ROW_HEIGHT)
        # 宽度只能由弹层决定：QPushButton 的 sizeHint 跟着文本走，一条长路径能把
        # 卡片撑得比窗口还宽，标题就再也不会被省略。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.setToolTip(detail)
        self.setEnabled(bool(enabled))
        self.clicked.connect(lambda: parent.choose(callback))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if self.isEnabled() and (self.underMouse() or self.hasFocus()):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            if self.hasFocus() and getattr(self.parentWidget(), "keyboard_focus", False):
                # 只有键盘走过来才补一圈内描边：弹层打开时首个可执行行本来就带
                # 焦点，直接画环会让它看起来"已经被选中"，和参考稿的悬停态混淆。
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            enabled = self.isEnabled()
            if enabled:
                # 禁用行不画加号：列宽照旧留着，标题不会左右跳，但读起来不再是
                # "可添加"的动作。
                painter.setFont(typography.control_font(19))
                painter.setPen(theme.token_color("accent"))
                typography.draw_text_centred(
                    painter, QRectF(11, 0, ADD_ICON_COLUMN, self.height()), "+",
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            left = 11 + ADD_ICON_COLUMN + ADD_ICON_GAP
            # 右边距比说明列时期多留一格：标题现在是行里唯一的字，让它贴到内沿
            # 会读成"被裁断"。
            right = ADD_TITLE_PAD + (ADD_STATE_DOT if self.state else 0)
            title_width = max(1.0, self.width() - left - right)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink" if enabled else "faint"))
            typography.draw_text_centred(
                painter, QRectF(left, 0, title_width, self.height()),
                elide(self.title, self.title_font, title_width))
            if self.state:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("accent" if enabled else "faint"))
                painter.drawEllipse(QPointF(self.width() - ADD_TITLE_PAD - 3, self.height() / 2),
                                    2.6, 2.6)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            if self.isEnabled():
                self.click()
            event.accept()
            return
        parent = self.parentWidget()
        if parent is not None:
            parent.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class GlassAddPopup(GlassPopup):
    """「添加」菜单：一行标题 + 若干行，`None` 表示一段之间的细分隔线。

    `actions` 每项三种写法：

    * 五元组 ``(icon, title, english, detail, callback)``——旧写法，保留；
    * 字典——需要禁用或状态回显时用：``icon`` / ``title`` / ``detail`` /
      ``callback`` / ``enabled`` / ``state``（``"on"`` 画行尾状态点）；
    * ``None``——分隔线。

    `width` 只是上限（调用方通常传输入卡宽度）；卡片实际宽度贴着最长的标题
    收（见 `_card_width`），夹在 `ADD_CARD_MIN_WIDTH` 与 `ADD_CARD_WIDTH` 之间：
    它是一张浮层，不是输入区的延伸。
    """

    corner_radius = 12
    # 类级默认值：`GlassSessionPopup` 继承本类但自己走 `GlassPopup.__init__`，
    # 这两个字段在它身上不存在——收起时（hideEvent/closeEvent）读不到就会在
    # Qt 的事件回调里抛 AttributeError，表现为整进程 access violation。
    on_close = None
    _close_notified = False
    keyboard_focus = False

    @staticmethod
    def _card_width(actions, width=None):
        """按最长标题定宽：图标列 + 标题 + 右侧留白 + 两侧内沿，再夹到上下限。"""
        titles, has_state = [], False
        for entry in actions:
            if entry is None:
                continue
            if isinstance(entry, dict):
                titles.append(entry.get("title", ""))
                has_state = has_state or bool(entry.get("state"))
            else:
                titles.append(entry[1])
        metrics = QFontMetricsF(popup_font(14, 500))
        widest = max((metrics.horizontalAdvance(title) for title in titles), default=0.0)
        needed = (2 * (POPUP_MARGIN + ADD_ROW_INSET) + 11 + ADD_ICON_COLUMN + ADD_ICON_GAP
                  + widest + ADD_TITLE_PAD + (ADD_STATE_DOT if has_state else 0))
        limit = ui_px(ADD_CARD_WIDTH) if width is None else min(ui_px(ADD_CARD_WIDTH), int(width))
        return int(max(min(limit, needed), min(ui_px(ADD_CARD_MIN_WIDTH), limit)))

    def __init__(self, owner, actions, width=None, heading="添加", *, on_close=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        self._close_notified = False
        # 行内的焦点描边只在"用键盘走过来的"时候画，见 GlassAddRow.paintEvent。
        self.keyboard_focus = False
        self.setFixedWidth(self._card_width(actions, width))
        layout = QVBoxLayout(self)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        layout.setContentsMargins(inset, POPUP_MARGIN + 6, inset, POPUP_MARGIN + 6)
        layout.setSpacing(2)
        heading_label = label(heading, "muted")
        heading_label.setContentsMargins(3, 0, 0, 0)
        theme.style_widget(heading_label, "color:@muted; font-size:13px;")
        set_ui_height(heading_label, 20)
        layout.addWidget(heading_label)
        self.rows, self.rules = [], []
        for entry in actions:
            if entry is None:
                rule = AddMenuRule(self)
                layout.addWidget(rule)
                self.rules.append(rule)
                continue
            if isinstance(entry, dict):
                row = GlassAddRow(entry.get("icon", ""), entry.get("title", ""), "",
                                  entry.get("detail", ""), entry.get("callback", lambda: None),
                                  self, enabled=entry.get("enabled", True),
                                  state=entry.get("state"))
            else:
                icon, title, english, detail, callback = entry
                row = GlassAddRow(icon, title, english, detail, callback, self)
            layout.addWidget(row)
            self.rows.append(row)
        items = 1 + len(self.rows) + len(self.rules)
        self.setFixedHeight(2 * (POPUP_MARGIN + 6) + ui_px(20)
                            + ui_px(ADD_ROW_HEIGHT) * len(self.rows)
                            + ui_px(ADD_RULE_HEIGHT) * len(self.rules)
                            + 2 * max(0, items - 1))

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        enabled = self.enabled_rows()
        if enabled:
            enabled[0].setFocus(Qt.FocusReason.PopupFocusReason)

    def enabled_rows(self):
        return [row for row in self.rows if row.isEnabled()]

    def choose(self, callback):
        self.close()
        callback()

    def notify_closed(self):
        """收起只通知一次：`close()` 与 Qt 自己收起弹层都可能走到这里。"""
        if self._close_notified:
            return
        self._close_notified = True
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        # Qt 收起 `Qt::Popup` 时只 hide、不发 closeEvent（见 WhitePopup 的说明），
        # 所以"菜单已关"这条状态得在 hide 里也记一次。
        self.notify_closed()
        super().hideEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((i for i, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            event.accept()
            return
        super().keyPressEvent(event)


# ── 技能面板 ────────────────────────────────────────────────────
#
# 技能名是英文标识、描述是一整句中文，塞进 320 宽的紧凑卡里只能截成
# 「分析 git diff 并生成规范的 …」。参考稿给的是另一种形态：更宽的浮层、
# 每项两行（名称 + 完整描述，描述换行不省略）、顶部一个搜索框、底部两个
# 管理动作。这里按那个形态单独做面板，不复用「添加」卡的栅格——两者的信息
# 密度差一个量级，硬套同一套行高只会两边都不合适。

SKILL_CARD_WIDTH = 460
SKILL_CARD_MIN_WIDTH = 380
# 列表区最高 336：约七八条两行式技能，再多就滚动，卡片不会顶到屏幕外。
SKILL_LIST_MAX_HEIGHT = 336
SKILL_ROW_GAP = 2
SKILL_BADGE_SIZE = 22
SKILL_TITLE_HEIGHT = 24

# 徽标配色：按名字取一档软底 + 同色前景。只求"相邻两项颜色不同、能一眼
# 分开"，不做语义映射（技能类别本来也不稳定）。
_SKILL_BADGE_TOKENS = ("accent", "positive", "warning", "danger")


def _skill_badge_colors(name: str) -> tuple[QColor, QColor]:
    seed = sum(ord(char) for char in name) if name else 0
    token = _SKILL_BADGE_TOKENS[seed % len(_SKILL_BADGE_TOKENS)]
    return theme.token_color(token), theme.token_color(f"{token}_soft")


class SkillRow(QPushButton):
    """技能行：徽标 + 名称 + 完整描述（自动换行，不省略）。

    `detail` 为空时退化成单行动作行（底部「从本地添加技能」「管理技能」），
    此时用 `glyph` 占徽标位。
    """

    def __init__(self, title, detail, callback, parent, *, content_width=0,
                 glyph=None, active=False, on_pick=None):
        super().__init__(parent)
        self.title, self.detail, self.active, self.glyph = title, detail, active, glyph
        self.title_font = popup_font(14, 500)
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.setToolTip(title + ("\n" + detail if detail else ""))
        # 宽度由面板给：QPushButton 的 sizeHint 跟着文本走，一条长描述能把卡片
        # 撑得比屏幕还宽。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._content_width = content_width
        self.setFixedHeight(self.preferred_height())
        # `on_pick` 是"就地翻转"的路子（技能行）：面板不收起，用户能连着挑
        # 好几个。不给就走 `choose`——动作行（添加/管理）点完就该关。
        if on_pick is None:
            self.clicked.connect(lambda: parent.choose(callback))
        else:
            self.clicked.connect(lambda: on_pick(self, callback))

    def _text_width(self):
        """描述/标题的可用宽度：量高度和绘制必须用同一个数。

        量高时按 26 的内缩、绘制时按 14，就差出 12 px：卡在边界上的那句话
        会被量成两行、画成一行，行里留下一条看不见的空白（列表里表现为
        "每隔几行多出一段间距"）。两种宽度都从实际行宽来，就不会分叉。
        """
        width = self.width()
        if width <= 200:      # 构造期还没进布局，宽度是默认值
            width = self._content_width
        return max(60.0, width - (10 + SKILL_BADGE_SIZE + 10) - 14)

    def preferred_height(self):
        if not self.detail:
            return ui_px(ADD_ROW_HEIGHT)
        bounds = QFontMetricsF(self.detail_font).boundingRect(
            QRectF(0, 0, self._text_width(), 4000), int(Qt.TextFlag.TextWordWrap), self.detail)
        # 上下各 6 的内边距 + 标题一行 + 描述实际行数：描述多长，行就多高。
        return ui_px(12) + ui_px(SKILL_TITLE_HEIGHT) + round(bounds.height()) + ui_px(4)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            if self.hasFocus() and getattr(self.parentWidget(), "keyboard_focus", False):
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            top = ui_px(6) if self.detail else 0
            badge = ui_px(SKILL_BADGE_SIZE)
            badge_y = top + (ui_px(SKILL_TITLE_HEIGHT) - badge) / 2
            if self.glyph:
                painter.setFont(typography.control_font(19))
                painter.setPen(theme.token_color("accent"))
                typography.draw_text_centred(
                    painter, QRectF(10, top, badge, ui_px(SKILL_TITLE_HEIGHT)), self.glyph,
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            else:
                foreground, background = _skill_badge_colors(self.title)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(background)
                painter.drawRoundedRect(QRectF(10, badge_y, badge, badge), 6, 6)
                painter.setFont(popup_font(12, 600))
                painter.setPen(foreground)
                initial = (self.title[:1] or "?").upper()
                typography.draw_text_centred(
                    painter, QRectF(10, badge_y, badge, badge), initial,
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)
            left = 10 + badge + 10
            right = 26 if self.active else 10
            title_width = max(1.0, self._text_width() + 14 - right)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink"))
            typography.draw_text_centred(
                painter, QRectF(left, top, title_width, ui_px(SKILL_TITLE_HEIGHT)),
                elide(self.title, self.title_font, title_width))
            if self.detail:
                painter.setFont(self.detail_font)
                painter.setPen(theme.token_color("muted"))
                painter.drawText(
                    QRectF(left, top + ui_px(SKILL_TITLE_HEIGHT), self._text_width(),
                           self.height() - top - ui_px(SKILL_TITLE_HEIGHT)),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
                        | Qt.TextFlag.TextWordWrap),
                    self.detail)
            if self.active:
                x, y = self.width() - 18, top + ui_px(SKILL_TITLE_HEIGHT) / 2
                painter.setPen(QPen(theme.token_color("accent"), 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawLine(QPointF(x - 4, y), QPointF(x - 1, y + 3))
                painter.drawLine(QPointF(x - 1, y + 3), QPointF(x + 5, y - 4))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            self.click()
            event.accept()
            return
        parent = self.parentWidget()
        if parent is not None:
            parent.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class SkillPanel(GlassPopup):
    """技能面板：搜索 + 可滚动列表 + 底部管理动作。

    `skills` 每项：``name`` / ``detail`` / ``active`` / ``callback``。
    与「添加」卡共用同一条收起通知路径（`on_close` 只发一次）。
    """

    corner_radius = 12
    on_close = None
    _close_notified = False
    keyboard_focus = False

    def __init__(self, owner, skills, width=None, *, heading="技能",
                 install=None, manage=None, on_close=None, max_list_height=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        self._close_notified = False
        self.keyboard_focus = False
        # 列表上限既受设计高度约束，也要给屏幕留位置：小屏上 336 的列表会
        # 让整张卡从输入框一直顶到屏幕顶。
        self._max_list_height = min(ui_px(SKILL_LIST_MAX_HEIGHT),
                                    int(max_list_height) if max_list_height else 10**6)
        limit = ui_px(SKILL_CARD_WIDTH)
        requested = (limit if width is None
                     else max(ui_px(SKILL_CARD_MIN_WIDTH), min(int(width), limit)))
        self.setFixedWidth(requested)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        self._content_width = requested - 2 * inset - 12
        layout = QVBoxLayout(self)
        layout.setContentsMargins(inset, POPUP_MARGIN + 6, inset, POPUP_MARGIN + 6)
        layout.setSpacing(4)
        heading_label = label(heading, "muted")
        heading_label.setContentsMargins(3, 0, 0, 0)
        theme.style_widget(heading_label, "color:@muted; font-size:13px;")
        set_ui_height(heading_label, 20)
        layout.addWidget(heading_label)
        self.heading = heading_label
        self._heading_base = heading

        self.search = QLineEdit(self)
        self.search.setPlaceholderText("搜索技能")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedHeight(ui_px(32))
        theme.style_widget(
            self.search,
            "QLineEdit { background:@hover; border:none; border-radius:8px;"
            " padding:0 10px; color:@ink; font-size:13px; }")
        self.search.textChanged.connect(self.filter_rows)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setAutoFillBackground(False)
        rows_layout = QVBoxLayout(content)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        rows_layout.setSpacing(ui_px(SKILL_ROW_GAP))
        self.rows = []
        for entry in skills:
            row = SkillRow(entry["name"], entry.get("detail", ""), entry["callback"], self,
                           content_width=self._content_width, active=entry.get("active", False),
                           on_pick=self._pick)
            self.rows.append(row)
            rows_layout.addWidget(row)
        rows_layout.addStretch(1)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)

        self.actions = []
        if install is not None or manage is not None:
            layout.addWidget(AddMenuRule(self))
            if install is not None:
                self.actions.append(self._action("从本地添加技能", "+", install))
            if manage is not None:
                self.actions.append(self._action("管理技能", "◎", manage))
            for row in self.actions:
                layout.addWidget(row)
        self._sync_heading()
        self._sync_list_height()

    def _action(self, title, glyph, callback):
        return SkillRow(title, "", callback, self, content_width=self._content_width, glyph=glyph)

    def filter_rows(self, text):
        needle = text.strip().casefold()
        for row in self.rows:
            # 名称与描述都参与匹配：只背得出"图像处理"这种描述词的用户，
            # 也应该能把 buddy-image-processing 筛出来。
            haystack = f"{row.title} {row.detail}".casefold()
            row.setVisible(not needle or needle in haystack)
        self._sync_list_height()

    def _sync_list_height(self):
        visible = [row for row in self.rows if not row.isHidden()]
        total = sum(row.height() for row in visible)
        total += round(ui_px(SKILL_ROW_GAP) * max(0, len(visible) - 1))
        floor = ui_px(ADD_ROW_HEIGHT) if visible else ui_px(28)
        self.scroll.setFixedHeight(min(self._max_list_height, max(floor, total)))
        # `adjustSize()` 只按 sizeHint 增宽增高，过滤后要收回来得自己重设高度：
        # 否则卡片保留上一次的尺寸，列表下面挂一块空白。
        self.layout().activate()
        self.setFixedHeight(self.layout().sizeHint().height())

    def enabled_rows(self):
        return [row for row in [*self.rows, *self.actions]
                if not row.isHidden() and row.isEnabled()]

    def choose(self, callback):
        self.close()
        callback()

    def _pick(self, row, callback):
        """技能行：就地翻转，面板不收起。

        装技能很少只装一个——关掉面板再开一次是白白打断。勾选态本身就是
        回执，所以这里不再弹提示条：浮层上再叠一条反而挡住下一行。
        `callback` 返回真实状态（预算不够时激活会失败），面板以它为准。
        """
        wanted = not row.active
        typing = self.search.hasFocus()
        result = callback(wanted)
        row.active = wanted if result is None else bool(result)
        row.update()
        self._sync_heading()
        # 正在搜索框里筛技能的人，点一行只是想装它：焦点别被按钮抢走，
        # 不然接着敲的两个字就落进空气里了。键盘上下选行时搜索框本来没有
        # 焦点，这里自然也不会把焦点环从那一行挪开。
        if typing:
            self.search.setFocus(Qt.FocusReason.OtherFocusReason)

    def active_count(self):
        return sum(1 for row in self.rows if row.active)

    def _sync_heading(self):
        count = self.active_count()
        self.heading.setText(
            self._heading_base if not count else f"{self._heading_base} · 已激活 {count}")

    def notify_closed(self):
        if self._close_notified:
            return
        self._close_notified = True
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.notify_closed()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        # 行高是按真实宽度量的；真实宽度要进了布局才拿得到，所以这里补一次
        # 复量，否则构造期按兜底宽度算出来的行高会多留或少留一两行。
        for row in self.rows:
            row.setFixedHeight(row.preferred_height())
        self._sync_list_height()
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in {Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Escape}:
                self.keyPressEvent(event)
                return True
            if key in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                # 回车进搜索结果里的第一条：多条不猜用户想要哪条是空想——
                # 列表里永远有"最上面那条"，和鼠标点第一行是同一个结果。
                rows = [row for row in self.rows if not row.isHidden()]
                if rows:
                    rows[0].click()
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((index for index, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            if rows[target] in self.rows:
                self.scroll.ensureWidgetVisible(rows[target])
            event.accept()
            return
        super().keyPressEvent(event)


# ── 连接器面板 ──────────────────────────────────────────────────
#
# 参考稿（WorkBuddy，2026-11-17）与技能面板同一形态：顶部搜索框、一列
# 「徽标 + 名称 + 行尾动作」的条目、底部一个管理动作。差别在行尾那枚动作是
# **可以就地翻转的开关**（连接/断开），点行本身则进配置——所以行被切成两个
# 命中区，见 `ConnectorRow._switch_rect`。
#
# 行只有一行文字：外部服务的启动命令往往很长，塞进 460 宽的卡里只能截成
# 「npx -y @modelcontext…」，读不出是哪个服务。完整命令留在 tooltip 里。
CONNECTOR_CARD_WIDTH = 460
CONNECTOR_CARD_MIN_WIDTH = 380
CONNECTOR_LIST_MAX_HEIGHT = 336
CONNECTOR_ROW_GAP = 2
CONNECTOR_ROW_HEIGHT = 38
CONNECTOR_BADGE_SIZE = 22
# 行尾开关：iOS 比例（宽 ≈ 1.7 × 高）的胶囊轨 + 白钮，尺寸固定——以前那枚
# 「已启用 / 启用」文字胶囊的宽度跟着字走，中英混排时行尾参差不齐。
CONNECTOR_SWITCH_WIDTH = 34
CONNECTOR_SWITCH_HEIGHT = 20
# 右缘内缩与左侧徽标对称（徽标也压在 10px 上）。
CONNECTOR_SWITCH_INSET = 10

# 状态的文字口径：只进 tooltip / 无障碍描述，屏幕上画的是开关本身。
_CONNECTOR_STATE_TEXT = {True: "已启用", False: "已停用"}


class ConnectorRow(QPushButton):
    """一个连接器：徽标 + 名称 + 行尾开关。

    两个命中区：点行尾的开关只做启用/停用（就地翻转，面板不关）；点行其它
    位置进配置窗。把两件事压在同一个 `clicked` 上会变成"点哪儿都在切状态"，
    想改地址的人会先把服务关掉。
    """

    def __init__(self, entry, parent, *, content_width=0, on_toggle=None, on_edit=None):
        super().__init__(parent)
        # 原始条目留着：开关回调要按来源决定写哪一层配置，面板不该替调用方猜。
        self.entry = entry
        self.name = entry["name"]
        self.detail = entry.get("detail", "")
        self.origin_label = entry.get("origin_label", "")
        self.status = entry.get("status", "")
        self.enabled = bool(entry.get("enabled", True))
        self.tone = entry.get("tone", "muted")
        self.title_font = popup_font(14, 500)
        self.setFont(self.title_font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(self.name)
        self.setAccessibleDescription(self._tip_text())
        self.setToolTip(self._tip_text())
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        set_ui_height(self, CONNECTOR_ROW_HEIGHT)
        self._content_width = content_width
        self._on_toggle = on_toggle
        self._on_edit = on_edit
        # 指针压在开关上时提亮轨道：这行有两个动作，得让人看出"这一小块"才是开关。
        self._hover_switch = False
        self.setMouseTracking(True)
        self.setFixedHeight(ui_px(CONNECTOR_ROW_HEIGHT))

    def _tip_text(self):
        lines = [self.name]
        detail = f"{self.origin_label} · {self.detail}" if self.origin_label else self.detail
        if detail:
            lines.append(detail)
        if self.status:
            lines.append("状态：" + self.status)
        else:
            lines.append("当前：" + self.state_text())
        lines.append("点右侧开关切换启用 · 点行其它位置配置")
        return "\n".join(lines)

    def state_text(self):
        return _CONNECTOR_STATE_TEXT[self.enabled]

    def _switch_rect(self) -> QRectF:
        """行尾开关的矩形；绘制与命中用同一个函数，不会错位。"""
        width = ui_px(CONNECTOR_SWITCH_WIDTH)
        height = ui_px(CONNECTOR_SWITCH_HEIGHT)
        right = self.width() - ui_px(CONNECTOR_SWITCH_INSET)
        return QRectF(right - width, (self.height() - height) / 2, width, height)

    def _hover_area(self) -> QRectF:
        """悬停高亮的命中范围：比轨道四周各宽出几像素，贴边也不算走空。"""
        return self._switch_rect().adjusted(-4, -7, 4, 7)

    def mouseMoveEvent(self, event):
        hover = self._hover_area().contains(event.position())
        if hover != self._hover_switch:
            self._hover_switch = hover
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hover_switch:
            self._hover_switch = False
            self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            inside_switch = self._switch_rect().contains(event.position())
            handler = self._on_toggle if inside_switch else self._on_edit
            if handler is not None:
                handler(self)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            if self.underMouse() or self.hasFocus():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            if self.hasFocus() and getattr(self.parentWidget(), "keyboard_focus", False):
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)

            badge = ui_px(CONNECTOR_BADGE_SIZE)
            badge_y = (self.height() - badge) / 2
            foreground, background = _skill_badge_colors(self.name)
            painter.setPen(Qt.PenStyle.NoPen)
            # 停用的条目把徽标压成灰底：列表里一眼分得开"在用"和"挂着"。
            painter.setBrush(background if self.enabled else theme.token_color("hover"))
            painter.drawRoundedRect(QRectF(10, badge_y, badge, badge), 6, 6)
            painter.setFont(popup_font(12, 600))
            painter.setPen(foreground if self.enabled else theme.token_color("faint"))
            typography.draw_text_centred(
                painter, QRectF(10, badge_y, badge, badge), (self.name[:1] or "?").upper(),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter)

            switch = self._switch_rect()
            left = 10 + badge + 10
            title_width = max(1.0, switch.left() - left - 10)
            painter.setFont(self.title_font)
            painter.setPen(theme.token_color("ink" if self.enabled else "muted"))
            typography.draw_text_centred(
                painter, QRectF(left, 0, title_width, self.height()),
                elide(self.name, self.title_font, title_width))

            # 开关：iOS 式绿轨白钮，关掉是中性灰轨白钮。几何与配色都在
            # theme.paint_switch 里，改尺寸/圆角/钮径只动那一处。
            theme.paint_switch(painter, switch, self.enabled, hover=self._hover_switch)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            if self._on_edit is not None:
                self._on_edit(self)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Space:
            if self._on_toggle is not None:
                self._on_toggle(self)
            event.accept()
            return
        parent = self.parentWidget()
        if parent is not None:
            parent.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class ConnectorPanel(GlassPopup):
    """连接器面板：搜索 + 可滚动列表 + 底部「添加连接器」。

    `entries` 每项：``name`` / ``detail``（启动命令或地址）/ ``status`` /
    ``enabled`` / ``on_toggle`` / ``on_edit``。开关与编辑都走调用方给的
    回调：面板只负责画和翻转，不碰配置——写盘失败时它拿不到原因，状态还
    会停在"已启用"上。调用方按返回值调 `set_enabled` 回填真实状态。
    """

    corner_radius = 12
    on_close = None
    _close_notified = False
    keyboard_focus = False

    def __init__(self, owner, entries, width=None, *, heading="连接器", add=None,
                 on_close=None, max_list_height=None, empty_hint=""):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        self._close_notified = False
        self.keyboard_focus = False
        self._max_list_height = min(ui_px(CONNECTOR_LIST_MAX_HEIGHT),
                                    int(max_list_height) if max_list_height else 10**6)
        limit = ui_px(CONNECTOR_CARD_WIDTH)
        requested = (limit if width is None
                     else max(ui_px(CONNECTOR_CARD_MIN_WIDTH), min(int(width), limit)))
        self.setFixedWidth(requested)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        self._content_width = requested - 2 * inset - 12
        layout = QVBoxLayout(self)
        layout.setContentsMargins(inset, POPUP_MARGIN + 6, inset, POPUP_MARGIN + 6)
        layout.setSpacing(4)

        self._heading_base = heading
        self.heading = label(heading, "muted")
        self.heading.setContentsMargins(3, 0, 0, 0)
        theme.style_widget(self.heading, "color:@muted; font-size:13px;")
        set_ui_height(self.heading, 20)
        layout.addWidget(self.heading)

        self.search = QLineEdit(self)
        self.search.setPlaceholderText("搜索连接器")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedHeight(ui_px(32))
        theme.style_widget(
            self.search,
            "QLineEdit { background:@hover; border:none; border-radius:8px;"
            " padding:0 10px; color:@ink; font-size:13px; }")
        self.search.textChanged.connect(self.filter_rows)
        self.search.installEventFilter(self)
        layout.addWidget(self.search)

        self.scroll = QScrollArea(self)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setAutoFillBackground(False)
        rows_layout = QVBoxLayout(content)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        rows_layout.setSpacing(ui_px(CONNECTOR_ROW_GAP))
        self.rows = []
        for entry in entries:
            row = ConnectorRow(entry, self, content_width=self._content_width,
                               on_toggle=entry.get("on_toggle"), on_edit=entry.get("on_edit"))
            self.rows.append(row)
            rows_layout.addWidget(row)
        if not self.rows and empty_hint:
            hint = SkillRow("尚未连接任何外部工具", empty_hint, lambda: None, self,
                            content_width=self._content_width, glyph="+")
            hint.setEnabled(False)
            self.rows.append(hint)
            rows_layout.addWidget(hint)
        rows_layout.addStretch(1)
        self.scroll.setWidget(content)
        layout.addWidget(self.scroll)

        self.actions = []
        if add is not None:
            layout.addWidget(AddMenuRule(self))
            self.actions.append(self._action("添加连接器", "+", add))
            for row in self.actions:
                layout.addWidget(row)
        self._sync_heading()
        self._sync_list_height()

    def _action(self, title, glyph, callback):
        return SkillRow(title, "", callback, self, content_width=self._content_width, glyph=glyph)

    def connector_rows(self):
        return [row for row in self.rows if isinstance(row, ConnectorRow)]

    def filter_rows(self, text):
        needle = text.strip().casefold()
        for row in self.connector_rows():
            haystack = f"{row.name} {row.detail} {row.origin_label} {row.status}".casefold()
            row.setVisible(not needle or needle in haystack)
        self._sync_list_height()

    def _sync_list_height(self):
        visible = [row for row in self.rows if not row.isHidden()]
        total = sum(row.height() for row in visible)
        total += round(ui_px(CONNECTOR_ROW_GAP) * max(0, len(visible) - 1))
        floor = ui_px(ADD_ROW_HEIGHT) if visible else ui_px(28)
        self.scroll.setFixedHeight(min(self._max_list_height, max(floor, total)))
        self.layout().activate()
        self.setFixedHeight(self.layout().sizeHint().height())

    def set_enabled(self, name, enabled, *, status=None):
        """按写盘结果回填开关：面板不自己假设写成功了。"""
        for row in self.connector_rows():
            if row.name != name:
                continue
            row.enabled = bool(enabled)
            if status is not None:
                row.status = status
            row.setToolTip(row._tip_text())
            row.setAccessibleDescription(row._tip_text())
            row.update()
        self._sync_heading()

    def enabled_count(self):
        return sum(1 for row in self.connector_rows() if row.enabled)

    def _sync_heading(self):
        total = len(self.connector_rows())
        if not total:
            self.heading.setText(self._heading_base)
            return
        self.heading.setText(f"{self._heading_base} · {self.enabled_count()}/{total} 个已启用")

    def enabled_rows(self):
        return [row for row in [*self.rows, *self.actions]
                if not row.isHidden() and row.isEnabled()]

    def choose(self, callback):
        self.close()
        callback()

    def notify_closed(self):
        if self._close_notified:
            return
        self._close_notified = True
        if self.on_close is not None:
            self.on_close()

    def closeEvent(self, event):
        self.notify_closed()
        super().closeEvent(event)

    def hideEvent(self, event):
        self.notify_closed()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        self._sync_list_height()
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key in {Qt.Key.Key_Down, Qt.Key.Key_Up, Qt.Key.Key_Escape}:
                self.keyPressEvent(event)
                return True
            if key in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                # 回车进搜索结果里的第一条的**配置**（不是开关）：搜索的人是想
                # 找到某个服务再改它，回车直接把它停掉就太过了。
                rows = [row for row in self.connector_rows() if not row.isHidden()]
                if rows and rows[0]._on_edit is not None:
                    rows[0]._on_edit(rows[0])
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.close()
            return
        rows = self.enabled_rows()
        if not rows:
            super().keyPressEvent(event)
            return
        if key in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End}:
            self.keyboard_focus = True
            current = next((index for index, row in enumerate(rows) if row.hasFocus()), -1)
            if key == Qt.Key.Key_Home:
                target = 0
            elif key == Qt.Key.Key_End:
                target = len(rows) - 1
            elif current < 0:
                target = 0 if key == Qt.Key.Key_Down else len(rows) - 1
            else:
                target = (current + (1 if key == Qt.Key.Key_Down else -1)) % len(rows)
            rows[target].setFocus()
            if rows[target] in self.rows:
                self.scroll.ensureWidgetVisible(rows[target])
            event.accept()
            return
        super().keyPressEvent(event)


class MenuRow(QPushButton):
    """菜单行：勾选态在右侧自绘对勾。

    `QPushButton` 只有一个左图标，勾不能走 `setIcon`（会顶掉左边那个类型图标），
    所以背景和文字交给 QSS 画，勾在这一层补。
    """

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.isChecked():
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(theme.token_color('ink_soft'), 1.7)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            right, middle = self.width()-13, self.height()/2
            path = QPainterPath()
            path.moveTo(right-9.5, middle+.4)
            path.lineTo(right-6.4, middle+3.5)
            path.lineTo(right-1.2, middle-3.2)
            painter.drawPath(path)


class GlassSessionPopup(GlassAddPopup):
    # 灰底（行的悬停/焦点底色）要"比白卡小一圈"才好看：34 高 + 6px 内缩时灰块几乎
    # 糊满整张白卡，用户连提两次「灰底可以小点」。行高 28、四周留白 10px——灰块
    # 明显缩进白卡内沿，白边读起来像画框，文字上下仍各有 7px 余量不至于挤。
    ROW_HEIGHT = 28
    INSET = 10

    def __init__(self, owner, actions, width=216):
        """`actions` 每项三种写法：

        * `(标题, 回调)`——最常用，`(None, None)` 是分隔线；
        * 字典——`title` + 可选 `callback` / `icon` / `enabled` / `checked` / `info`，
          文件预览那种"带图标、有禁用项、有勾选态、还有一行只读信息"的菜单用；
        * 两种可以混着写。
        """
        GlassPopup.__init__(self, owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setFixedWidth(ui_px(width))
        layout = QVBoxLayout(self)
        inset = POPUP_MARGIN + self.INSET
        layout.setContentsMargins(inset, inset, inset, inset)
        layout.setSpacing(3)
        self.rows = []
        for entry in actions:
            if isinstance(entry, dict):
                self._add_entry(layout, entry)
                continue
            title, callback = entry
            if title is None:
                self._add_rule(layout)
                continue
            self._add_row(layout, title, callback)
        self.adjustSize()

    def _add_rule(self, layout):
        """分组线：一条 1px 的 `divider`，上下各留 4px。

        以前用 `@hairline`——那是"比卡面更深"的分隔缝色，深色档下卡面 #2c2c2e、
        hairline #232325，比卡面还暗，压上去等于没画，整张弹窗读成一整块（用户
        2026-11-02 截图）。分组线要**比卡面亮**才读得出层次，所以单独取 `divider`。
        上下再加 4px：只靠 3px 的行距，线会贴着上下两行的灰底，分组感出不来。
        """
        layout.addSpacing(4)
        rule = QFrame(self)
        rule.setFixedHeight(1)
        theme.style_widget(rule, "background:@divider; border:none;")
        layout.addWidget(rule)
        layout.addSpacing(4)

    def _add_entry(self, layout, entry):
        if entry.get('info'):
            info = label(entry['title'], 'muted')
            info.setFixedHeight(24)
            info.setContentsMargins(12, 0, 12, 0)
            theme.style_widget(info, "color:@muted; font-size:13px;")
            layout.addWidget(info)
            return
        self._add_row(layout, entry['title'], entry.get('callback'), icon=entry.get('icon'),
                      enabled=entry.get('enabled', True), checked=entry.get('checked'),
                      danger=entry.get('danger', False))

    def _add_row(self, layout, title, callback, icon=None, enabled=True, checked=None,
                 danger=False):
        row = MenuRow(title, self)
        set_ui_height(row, self.ROW_HEIGHT)
        row.setFont(control_font(14))
        row.setCursor(Qt.CursorShape.PointingHandCursor)
        # 删除/移除这类不可逆动作统一红字：菜单里最容易被误点的一项，颜色是
        # 唯一来得及的提示。悬停底色同步换成淡红，和普通项的灰底区分开。
        # 追加在 `MENU_ROW_STYLE` 之后——同优先级下后写的规则生效。
        style = MENU_ROW_STYLE
        if danger:
            style += ("QPushButton { color: @danger_ink; }\n"
                      "QPushButton:hover, QPushButton:focus { background: @danger_soft; }\n"
                      "QPushButton:disabled { color: @faint; }\n")
        theme.style_widget(row, style)
        if icon is not None:
            row.setIcon(icon)
            row.setIconSize(QSize(16, 16))
        if checked is not None:
            row.setCheckable(True)
            row.setChecked(bool(checked))
        row.setEnabled(bool(enabled))
        if callback is not None:
            row.clicked.connect(lambda _checked=False, fn=callback: self.choose(fn))
        layout.addWidget(row)
        self.rows.append(row)
        return row

    def closeEvent(self, event):
        # 顶栏菜单的锚点状态记在窗口上（`_topbar_menu` 每次重新登记），收起时
        # 一并清掉——留着已销毁的包装对象会让锚点永远开不出菜单。
        parent = self.parentWidget()
        owner = parent.window() if parent is not None else None
        try:
            if owner is not None and getattr(owner, "_topbar_popup", None) is self:
                owner._topbar_popup = None
        except RuntimeError:      # 窗口已经销毁，没有残留可清
            pass
        super().closeEvent(event)


class GlassSelector(KeyboardFocusMixin, HoverSuppressionMixin, QPushButton):
    currentIndexChanged = Signal(int)

    def __init__(self, heading):
        super().__init__()
        self.heading = heading
        self.hover_tip = {
            "工具权限": "更改权限",
            "选择模型": "更改模型",
            "能力模式": "更改能力模式",
        }.get(heading, heading)
        self.items = []
        self._current = -1
        self._icon = ""
        self.compact = False
        self.popup = None
        self._chevron = ChevronAnimator(self)
        self._chevron.changed.connect(self.update)
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(heading)
        # 气泡固定在胶囊**正上方**（用户给的参考图四）。不写这一句的话走默认规则
        # （下半部弹上方），结果是同一件事——但显式声明让"这个组件固定在哪儿"变成
        # 代码里读得出来的事实，而不是靠锚点位置倒推出来的巧合。
        self.setProperty(TIP_SIDE_PROPERTY, "above")
        self.clicked.connect(self.showPopup)
        # 「再点一次就收起」交给 PopupToggle：键盘/重放/直接投递三种路径行为一致。
        self.popup_toggle = PopupToggle.attach(
            self, lambda: popup_open(self.popup), self._dismiss_popup)

    def _dismiss_popup(self):
        if self.popup is not None:
            self.popup.close()

    def addItem(self, title, data=None, description="", icon="", short=""):
        """登记一个候选项。`short` 是折叠态胶囊上的短名，缺省与标题相同。"""
        self.items.append((title, data, description, icon, short or title))
        if self._current < 0:
            self.setCurrentIndex(0)

    def count(self):
        return len(self.items)

    def currentIndex(self):
        return self._current

    def currentData(self):
        return self.items[self._current][1] if self._current >= 0 else None

    def itemData(self, index):
        return self.items[index][1]

    def clear(self):
        """Drop every item so the selector can be refilled.

        Used when the workspace changes and the provider list is rebuilt.
        """
        if self.popup is not None:
            self.popup.close()
            self.popup = None
        self.items.clear()
        self._current = -1
        self._icon = ""
        self.setText("")
        self.setToolTip("")
        self.setAccessibleDescription("")
        self.updateGeometry()
        self.update()

    def setCurrentIndex(self, index):
        if not 0 <= index < len(self.items) or index == self._current:
            return
        self._current = index
        title, _data, description, icon, short = self.items[index]
        self._icon = icon
        self.setText(short)
        self._update_selection_tip()
        self.updateGeometry()
        self.update()
        self.currentIndexChanged.emit(index)

    def set_compact(self, compact):
        """Change presentation without changing selection or popup behavior."""
        compact = bool(compact)
        if compact == self.compact:
            return
        self.compact = compact
        self._update_selection_tip()
        self.updateGeometry()
        self.update()

    def _selection_summary(self):
        return self.text()

    def _update_selection_tip(self):
        summary = self._selection_summary()
        self.setToolTip(f"{self.hover_tip}：{summary}" if self.compact and summary else self.hover_tip)
        self.setAccessibleDescription(summary)

    def sizeHint(self):
        return QSize(32, 32) if self.compact else self.expanded_size_hint()

    def expanded_size_hint(self):
        """Measure labels independently of the current responsive state."""
        if self.property("composerFlat"):
            # 宽度用实际绘制字体（14px）计算，和 paintEvent 保持一致；否则
            # sizeHint 多出来的几十像素会全部堆在文字右边，看起来像没对齐。
            font = ui_font(14, 500)
            text = round(QFontMetricsF(font).horizontalAdvance(self.text()))
            icon = FLAT_SELECTOR_ICON + FLAT_SELECTOR_ICON_GAP if self._icon else 0
            if self.property("composerSuffix"):
                # 能力档位是模型名后的灰色后缀：不画箭头，左右留白对称。
                extra = FLAT_SELECTOR_PAD * 2
                minimum = 56
            elif self.property("hideArrow"):
                extra = FLAT_SELECTOR_PAD * 2 + icon
                minimum = 85
            else:
                extra = FLAT_SELECTOR_PAD * 2 + icon + FLAT_SELECTOR_ARROW
                minimum = 85
            return QSize(min(300, max(minimum, text + extra + FLAT_SELECTOR_SLACK)), 30)
        # 带图标时左侧要多留图标与间距；箭头那侧本来就含在余量里。
        extra = 66 if self._icon else 44
        return QSize(min(300, max(85, self.fontMetrics().horizontalAdvance(self.text()) + extra)), 30)

    @Property(float)
    def arrowAngle(self):
        return self._chevron.angle

    def _set_popup_open(self, is_open):
        self._chevron.set_open(is_open)

    def paintEvent(self, event):
        """Selectors share the editing surface semantic palette."""
        self._paint_selector(event)

    def _paint_selector(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            flat = bool(self.property("composerFlat"))
            suffix = bool(self.property("composerSuffix"))
            hover = not self._hover_suppressed and self.underMouse()
            active = hover or self.paints_keyboard_focus() or self.popup is not None
            if not flat:
                paint_lens(painter, self.rect(), 8, strength=1.08 if hover else .94,
                           hover=self.paints_keyboard_focus())
            elif active:
                # 参考图的工具栏是裸文字/裸图标：静止时不画胶囊底，只留悬停反馈。
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                painter.drawRoundedRect(area, area.height()/2, area.height()/2)
            # 带图标的选择器（权限档位）只在「完全访问权限」档走强调色，与弹层规则一致；
            # 其余档位普通黑，避免用户误以为橙=选中态。
            # 回复期间禁用切换仅锁定操作，当前权限档位的强调色仍需保留。
            accent = self.currentData() == "bypassPermissions"
            hide_arrow = bool(self.property("hideArrow"))
            label_font = ui_font(14, 500)
            painter.setFont(label_font)
            metrics = QFontMetricsF(label_font)
            if accent:
                ink = theme.color(theme.accent())
            elif suffix or self.property("mutedLabel"):
                ink = theme.token_color("ink_soft" if active else "muted")
            else:
                ink = theme.token_color("ink" if self.isEnabled() else "muted")
            painter.setPen(ink)

            if self.compact:
                if self._icon:
                    painter.drawPixmap((self.width() - FLAT_SELECTOR_ICON) // 2,
                                       (self.height() - FLAT_SELECTOR_ICON) // 2,
                                       permission_icon(self._icon, ink.name(), FLAT_SELECTOR_ICON,
                                                       dpr=self.devicePixelRatioF()))
                return

            icon_space = FLAT_SELECTOR_ICON + FLAT_SELECTOR_ICON_GAP if self._icon else 0
            arrow_space = 0 if (suffix or hide_arrow) else FLAT_SELECTOR_ARROW
            if flat:
                # 先在可用的文字宽度里做省略，再把「图标 + 文字」这个整体
                # 放进胶囊中央。短标签（如「均匀」）不会再被挤到左边。
                available = self.width() - FLAT_SELECTOR_PAD * 2 - icon_space - arrow_space
                text = elide(self.text(), label_font, available)
                shown = metrics.horizontalAdvance(text)
                if suffix:
                    if self._icon:
                        group = icon_space + shown
                        icon_left = max(FLAT_SELECTOR_PAD, round((self.width() - group) / 2))
                        text_left = icon_left + icon_space
                    else:
                        icon_left = text_left = max(FLAT_SELECTOR_PAD, round((self.width() - shown) / 2))
                    text_width = self.width() - text_left
                elif hide_arrow:
                    group = icon_space + shown
                    icon_left = max(FLAT_SELECTOR_PAD, round((self.width() - group) / 2))
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left
                else:
                    icon_left = FLAT_SELECTOR_PAD
                    text_left = icon_left + icon_space
                    text_width = self.width() - text_left - FLAT_SELECTOR_PAD - arrow_space
            else:
                left = 4 if suffix else 6
                icon_left = left
                if self._icon:
                    left += 22
                trailing = 4 if suffix else 6 if hide_arrow else 22
                text_left = left
                text_width = self.width() - left - trailing
                text = elide(self.text(), label_font, text_width)
            if self._icon:
                painter.drawPixmap(icon_left, (self.height() - FLAT_SELECTOR_ICON) // 2,
                                   permission_icon(self._icon,
                                                   theme.accent() if accent else theme.token("muted"),
                                                   FLAT_SELECTOR_ICON, dpr=self.devicePixelRatioF()))
            typography.draw_text_centred(painter, QRectF(text_left, 0, max(1, text_width), self.height()), text)
            if suffix or hide_arrow:
                return
            x = self.width() - FLAT_SELECTOR_PAD - 5 if flat else self.width() - 13
            y = self.height() / 2
            from codepulse.desktop.theme.desktop_ui import draw_chevron

            draw_chevron(painter, QPointF(x, y), size=3.2,
                         color=theme.token_color("faint"), direction="down",
                         angle=self._chevron.angle)

    def _create_popup(self):
        return GlassChoicePopup(self)

    def showPopup(self):
        if not self.isEnabled() or not self.items:
            return
        if self.popup is not None:
            self.popup.close()
            return
        self.popup = self._create_popup()
        anchor = self.mapToGlobal(QPoint(0, 0))
        available = self.screen().availableGeometry()
        x = anchor.x() if self.heading == "工具权限" else anchor.x()+self.width()-self.popup.width()
        x = max(available.left()+8, min(x, available.right()-self.popup.width()-8))
        y = anchor.y()-self.popup.height()-8
        if y < available.top()+8:
            y = anchor.y()+self.height()+8
        y = max(available.top()+8, min(y, available.bottom()-self.popup.height()-8))
        self.popup.move(x, y)
        self.popup.show()
        self._set_popup_open(True)

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            self.showPopup()
        else:
            super().keyPressEvent(event)

    def changeEvent(self, event):
        if not self.isEnabled() and self.popup is not None:
            self.popup.close()
        super().changeEvent(event)

