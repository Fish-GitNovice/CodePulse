"""Inspect our window's corners over an app-owned patterned backdrop.

以前用 `QScreen.grabWindow(0)` 抓屏，需要窗口在前台，跑在非交互 shell 里会被
跳过（脚本还会假装成功），而且抓到的坐标要按 dpr 反复换算出错。现在直接拿
`window.grab()` 的渲染结果（带 alpha）叠在条纹底上：形状、抗锯齿、四角是否
一致全在里面，结果与焦点无关，跑几次都一样。

顺带把四角对角线内缩量打印出来——圆角有没有被切成台阶，看这个数字最准。
"""
import math
import sys
from pathlib import Path
from types import SimpleNamespace
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from codepulse.desktop import desktop_glass
from _desktop_qa import isolate_desktop_settings

mode = sys.argv[1] if len(sys.argv) > 1 else 'after'
# 第二个参数可以把主题钉死（light / dark）。不传就跟着真实档案走——圆角在不同
# 主题下曾经坏得不一样（浅色档的贴边面板底色更明显），留个开关方便两边都看。
theme = sys.argv[2] if len(sys.argv) > 2 else None
isolate_desktop_settings(theme=theme)

app = QApplication([])
app.setStyle('Fusion')
desktop_glass.load = lambda path: SimpleNamespace(providers=[SimpleNamespace(name='local', model='UI preview')])
window = desktop_glass.SilverDesktopApp(Path.cwd())
window.resize(1100, 700)
window.move(100, 100)
window.show()
window.raise_()
window.activateWindow()
QTest.qWait(500)
path = Path('.codepulse/ui-preview')
path.mkdir(parents=True, exist_ok=True)


def _stripes(size) -> QImage:
    canvas = QImage(size, QImage.Format_ARGB32)
    with QPainter(canvas) as painter:
        painter.fillRect(canvas.rect(), QColor('#254775'))
        painter.setPen(QPen(QColor('#698bb3'), 12))
        for y in range(-canvas.width(), canvas.height()+canvas.width(), 32):
            painter.drawLine(0, y, canvas.width(), y+canvas.width())
    return canvas


def _corner_inset(image: QImage, corner) -> int:
    """沿对角线找第一个不透明像素，返回它到窗口角的距离（物理像素）。"""
    width, height = image.width(), image.height()
    sx = 1 if corner in {'tl', 'bl'} else -1
    sy = 1 if corner in {'tl', 'tr'} else -1
    x0 = 0 if sx > 0 else width-1
    y0 = 0 if sy > 0 else height-1
    for step in range(min(width, height)//2):
        color = image.pixelColor(x0+sx*step, y0+sy*step)
        if color.alpha() >= 250:
            return step
    return -1


def _montage(suffix, crops, zoom=10, margin=24, gap=12):
    """四角拼成 2×2，放大后摆成窗口的样子——四个角是不是同一条曲线，一眼就看出来。

    四周留出边距：圆弧本来就贴在角上，紧贴画布边缘会被裁掉一半，反而看不清。
    """
    cell = next(iter(crops.values())).width()
    side = cell*zoom
    sheet = QImage(side*2+gap+margin*2, side*2+gap+margin*2, QImage.Format_ARGB32)
    sheet.fill(QColor('#3a3f47'))
    with QPainter(sheet) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        for name, dx, dy in (('tl', 0, 0), ('tr', 1, 0), ('bl', 0, 1), ('br', 1, 1)):
            painter.drawImage(QRect(margin+dx*(side+gap), margin+dy*(side+gap), side, side), crops[name])
    sheet.save(str(path/f'corners-{mode}-{suffix}-montage.png'))


def capture(suffix, box=48):
    """叠好底纹后裁四角，并把内缩量打出来。"""
    shot = window.grab()
    rendered = shot.toImage().convertToFormat(QImage.Format_ARGB32)
    ratio = shot.devicePixelRatio() or 1.0
    rendered.setDevicePixelRatio(1.0)
    canvas = _stripes(rendered.size())
    with QPainter(canvas) as painter:
        painter.drawImage(0, 0, rendered)
    side = round(box*ratio)
    spots = (('tl', 0, 0, 1, 1), ('tr', 0, 0, -1, 1),
             ('bl', 0, 0, 1, -1), ('br', 0, 0, -1, -1))
    insets = {}
    crops = {}
    for name, _, _, sx, sy in spots:
        left = 0 if sx > 0 else canvas.width()-side
        top = 0 if sy > 0 else canvas.height()-side
        crop = canvas.copy(QRect(left, top, side, side))
        crop.setDevicePixelRatio(1.0)
        crop.save(str(path/f'corners-{mode}-{suffix}-{name}.png'))
        crops[name] = crop
        insets[name] = _corner_inset(rendered, name)
    _montage(suffix, crops)
    radius = window._window_corner_radius()
    expect = radius*(1-1/math.sqrt(2))*ratio
    print(f'{suffix}: 内缩(物理px) {insets} 期望≈{expect:.1f} 半径={radius} dpr={ratio:g}', flush=True)


capture('normal')
window.file_workspace.set_open(True)
QTest.qWait(250)
capture('files')
window.file_workspace.set_open(False)
QTest.qWait(200)
window.showMaximized()
QTest.qWait(300)
# 最大化时窗口是直角：圆角直径为 0，原生形状也不该带圆角标记。
assert window._native_shape[5] == 0 and window._native_shape[6] is False
capture('maximized')
window.showNormal()
QTest.qWait(300)
assert window._native_shape[5] > 0 and window._native_shape[6] is True
window.resize(940, 640)
QTest.qWait(300)
capture('small')
print('captured', mode, 'normal, file panel, maximized, small', flush=True)
window.close()
