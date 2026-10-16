"""生成 CodePulse 桌面客户端图标（.ico），供快捷方式使用。

视觉与启动画面/品牌图一致：
  · 圆角方形底板：青蓝→靛紫品牌渐变
  · 居中白色字母 C 环 + 心电脉冲（品牌徽标）
全程矢量渲染，多尺寸输出保证任务栏/资源管理器各档清晰。
"""
from pathlib import Path
import sys

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import (
    QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPainterPath,
    QPixmap,
)
from PySide6.QtSvg import QSvgRenderer


PROJECT = Path(__file__).resolve().parents[1]
MARK = PROJECT / "src" / "codepulse" / "assets" / "brand-mark.svg"
OUT = PROJECT / "src" / "codepulse" / "assets" / "codepulse.ico"

# 品牌渐变（取自品牌图）
GRAD_TOP = QColor(0x29, 0xC2, 0xF5)
GRAD_MID = QColor(0x2F, 0x6D, 0xF6)
GRAD_BOTTOM = QColor(0x5B, 0x2B, 0xF0)


def _white_mark(size: float) -> QPixmap:
    """把品牌徽标渲染成白色、保留 alpha 的位图。"""
    renderer = QSvgRenderer(QByteArray(MARK.read_bytes()))
    vb = renderer.defaultSize()
    h = size * (vb.height() / vb.width()) if vb.width() else size

    layer = QPixmap(int(size) + 2, int(h) + 2)
    layer.fill(Qt.transparent)
    lp = QPainter(layer)
    lp.setRenderHint(QPainter.Antialiasing, True)
    renderer.render(lp, QRectF(0, 0, layer.width(), layer.height()))
    lp.end()

    # 用白色整体覆盖，但只保留原 alpha 形状
    lp = QPainter(layer)
    lp.setCompositionMode(QPainter.CompositionMode_SourceIn)
    lp.fillRect(layer.rect(), QColor(255, 255, 255))
    lp.end()
    return layer


def render_base(size: int) -> QPixmap:
    """圆角品牌渐变底 + 居中白色徽标。"""
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)

    inset = size * 0.055
    radius = size * 0.235
    rect = QRectF(inset, inset, size - inset * 2, size - inset * 2)

    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)

    grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
    grad.setColorAt(0.0, GRAD_TOP)
    grad.setColorAt(0.5, GRAD_MID)
    grad.setColorAt(1.0, GRAD_BOTTOM)
    p.fillPath(path, grad)

    mark = _white_mark(size * 0.60)
    p.drawPixmap(int((size - mark.width()) / 2),
                 int((size - mark.height()) / 2), mark)

    p.end()
    return pm


def main() -> int:
    # QPainter 需要 QGuiApplication 实例
    QGuiApplication.instance() or QGuiApplication(sys.argv[:1])

    sizes = [16, 24, 32, 48, 64, 128, 256]
    pms = [render_base(s) for s in sizes]

    # 优先用 Pillow 写多尺寸 ico，保证任务栏/资源管理器各档都清晰
    try:
        from PIL import Image
        frames = []
        for pm_ in pms:
            im = pm_.toImage().convertToFormat(QImage.Format_RGBA8888)
            w, h = im.width(), im.height()
            # 实测：Qt 的 Format_RGBA8888 在内存里的字节序就是 R,G,B,A
            # （不是 BGRA），按 RGBA 读入才不会 R/B 对调。
            buf = im.constBits().tobytes()
            frames.append(Image.frombytes("RGBA", (w, h), buf, "raw", "RGBA"))

        big = frames[-1]
        big.save(OUT, format="ICO", sizes=[(s, s) for s in sizes])
        print(f"图标已生成（多尺寸）：{OUT}  {OUT.stat().st_size} bytes")
    except ImportError:
        ok = pms[-1].save(str(OUT), "ICO")
        print(f"Pillow 未安装，Qt 写出 256px 单尺寸：{OUT}  ok={ok}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
