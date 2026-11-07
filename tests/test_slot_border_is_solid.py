"""空槽的边框是**实线**，而且必须是一整圈闭合的，不许有断口。

这条用例守住两件事：
1. 样式表里不许再出现 `dashed`——Qt 会把圆角单独画成实线弧、和直边的虚线相位
   接不上，两端就成了「缺口」；
2. 真渲染出来沿四条直边走一圈，中间不能有任何一个空像素，四个圆角也得连上。
"""

from __future__ import annotations

import math
import re

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.config import project_config_path
from codepulse.desktop.settings.desktop_models import ModelsPage
from codepulse.desktop.settings.desktop_settings_style import DARK_PALETTE, LIGHT_PALETTE, palette, stylesheet

INK_THRESHOLD = 10      # 与底色任一通道的差；1px 抗锯齿弧最暗处约 15
RADIUS = 14


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def rules_of(sheet):
    return re.sub(r"/\*.*?\*/", "", sheet, flags=re.S)


def inked(image, x, y, background):
    """单像素是否落在边框上（不放大窗口：虚线之间那 2~3px 的空档必须数得出来）。"""
    if not (0 <= x < image.width() and 0 <= y < image.height()):
        return False
    colour = image.pixelColor(x, y)
    return max(abs(colour.red() - background.red()),
               abs(colour.green() - background.green()),
               abs(colour.blue() - background.blue())) > INK_THRESHOLD


def inked_near(image, x, y, background, window=1):
    """3x3 内是否有墨：抗锯齿的圆角弧不保证正好压在采样点上。"""
    return any(inked(image, x + dx, y + dy, background)
               for dy in range(-window, window + 1)
               for dx in range(-window, window + 1))


def straight_edge_gaps(image, rect, background, radius):
    """沿四条直边逐像素找空档（两端和四个圆角留给 arc 检查）。

    直边是 1px 的整像素线：只在最外两行/两列里认墨（对齐用），不加邻域窗口，
    否则虚线间隔会被窗口糊过去，这条用例就白写了。
    """
    scale = image.devicePixelRatio() or 1.0
    band = max(2, int(round(2 * scale)))
    left, top = rect.x(), rect.y()
    right, bottom = left + rect.width() - 1, top + rect.height() - 1
    gaps = {"top": [], "bottom": [], "left": [], "right": []}
    for x in range(left + radius, right - radius + 1):
        if not any(inked(image, x, top + dy, background) for dy in range(band)):
            gaps["top"].append(x)
        if not any(inked(image, x, bottom - dy, background) for dy in range(band)):
            gaps["bottom"].append(x)
    for y in range(top + radius, bottom - radius + 1):
        if not any(inked(image, left + dx, y, background) for dx in range(band)):
            gaps["left"].append(y)
        if not any(inked(image, right - dx, y, background) for dx in range(band)):
            gaps["right"].append(y)
    return {side: len(holes) for side, holes in gaps.items()}


def corner_coverage(image, rect, background, radius):
    """四个圆角弧上各取若干角度，返回有墨的比例。"""
    left, top = rect.x(), rect.y()
    centres = {
        "tl": (left + radius, top + radius, 180, 270),
        "tr": (left + rect.width() - 1 - radius, top + radius, 270, 360),
        "bl": (left + radius, top + rect.height() - 1 - radius, 90, 180),
        "br": (left + rect.width() - 1 - radius, top + rect.height() - 1 - radius, 0, 90),
    }
    coverage = {}
    for name, (cx, cy, start, end) in centres.items():
        hits = total = 0
        for step in range(9):
            angle = math.radians(start + (end - start) * (step + .5) / 9)
            x = int(round(cx + (radius - .5) * math.cos(angle)))
            y = int(round(cy + (radius - .5) * math.sin(angle)))
            total += 1
            hits += 1 if inked_near(image, x, y, background) else 0
        coverage[name] = hits / total
    return coverage


# ── 样式表层面 ────────────────────────────────────────────

def test_slot_borders_are_solid_not_dashed():
    for sheet in (LIGHT_PALETTE, DARK_PALETTE):
        rules = rules_of(stylesheet(sheet))
        assert "dashed" not in rules, "样式表里又出现虚线的圆角边框了"
        assert re.search(r"QPushButton#providerAddRow\s*\{[^}]*border:1px solid", rules)
        assert re.search(r"QLabel#providerCatalogEmpty\s*\{[^}]*border:1px solid", rules)


# ── 渲染层面 ──────────────────────────────────────────────

def build_page(tmp_path):
    from PySide6.QtWidgets import QFrame, QHBoxLayout

    def card(parent, title):
        parent.addWidget(QLabel(title))
        frame = QFrame()
        rows = QVBoxLayout(frame)
        parent.addWidget(frame)
        return rows

    def setting_row(parent, title, control, description=""):
        row = QHBoxLayout()
        row.addWidget(QLabel(title))
        row.addWidget(control)
        parent.addLayout(row)

    host = QWidget()
    layout = QVBoxLayout(host)
    page = ModelsPage(layout=layout, card=card, setting_row=setting_row, providers=[],
                      config_path=project_config_path(tmp_path), project=tmp_path)
    page.build()
    page.host = host
    return page


@pytest.mark.parametrize("tier", (theme.LIGHT, theme.DARK))
def test_slot_outline_has_no_gaps(qapp, tmp_path, tier):
    original = theme.current()
    theme.set_theme(tier, app=qapp)
    try:
        colours = palette()
        background = QColor(colours["card"])
        page = build_page(tmp_path)
        host = page.host
        host.resize(620, 420)
        # 页面级样式表挂在宿主上，页面自己的控件才拿得到 #providerAddRow 那条规则。
        host.setStyleSheet(stylesheet(colours)
                           + "QWidget { background: %s; }" % colours["card"])
        host.show()
        qapp.processEvents()
        try:
            row = page._add_row
            image = host.grab().toImage()
            assert isinstance(row, QPushButton) and row.objectName() == "providerAddRow"
            # row 的父级是页面里的列表容器：先把几何映射到宿主坐标系，再乘
            # devicePixelRatio —— grab 出来的图是设备像素（150% 缩放时是 1.5 倍）。
            scale = image.devicePixelRatio() or 1.0
            origin = row.mapTo(host, QPoint(0, 0))
            rect = QRect(int(round(origin.x() * scale)), int(round(origin.y() * scale)),
                         int(round(row.width() * scale)), int(round(row.height() * scale)))
            radius = int(round(RADIUS * scale))
            gaps = straight_edge_gaps(image, rect, background, radius)
            corners = corner_coverage(image, rect, background, radius)
        finally:
            host.close()
    finally:
        theme.set_theme(original, app=qapp)

    assert gaps == {"top": 0, "bottom": 0, "left": 0, "right": 0}, f"直边有断口：{gaps}"
    assert min(corners.values()) >= .9, f"圆角没连上：{corners}"
