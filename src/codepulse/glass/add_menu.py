"""Attachment and action menu rows and popup."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QCursor, QFontMetricsF, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QPushButton, QSizePolicy, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_typography import set_ui_height, ui_px
from codepulse.desktop.theme.desktop_popup import popup_font, POPUP_MARGIN
from codepulse.desktop.theme.desktop_ui import elide
from .surface import label

from .control_panels import GlassPopup


# ── 「添加」菜单 ────────────────────────────────────────────────
#
# 参考稿（2026-11-16）是一张**紧凑卡**：顶上只有一行 muted 的「添加」当分组
# 标签，下面几段「＋ 标题」。它不用分隔线与分组块，靠留白和色阶分段，强调色只
# 出现在段首那个「＋」上。
#
# 2026-11-20 晚之后行里是「图案 标题」：段首蓝色「＋」撤掉（用户对着录屏定的），
# 图案站到行首当标识。右侧那列灰色说明（「图片、PDF、Word、Excel」「进入或退出
# 计划模式」）用户更早明确不要——它们是每行都在重复同一件事的解释性文字，把一张
# 动作菜单读成了一页说明。原来的说明文本没有删，降级成 tooltip 与无障碍描述：
# 禁用行为什么禁用、连接器有几条，悬停时才说。
#
# 没有说明列以后宽度改成**贴内容**：卡宽 = 最长标题 + 图标列 + 两侧留白，只在
# [ADD_CARD_MIN_WIDTH, ADD_CARD_WIDTH] 之间夹一次。仍是浮层而不是输入区的延伸，
# 长文件名（引用列表）最多撑到上限后被省略。
ADD_CARD_WIDTH = 264
ADD_CARD_MIN_WIDTH = 148
ADD_ROW_HEIGHT = 28
# 行块（悬停/焦点底色）相对卡内沿的额外内缩：灰块要比卡片小一圈才读成"行"。
ADD_ROW_INSET = 4
ADD_ROW_RADIUS = 7
# 行首图案列的列宽，以及它到标题的间距。2026-11-20 晚定稿：段首加号整列撤掉
# ——图案自己就是"这行是什么"的标识（模板 menu-item 的 icon+gap 同款节奏），
# 动作语义交给悬停/按下反馈，行内不再画「＋」。
ADD_GLYPH_COLUMN = 16
ADD_GLYPH_GAP = 8
ADD_GLYPH_SIZE = 14
ADD_GLYPH_STROKE = 1.4
# 标题右侧的留白（没有说明列了，这段就是纯留白）；有状态点/箭头再让出一格。
ADD_TITLE_PAD = 10
ADD_STATE_DOT = 10
# 行尾那枚「›」：**有下一层的行才画**（技能、连接器）。它是"点开还有东西"的唯一
# 提示——2026-11-20 用户按参考稿定下的形态：父卡留在原地，子面板贴着它右侧展开。
ADD_CHEVRON_WIDTH = 12
ADD_CHEVRON_HEIGHT = 8
# 父卡与子卡之间（卡面到卡面）的缝：比行内缩大一档，两张卡才读成"两级"而不是
# 一张被切开的宽卡。摆放算法在 `desktop_glass._submenu_origin`。
ADD_SUBMENU_GAP = 8
# 分组线的上下留白：比行内距大一档，菜单才读成"几段"而不是"一串"。
ADD_RULE_MARGIN = 3
ADD_RULE_HEIGHT = 1 + 2 * ADD_RULE_MARGIN


class AddMenuRule(QWidget):
    """段与段之间的细分隔线：只画一条 hairline，不参与命中与焦点。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        set_ui_height(self, ADD_RULE_HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event):
        from codepulse.desktop.theme.desktop_ui import draw_hairline
        with QPainter(self) as painter:
            draw_hairline(painter, 12, self.height() / 2, self.width() - 12,
                          color=theme.token("hairline"))


def add_glyph_path(name):
    """「添加」菜单的行内图案，统一在 16×16 设计盒里定义，绘制时按行高等比缩放。

    2026-11-20 对齐原型的线性小图标（lucide 风格：stroke 1.75 档、圆角端点，
    这里按 16 盒折算成 1.4）。只登记六个行名；画不出的返回 `None`，调用方
    跳过——行保持「只有加号」，不会画出一个空壳。
    """
    path = QPainterPath()
    if name == "file":
        # 文档：一张竖页 + 右上折角。旧版回形针三道折返线在 16px 下笔画粘连
        # （2026-11-20 用户截图"乱线团"），换成一笔轮廓 + 一笔折痕——页角折起
        # 是"文件"最直白的写法，四个切角靠 1.4 圆头笔自然收圆。
        path.moveTo(9.8, 1.8)           # 折角起点（顶边）
        path.lineTo(4.6, 1.8)           # 顶边
        path.lineTo(3.2, 3.2)           # 左上切角
        path.lineTo(3.2, 12.8)          # 左边
        path.lineTo(4.6, 14.2)          # 左下切角
        path.lineTo(11.4, 14.2)         # 底边
        path.lineTo(12.8, 12.8)         # 右下切角
        path.lineTo(12.8, 4.8)          # 右边上行到折角底
        path.lineTo(9.8, 1.8)           # 折角斜边，闭合
        path.moveTo(9.8, 1.8)           # 折痕
        path.lineTo(9.8, 4.8)
        path.lineTo(12.8, 4.8)
    elif name == "goal":
        # 靶心：外环 + 内环 + 实心圆点。
        path.addEllipse(QRectF(1.8, 1.8, 12.4, 12.4))
        path.addEllipse(QRectF(5.4, 5.4, 5.2, 5.2))
        path.addEllipse(QRectF(7.1, 7.1, 1.8, 1.8))
    elif name == "plan":
        # 清单：圆角卡片 + 三行渐短的字。
        path.addRoundedRect(QRectF(2.2, 1.8, 11.6, 12.4), 2.4, 2.4)
        path.moveTo(5.2, 5.6)
        path.lineTo(10.8, 5.6)
        path.moveTo(5.2, 8.4)
        path.lineTo(9.2, 8.4)
        path.moveTo(5.2, 11.2)
        path.lineTo(8.0, 11.2)
    elif name == "feedback":
        # 纸飞机：一条机翼折线 + 闭合的机身三角（lucide send）。
        path.moveTo(14.6, 1.4)
        path.lineTo(7.2, 8.8)
        path.moveTo(14.6, 1.4)
        path.lineTo(10.0, 14.6)
        path.lineTo(7.2, 8.8)
        path.lineTo(1.4, 6.0)
        path.closeSubpath()
    elif name == "skill":
        # 星芒：一大一小两枚四角星，凹边用三次贝塞尔收腰（lucide sparkle）。
        path.moveTo(6.5, 2.0)
        path.cubicTo(6.9, 4.6, 8.4, 6.1, 11.0, 6.5)
        path.cubicTo(8.4, 6.9, 6.9, 8.4, 6.5, 11.0)
        path.cubicTo(6.1, 8.4, 4.6, 6.9, 2.0, 6.5)
        path.cubicTo(4.6, 6.1, 6.1, 4.6, 6.5, 2.0)
        path.moveTo(11.5, 9.0)
        path.cubicTo(11.8, 10.7, 12.3, 11.2, 14.0, 11.5)
        path.cubicTo(12.3, 11.8, 11.8, 12.3, 11.5, 14.0)
        path.cubicTo(11.2, 12.3, 10.7, 11.8, 9.0, 11.5)
        path.cubicTo(10.7, 11.2, 11.2, 10.7, 11.5, 9.0)
    elif name == "connector":
        # 链环：左右两枚相扣的圆环。旧版 link-2（两枚 C 勾 + 横杠）在 16px 下
        # 笔画挤成一团读成字母（2026-11-20 用户截图"HD"）；圆环是链条最直白的
        # 写法，两枚交叠 1.6 单位，扣得住也分得开。
        path.addEllipse(QRectF(2.2, 4.7, 6.6, 6.6))    # 左环：中心 (5.5, 8) r3.3
        path.addEllipse(QRectF(7.2, 4.7, 6.6, 6.6))    # 右环：中心 (10.5, 8) r3.3
    else:
        return None
    return path


def _pointer_over(widget) -> bool:
    """指针此刻是否真落在 `widget` 上：按光标几何现算，不读 `underMouse()`。

    「添加」父卡与技能/连接器子卡是两张 Qt::Popup：子卡抓着指针的整段时间里，
    父卡的 enter/leave 事件流被冻结（`desktop_popup.settle_popup_trigger` 的
    文档把这条讲透了），`underMouse()` 就把上一次悬停永远记着——2026-11-21
    录屏里「技能 → 连接器」换卡后「技能」行的灰底不褪，就是它。绘制时直接量
    光标位置，每次重绘自愈；enter/leave 只当重绘触发器用（各行的
    `enterEvent` / `leaveEvent`）。
    """
    return widget.rect().contains(widget.mapFromGlobal(QCursor.pos()))


class GlassAddRow(QPushButton):
    """一行「图案 标题」，行尾可选一枚状态点或一枚箭头。

    背景、行内图案、标题与行尾标记全部自绘：QPushButton 的样式表画不了"标题
    随可用宽度省略"，也画不了行尾那枚状态点。`state="on"` 时行尾点一枚强调色
    圆点——计划模式这类"开着"的状态要回显在入口上，不能只留在工具条的徽标里。
    `submenu=True` 时行尾画「›」：这一行点开的是**下一层**（技能 / 连接器），
    父菜单留在原地，子面板贴着它的右侧展开（参考稿 2026-11-20）。

    2026-11-20 晚定稿：段首那枚蓝色「＋」整列撤掉（用户看视频后明确），图案
    （`add_glyph_path`）自己站到行首当标识。名字没登记的行不画图案，但列宽
    照旧留着——各行标题对齐，不会因为某行缺图案而左右跳。

    构造参数里的 `detail` 不再画在行里（用户 2026-11-16 砍掉了右侧的说明列），
    只作为 tooltip 与无障碍描述：悬停能读到"为什么这一行是灰的"、"连接器有几
    条"，屏幕上则保持一行一个动作。
    """

    def __init__(self, icon, title, english, detail, callback, parent, *,
                 enabled=True, state=None, submenu=False):
        super().__init__(parent)
        self.title, self.english, self.detail = title, english, detail
        self.icon = icon
        self.state = state
        self.submenu = bool(submenu)
        # 子面板正挂在这一行旁边：底色要一直亮着。鼠标此刻早已经在面板里，悬停
        # 态已经掉了——不亮的话用户看不出这张面板是从哪一行长出来的。
        self.open = False
        self._lit_drawn = False
        self.title_font = popup_font(13, 500)
        # `theme.refresh_popup_fonts` 按行内 font 的 pixelSize 重算字号；detail_font
        # 留着是给刷新路径与既有测试用的同一个量（说明文字本身不再绘制）。
        self.detail_font = popup_font(13)
        self.setFont(self.title_font)
        set_ui_height(self, ADD_ROW_HEIGHT)
        # 宽度只能由弹层决定：QPushButton 的 sizeHint 跟着文本走，一条长路径能把
        # 卡片撑得比窗口还宽，标题就再也不会被省略。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.setToolTip(detail)
        self.setEnabled(bool(enabled))
        self.clicked.connect(lambda: parent.choose(callback, self))

    def should_highlight(self, keyboard: bool = False) -> bool:
        """当前这一行是否应点亮底色（真实悬停、对应子卡展开中、或键盘焦点）。"""
        return bool(
            self.isEnabled()
            and (_pointer_over(self) or self.open or (self.hasFocus() and keyboard))
        )

    def _sync_parent_hover(self) -> None:
        sync = getattr(self.parentWidget(), "sync_hover", None)
        if callable(sync):
            sync()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            parent = self.parentWidget()
            if parent is not None and getattr(parent, "keyboard_focus", False):
                parent.keyboard_focus = False
                self._sync_parent_hover()
        super().mousePressEvent(event)

    def enterEvent(self, event):
        # enter/leave 只当重绘触发器：底色画不画由 `_pointer_over` 现算，事件
        # 本身不记状态——子卡抓着指针时它们根本到不了父卡（见 `_pointer_over`）。
        self.update()
        self._sync_parent_hover()
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        if not getattr(self, "_lit_drawn", False) and self.rect().contains(event.position().toPoint()):
            self.update()
            self._sync_parent_hover()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.update()
        self._sync_parent_hover()
        super().leaveEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            block = theme.inside_stroke_rect(painter, self.rect(), 2.0)
            keyboard = getattr(self.parentWidget(), "keyboard_focus", False)
            # 悬停底只认鼠标手势（悬停/子卡挂在本行）；焦点底只认键盘流程——
            # 弹层打开时首行本来就带焦点（showEvent 塞的），2026-11-20 视频里
            # "鼠标不在菜单上「文件」行却亮着"就是它，模板的打开态是全灰的。
            # 悬停走 `_pointer_over` 的几何现算：子卡抓着指针时本行的 leave 被
            # 冻结，`underMouse()` 会把旧悬停一直记着（2026-11-21 录屏）。
            lit = self.should_highlight(keyboard)
            self._lit_drawn = lit
            if lit:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(theme.token_color("hover"))
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            if self.hasFocus() and keyboard:
                # 只有键盘走过来才补一圈内描边：弹层打开时首个可执行行本来就带
                # 焦点，直接画环会让它看起来"已经被选中"，和参考稿的悬停态混淆。
                painter.setPen(QPen(theme.token_color("focus"), 1.0))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(block, ADD_ROW_RADIUS, ADD_ROW_RADIUS)
            enabled = self.isEnabled()
            # 行首图案列（2026-11-20 晚）：加号撤掉，图案自己站到 9 这一列。
            glyph_left = 9.0
            self._paint_glyph(painter, QRectF(glyph_left, 0,
                                              ui_px(ADD_GLYPH_COLUMN), self.height()))
            left = glyph_left + ui_px(ADD_GLYPH_COLUMN) + ui_px(ADD_GLYPH_GAP)
            # 右边距比说明列时期多留一格：标题现在是行里唯一的字，让它贴到内沿
            # 会读成"被裁断"。行尾要画东西时再让出相应的格。
            right = ADD_TITLE_PAD + (ADD_STATE_DOT if self.state else 0)
            if self.submenu:
                right += ADD_CHEVRON_WIDTH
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
            if self.submenu:
                self._paint_chevron(painter, enabled)

    def _paint_glyph(self, painter, rect):
        """行首图案（2026-11-20 对齐原型，模板 group-hover 的点亮效果）。

        与行尾「›」同一套笔：细描边、圆角端点。色阶跟着行的状态走——静止时
        muted（比标题低一档，原型里图标本来就比文字淡），鼠标悬停 / 子卡挂在
        本行 / 键盘焦点时提到 ink，禁用行降到 faint。16×16 设计盒按行高等比
        缩放，笔画粗细跟着缩，比例不散。
        """
        # Keep the public icon provider replaceable even for an already-open menu.
        from . import controls
        path = controls.add_glyph_path(self.icon)
        if path is None:
            return
        size = ui_px(ADD_GLYPH_SIZE)
        scale = size / ADD_GLYPH_SIZE
        painter.save()
        painter.translate(rect.left() + (rect.width() - size) / 2,
                          rect.top() + (rect.height() - size) / 2)
        painter.scale(scale, scale)
        keyboard = getattr(self.parentWidget(), "keyboard_focus", False)
        lit = self.should_highlight(keyboard)
        pen = QPen(theme.token_color("ink" if lit else
                                     ("muted" if self.isEnabled() else "faint")),
                   ADD_GLYPH_STROKE)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.restore()

    def _paint_chevron(self, painter, enabled):
        """行尾「›」：两笔折线，与卡片上其它描边同色阶（禁用时降到 faint）。"""
        tip_x = float(self.width() - ADD_TITLE_PAD)
        centre = self.height() / 2
        reach = ui_px(ADD_CHEVRON_HEIGHT) / 2
        depth = reach * 0.72
        pen = QPen(theme.token_color("ink" if enabled else "faint"), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPolyline(QPolygonF([
            QPointF(tip_x - depth, centre - reach),
            QPointF(tip_x, centre),
            QPointF(tip_x - depth, centre + reach)]))

    def keyPressEvent(self, event):
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space}:
            if self.isEnabled():
                self.click()
            event.accept()
            return
        parent = self.parentWidget()
        if parent is not None:
            if event.key() == Qt.Key.Key_Right and self.submenu:
                # 键盘用户的"展开"：和点这一行同一个入口。
                if self.isEnabled():
                    self.click()
                event.accept()
                return
            if event.key() == Qt.Key.Key_Left and self.submenu:
                closer = getattr(parent, "close_submenu", None)
                if callable(closer):
                    closer()
                event.accept()
                return
            parent.keyPressEvent(event)
            return
        super().keyPressEvent(event)


class GlassAddPopup(GlassPopup):
    """「添加」菜单：一行标题 + 若干行，`None` 表示一段之间的细分隔线。

    `actions` 每项三种写法：

    * 五元组 ``(icon, title, english, detail, callback)``——旧写法，保留；
    * 字典——需要禁用或状态回显时用：``icon`` / ``title`` / ``detail`` /
      ``callback`` / ``enabled`` / ``state``（``"on"`` 画行尾状态点）；
      ``submenu``（回调，收这一行做锚点）表示这一行点开的是下一层：行尾画
      「›」，本菜单不收起，由调用方在旁边挂子卡；
    * ``None``——分隔线。

    `width` 只是上限（调用方通常传输入卡宽度）；卡片实际宽度贴着最长的标题
    收（见 `_card_width`），夹在 `ADD_CARD_MIN_WIDTH` 与 `ADD_CARD_WIDTH` 之间：
    它是一张浮层，不是输入区的延伸。
    """

    corner_radius = 12

    # 卡面细亮边（模板 border-white/[0.09]）已提升为 WhitePopup 基类默认
    # （`desktop_popup.popup_card_border`），所有弹窗统一有一道轮廓线；
    # 这里不再覆写。

    # 类级默认值：`GlassSessionPopup` 继承本类但自己走 `GlassPopup.__init__`，
    # 这些字段在它身上不存在——收起时（hideEvent/closeEvent）读不到就会在
    # Qt 的事件回调里抛 AttributeError，表现为整进程 access violation。
    on_close = None
    on_submenu_close = None
    open_row = None
    _close_notified = False
    keyboard_focus = False

    @staticmethod
    def _card_width(actions, width=None):
        """按最长标题定宽：图标列 + 标题 + 右侧留白 + 两侧内沿，再夹到上下限。"""
        titles, has_state, has_submenu = [], False, False
        for entry in actions:
            if entry is None:
                continue
            if isinstance(entry, dict):
                titles.append(entry.get("title", ""))
                has_state = has_state or bool(entry.get("state"))
                has_submenu = has_submenu or bool(entry.get("submenu"))
            else:
                titles.append(entry[1])
        metrics = QFontMetricsF(popup_font(13, 500, scaled=False))
        widest = max((metrics.horizontalAdvance(title) for title in titles), default=0.0)
        card_needed = (2 * ADD_ROW_INSET + 9 + ADD_GLYPH_COLUMN + ADD_GLYPH_GAP
                       + widest + ADD_TITLE_PAD + (ADD_STATE_DOT if has_state else 0)
                       + (ADD_CHEVRON_WIDTH if has_submenu else 0))
        needed = 2 * POPUP_MARGIN + ui_px(math.ceil(card_needed))
        limit = ui_px(ADD_CARD_WIDTH) if width is None else min(ui_px(ADD_CARD_WIDTH), int(width))
        return int(max(min(limit, needed), min(ui_px(ADD_CARD_MIN_WIDTH), limit)))

    def __init__(self, owner, actions, width=None, heading="添加", *, on_close=None,
                 on_submenu_close=None):
        super().__init__(owner, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.on_close = on_close
        # 子面板是调用方弹出来的：Left / 「‹」要收起它，只有调用方知道怎么收。
        # 弹层自己不认识那张卡，只负责把键盘意图转出去。
        self.on_submenu_close = on_submenu_close
        self.open_row = None
        self._close_notified = False
        # 行内的焦点描边只在"用键盘走过来的"时候画，见 GlassAddRow.paintEvent。
        self.keyboard_focus = False
        self.setFixedWidth(self._card_width(actions, width))
        layout = QVBoxLayout(self)
        inset = POPUP_MARGIN + ADD_ROW_INSET
        layout.setContentsMargins(inset, POPUP_MARGIN + 4, inset, POPUP_MARGIN + 4)
        layout.setSpacing(1)
        heading_label = label(heading, "muted")
        heading_label.setContentsMargins(6, 0, 0, 0)
        theme.style_widget(heading_label, "color:@muted; font-size:11px; font-weight:500;")
        set_ui_height(heading_label, 18)
        layout.addWidget(heading_label)
        self.rows, self.rules = [], []
        for entry in actions:
            if entry is None:
                rule = AddMenuRule(self)
                layout.addWidget(rule)
                self.rules.append(rule)
                continue
            if isinstance(entry, dict):
                submenu = entry.get("submenu")
                row = GlassAddRow(entry.get("icon", ""), entry.get("title", ""), "",
                                  entry.get("detail", ""),
                                  submenu if submenu is not None
                                  else entry.get("callback", lambda: None),
                                  self, enabled=entry.get("enabled", True),
                                  state=entry.get("state"), submenu=submenu is not None)
            else:
                icon, title, english, detail, callback = entry
                row = GlassAddRow(icon, title, english, detail, callback, self)
            layout.addWidget(row)
            self.rows.append(row)
        items = 1 + len(self.rows) + len(self.rules)
        self.setFixedHeight(2 * (POPUP_MARGIN + 4) + ui_px(18)
                            + ui_px(ADD_ROW_HEIGHT) * len(self.rows)
                            + ui_px(ADD_RULE_HEIGHT) * len(self.rules)
                            + 1 * max(0, items - 1))

    def showEvent(self, event):
        super().showEvent(event)
        self.keyboard_focus = False
        enabled = self.enabled_rows()
        if enabled:
            enabled[0].setFocus(Qt.FocusReason.PopupFocusReason)

    def enabled_rows(self):
        return [row for row in self.rows if row.isEnabled()]

    def choose(self, callback, row=None):
        """点了一行。

        有价值的区别只有两条：**这一行后面还有一层吗**，以及**这层是不是已经
        开着**。有下一层且没开，就把菜单留在原地、把这一行点亮，让调用方在
        旁边挂上子面板；这层已经开着（open_row 就是这一行），再点一下是收起
        子卡（toggle，2026-11-20 用户明确：重复点同一行不是"重建"，是收起）；
        没有下一层，照旧收起后再执行。
        """
        if row is not None and row.submenu:
            self._open_submenu(row, callback)
            return
        self.close()
        callback()

    def _open_submenu(self, row, callback):
        if self.open_row is row:
            # 同一行再点 = 收起子卡，父菜单留在原地。收起走调用方的
            # `on_submenu_close`（`_close_add_panel`）：它只摘子卡、不牵连
            # 父菜单，正好是 toggle 要的语义；高亮在这里自己撤掉。
            self.clear_open_row()
            self.close_submenu()
            return
        self.open_row = row
        for other in self.rows:
            if other.open != (other is row):
                other.open = other is row
                other.update()
        self.sync_hover()
        callback(row)

    def sync_hover(self) -> None:
        """同步每行的悬停/展开高亮，清掉子卡 grab 期间漏掉 leave 的残留底色。"""
        keyboard = self.keyboard_focus
        for row in self.rows:
            check = getattr(row, "should_highlight", None)
            if not callable(check):
                continue
            if getattr(row, "_lit_drawn", False) != check(keyboard):
                row.update()

    def clear_open_row(self):
        """子面板收起了：撤掉那一行的高亮，下次打开菜单从干净状态开始。

        `open` 只有 `GlassAddRow` 才有——`GlassSessionPopup` 的行是 `MenuRow`，
        继承链上拿不到这个属性，读不到就当没亮过（在 closeEvent 里抛异常会变成
        整进程 access violation，见类头那条注释）。
        """
        self.open_row = None
        for row in self.rows:
            if getattr(row, "open", False):
                row.open = False
                row.update()
        self.sync_hover()

    def close_submenu(self):
        closer = self.on_submenu_close
        if callable(closer):
            closer()

    def notify_closed(self):
        """收起只通知一次：`close()` 与 Qt 自己收起弹层都可能走到这里。"""
        if self._close_notified:
            return
        self._close_notified = True
        self.clear_open_row()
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
