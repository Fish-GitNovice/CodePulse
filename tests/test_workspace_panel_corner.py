"""右侧栏面板轮廓：只有朝会话列的那个角是圆的。

用户截过面板左上角的直角（截图反馈："这里弄成圆角的"）。那一角是面板唯一
自由的角——右边、下边贴着窗口，靠 `window_surface_path` 的裁剪收边；左上角
正对会话栏右上角那条 16px 曲线，必须有自己的圆角。这条用例把三种角都钉住：
左上角外侧不许有描边像素，上边中段和左边中段必须有线，其余两角仍是直角。
"""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_workspace import (WORKSPACE_CORNER_RADIUS, WORKSPACE_RESIZE_GRIP,
                                         WorkspaceEdge, workspace_outline_path)


def render_outline(width=400, height=200):
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(QColor('#000000'))
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(theme.border_pen('border_strong'))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(workspace_outline_path(painter, QRectF(0, 0, width, height)))
    return image


def lightness(image, x, y):
    return QColor(image.pixel(int(x), int(y))).lightness()


def test_free_corner_is_rounded():
    image = render_outline()
    # 圆角外侧：面板左上角那一格不该有线。直角时这里正是两支线的交点。
    assert lightness(image, 1, 1) < 40
    assert lightness(image, 3, 3) < 40


def test_straight_edges_keep_their_line():
    image = render_outline()
    # 上边中段、左边中段仍然是那条 1px 线。
    assert lightness(image, 200, 0) > 60
    assert lightness(image, 0, 100) > 60
    # 另外三个角保持直角：右上角、左下角的交点处有线。
    assert lightness(image, 399, 0) > 60
    assert lightness(image, 0, 199) > 60


def test_radius_stays_inside_the_header():
    # 圆角必须明显小于标题栏高度，否则曲线会切进标签页那一行。
    assert 0 < WORKSPACE_CORNER_RADIUS <= 24


def render_edge(height=120, hovered=False, background='#000000'):
    """把会话列/面板之间那条 1px 分隔线单独画到一张图上。"""
    QApplication.instance() or QApplication([])
    parent = QWidget()  # 留住引用：父控件被回收会连子控件一起删掉
    edge = WorkspaceEdge(parent)
    edge._hovered = hovered
    # 真实场景里它是透明浮层（露出面板底色）；不关掉自动填背景，render 会先
    # 铺一层白底，采样全成 243。
    edge.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    edge.setAutoFillBackground(False)
    edge.resize(WORKSPACE_RESIZE_GRIP, height)
    image = QImage(WORKSPACE_RESIZE_GRIP, height, QImage.Format.Format_ARGB32)
    image.fill(QColor(background))
    edge.render(image)
    return image


def test_divider_line_starts_below_the_rounded_corner(monkeypatch):
    """圆角缺口里不能再有一条竖线戳到顶——用户报的"多了条线"就是它。"""
    monkeypatch.setattr(theme, "animation_enabled", lambda: True)
    image = render_edge(height=400)
    assert lightness(image, 0, 1) < 40
    assert lightness(image, 0, WORKSPACE_CORNER_RADIUS - 4) < 40
    # 弧线下方那条分界线照旧，不能顺手把整条扯掉。
    assert lightness(image, 0, WORKSPACE_CORNER_RADIUS + 6) > 60


def test_divider_line_reaches_the_top_in_static_themes(monkeypatch):
    """静态主题（面板是直角）保持原样：线从最顶上开始。"""
    monkeypatch.setattr(theme, "animation_enabled", lambda: False)
    image = render_edge(height=400)
    assert lightness(image, 0, 1) > 60


def test_idle_divider_is_a_solid_line(monkeypatch):
    """鼠标不在上面：一根到底的实线，两端**不**淡出。

    用户原话是"鼠标没放上去的时候要的是实线条"——上到下每个像素一样亮。
    """
    monkeypatch.setattr(theme, "animation_enabled", lambda: False)
    image = render_edge(height=1200)
    middle = lightness(image, 0, 600)
    assert middle > 60
    assert lightness(image, 0, 1) == middle
    assert lightness(image, 0, 1198) == middle


def test_hovered_divider_only_softens_at_both_ends(monkeypatch):
    """悬停：中段提亮，两端在固定一小段里变浅——只是变浅，线还在。

    渐隐长度按物理像素钉住（`EDGE_FADE_PX`），不随面板高度按比例拉长；两端保底
    `EDGE_HOVER_KEEP`，不会淡到透明。悬停色是半透明黑，所以铺白底量"变深"。
    """
    monkeypatch.setattr(theme, "animation_enabled", lambda: False)
    white = dict(background='#ffffff')
    idle_middle = lightness(render_edge(height=1200, **white), 0, 600)
    image = render_edge(height=1200, hovered=True, **white)
    middle = lightness(image, 0, 600)
    assert middle < idle_middle  # 悬停中段比静息深
    assert lightness(image, 0, 1) >= middle + 35  # 两端变浅
    # 保底：两端仍比静息线深，不是透明（透明 = 白底 lightness 255）。
    assert lightness(image, 0, 1) < idle_middle
    assert lightness(image, 0, 1198) < idle_middle
    # 过渡带只在两端一小段：离端点 EDGE_FADE_PX 之外就已经是满深。
    assert lightness(image, 0, 100) == middle
    assert lightness(image, 0, 1100) == middle
