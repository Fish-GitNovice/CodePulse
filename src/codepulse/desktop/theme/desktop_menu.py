"""原生 `QMenu` 的统一外形：和项目其他浮层一样的圆角卡片 + 分层投影。

Qt 在 Windows 上给菜单建的是**直角方窗**——QSS 里的 `border-radius` 只影响面板的
绘制，窗口本身的形状仍是矩形，深色档下四个角就是实打实的方角（2026-11-02 用户
截图报的项目右键菜单）。项目里其他浮层（`WhitePopup` / `GlassSessionPopup` /
`GlassAddPopup`）早就统一成圆角卡片，只有原生菜单漏了这一层，于是同一个界面里
出现了两种浮层：一种圆角、一种是直角实心块。

窗口要能"透"，角才裁得圆，两件事缺一不可：

* `FramelessWindowHint`——去掉系统非客户区的直角边框；
* `WA_TranslucentBackground`——窗口自己的底（在 Windows 上就是一层不透明位图）
  必须透明，否则它会把面板的圆角切回来。只会写样式表的话，面板内沿圆了，外面
  还压着一层方形的窗底色。

`NoDropShadowWindowHint` 一起加上：系统的方形投影会从圆角后面露出来，四个角看
上去又变回直角。系统投影弃用后由 `RoundedMenu.paintEvent` 自绘：窗口四周留一圈
`MENU_SHADOW_RING` 的透明环，环里画 `paint_popup_shadow` 的分层投影，再画卡片
本体；样式表面板保持透明（`menu_style` 的 `ring` 参数负责这一步），只画行、图标
和勾选。这套自绘投影就是"分层"的来源——`WhitePopup` 是同一套画法。

窗口比卡片大一圈，而 Qt 是按**窗口矩形**摆放菜单的：右键菜单按光标落点、菜单栏
下拉按菜单栏下缘摆的都是窗口，投影环会把卡片推得离锚点远一圈。所以 `showEvent`
里把窗口往左上挪回一圈，让**卡片**对齐锚点。级联子菜单因此会看到一圈透明缝
（两张卡各自的投影环叠在一起）——本项目目前没有级联子菜单，写新的要留意。

写新的原生菜单时不要直接 `QMenu(...)`：用 `rounded_menu(owner)`（纯文字菜单）或
`RoundedMenu` + `menu_style(...)`（要图标、勾选、分组的菜单）。
"""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRectF, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QMenu

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.desktop.theme.desktop_popup import (
    POPUP_MARGIN,
    paint_popup_shadow,
    popup_card_border,
    register_hover_popup,
    unregister_hover_popup,
)
from codepulse.desktop.theme.desktop_typography import control_font

# 与 `GlassSessionPopup` 的 12 对齐：参考稿（2026-11-02）里菜单卡片的圆角明显比
# 行内的 hover 块钝，10 和 8px 的行内圆角放在一起几乎分不出来。
MENU_RADIUS = 12
# 卡片内沿到菜单行的呼吸空间。
MENU_PAD = 4
# 窗口边缘到卡片的投影环宽度，直接取 `WhitePopup` 的 POPUP_MARGIN：
# 同一个界面上的浮层影子应当是同一种宽窄深浅（2026-11-21 分层投影加宽后
# 两处必须同步，这里不再各写一个数）。
MENU_SHADOW_RING = POPUP_MARGIN

# 分组线的上下留白：比行内边距大一档，菜单才读成"几段"而不是"一串"。
MENU_RULE_MARGIN = 3

# 纯文字菜单（终端、网页预览）：没有图标列，左右不用留图标位置。
PLAIN_MENU_ITEMS = (
    "QMenu::item { padding:4px 12px 4px 9px; border-radius:7px; }"
    "QMenu::item:selected { background:@hover; }"
    "QMenu::item:disabled { color:@faint; }"
    f"QMenu::separator {{ height:1px; background:@divider; margin:{MENU_RULE_MARGIN}px 6px; }}"
)


def menu_style(items: str = "", *, font_size: int = 13, radius: int = MENU_RADIUS,
               pad: int = MENU_PAD, ring: int = MENU_SHADOW_RING) -> str:
    """菜单的完整样式表：圆角面板 + 字体 + 调用方自己的行规则。

    `items` 里写**浅色档字面量**（走 `theme.style_widget` 的 token 替换）。字体族
    和字重在这里统一给——菜单不该继承标题的粗体，也不该继承终端里的等宽字体。

    带投影环（默认）时面板必须是透明的：卡片和边框由 `RoundedMenu.paintEvent`
    自绘，样式表只负责把行内容往里垫 `ring + pad`、把面板让空。`ring=0` 退回
    旧的面板自绘样式（无投影环的实色卡片），给不需要投影的调用方留着。
    """
    if ring:
        panel = (f"QMenu {{ background: transparent; color: @ink; border: none;"
                 f" padding: {ring + pad}px;")
    else:
        panel = (f"QMenu {{ background: @sheet; color: @ink; border: 1px solid @border;"
                 f" border-radius: {radius}px; padding: {pad}px;")
    return (panel
            + f" font-family: {UI_FONT_STACK_CSS}; font-size: {font_size}px; font-weight: 500; }}"
            + items)


class RoundedMenu(QMenu):
    """圆角卡片菜单，带一圈与 `WhitePopup` 同深浅的分层投影。

    其余行为完全是 `QMenu`：动作、图标、勾选、分组、键盘导航都由 Qt 负责，
    这里补上"窗口能透"（圆角的前提）和自绘的卡片 + 投影。
    """

    corner_radius = MENU_RADIUS

    def __init__(self, owner=None):
        super().__init__(owner)
        self.setWindowFlags(Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFont(control_font(13))

    def showEvent(self, event):
        super().showEvent(event)
        # QMenu/QMenuBar 摆的是窗口矩形，投影环会把卡片推离锚点一圈；
        # 弹出后把窗口挪回来，让卡片对齐调用者给的位置（光标 / 菜单栏下缘）。
        # 只往左上挪：右/下方向 QMenu 自己已经按屏幕夹过，不会越界。
        screen = self.screen()
        pos = self.pos() - QPoint(MENU_SHADOW_RING, MENU_SHADOW_RING)
        if screen is not None:
            bounds = screen.availableGeometry()
            self.move(max(bounds.left(), pos.x()), max(bounds.top(), pos.y()))
        else:
            self.move(pos)
        if self.windowType() == Qt.WindowType.Popup:
            register_hover_popup(self, inset=MENU_SHADOW_RING)

    def hideEvent(self, event):
        unregister_hover_popup(self)
        super().hideEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            surface = QRectF(self.rect()).adjusted(MENU_SHADOW_RING, MENU_SHADOW_RING,
                                                   -MENU_SHADOW_RING, -MENU_SHADOW_RING)
            paint_popup_shadow(painter, surface, self.corner_radius, ring=MENU_SHADOW_RING)
            # 面和线共用同一张设备像素网格：卡片边就是那一格实线，线内即卡面。
            if not theme.paint_animation_surface(self, painter, surface, self.corner_radius, backdrop=True):
                # 描边与 WhitePopup 同源：右键菜单和别的浮层必须是同一道轮廓，
                # 不然同一层浮层出现两种边缘（2026-11-20 用户反馈）。
                theme.paint_surface(painter, surface, self.corner_radius, fill="sheet",
                                    border=popup_card_border())
        # 行、图标、勾选、分组线仍由 QMenu 按样式表画：面板是透明的，不会盖住卡片。
        super().paintEvent(event)


def rounded_menu(owner) -> RoundedMenu:
    """纯文字菜单（右键复制/粘贴这类）的现成入口：已经带好样式与圆角。"""
    menu = RoundedMenu(owner)
    theme.style_widget(menu, menu_style(PLAIN_MENU_ITEMS))
    return menu
