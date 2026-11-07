"""窗口控制按钮（− □ ×）的三态特写：常态 / 悬停 / 最大化后的还原态。

2026-11-03 用户截图报「全屏时候和其他的全屏图案不一样」：最大化后中间那枚
按钮会画出「上小框 + 下大框」的花框。原因是图标用字符渲染，`setText("❐")`
之后 `super().paintEvent()` 把 ❐ 排一遍、`_glyph` 的 □ 又画一遍，两个字形叠
在一起。现在改成矢量绘制，这个脚本把三态并排抓出来，顺便验证深色档的方框
两条竖边是不是同一色（字符时代是左蓝右橙）。

用法：
    python scripts/preview_caption_buttons.py            # 跟着真实缩放
    QT_SCALE_FACTOR=1.5 python scripts/preview_caption_buttons.py   # 模拟 150%
"""
import os
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _desktop_qa import isolate_desktop_settings  # noqa: E402

theme = sys.argv[1] if len(sys.argv) > 1 else 'dark'
isolate_desktop_settings(theme=theme)

app = QApplication([])
app.setStyle('Fusion')

from codepulse.desktop import desktop_glass  # noqa: E402
from codepulse.desktop.theme.desktop_ui import ui_font  # noqa: E402

from types import SimpleNamespace  # noqa: E402
desktop_glass.load = lambda path, **_kwargs: SimpleNamespace(
    providers=[SimpleNamespace(name='local', model='UI preview')])

window = desktop_glass.SilverDesktopApp(Path.cwd())
window.resize(1100, 700)
window.move(100, 100)
window.show()
window.raise_()
window.activateWindow()
QTest.qWait(500)

for button in (window.min_button, window.max_button, window.close_button):
    button.setFont(ui_font(13, 400))
window.window_bar.refresh_typography()
QTest.qWait(120)

out = Path('.codepulse/ui-preview')
out.mkdir(parents=True, exist_ok=True)
SCALE = 8


def grab_controls(tag: str) -> QImage:
    """抓标题栏右端那一段（带真实底色），不是按钮本身——按钮底色透明，
    单独 grab 出来会变成黑底，看不出悬停块和标题栏的层次。"""
    bar = window.window_bar
    shot = bar.grab().toImage().convertToFormat(QImage.Format_RGB32)
    controls = window.window_controls
    ratio = shot.width() / max(1, bar.width())  # 物理像素 / 逻辑像素
    left = max(0, int(controls.mapTo(bar, QPoint(0, 0)).x() * ratio) - 6)
    width = min(shot.width() - left, int(controls.width() * ratio) + 12)
    crop = shot.copy(left, 0, width, shot.height())
    crop.save(str(out / f'caption-{tag}.png'))
    return crop


def with_hover(button, image_getter):
    """hover 底色由样式表画，靠 `underMouse()` 判定——这里直接点一下属性。"""
    button.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    button.update()
    QTest.qWait(80)
    try:
        return image_getter()
    finally:
        button.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
        button.update()
        QTest.qWait(40)


normal = grab_controls('normal')
hovered = with_hover(window.max_button, lambda: grab_controls('hover'))

window.showMaximized()
QTest.qWait(400)
maximized = grab_controls('maximized')
window.showNormal()
QTest.qWait(200)

# 拼一张对比图：每行一种状态，放大 SCALE 倍，用最近邻保持像素可数。
rows = [('normal', normal), ('hover', hovered), ('maximized', maximized)]
pad = 8
row_h = normal.height() + pad
sheet = QImage(normal.width() * SCALE + pad * 2,
               row_h * len(rows) * SCALE + pad,
               QImage.Format_RGB32)
sheet.fill(QColor('#0b0b0c'))
with QPainter(sheet) as painter:
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
    for index, (_name, image) in enumerate(rows):
        target = QRect(pad, pad + index * row_h * SCALE,
                       image.width() * SCALE, image.height() * SCALE)
        painter.drawImage(target, image)
sheet.save(str(out / f'caption-buttons-{theme}.png'))

# 深色档的方框两条竖边必须同色；字符时代这里是左蓝右橙。
probe = normal
mid_y = probe.height() // 2
colors = [probe.pixelColor(x, mid_y).name()
          for x in range(probe.width())]
unique = sorted(set(colors))
print(f'theme={theme} dpr={window.devicePixelRatioF():.2f}')
print(f'row colors (normal, mid): {unique}')
print(f'wrote {out / f"caption-buttons-{theme}.png"}')
sys.stdout.flush()
os._exit(0)
