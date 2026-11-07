"""空间行行尾动作（+ / ⋯）的离屏截图：静止 / 悬停两态对照。

静止态必须干干净净（只有文件夹 + 名称），悬停才露出「+」和「⋯」。
产物落 `.codepulse/ui-preview/project-row-actions/<theme>.png`。

Usage: PREVIEW_THEME=dark|light python scripts/preview_project_row_actions.py
"""
import os
import sys
from pathlib import Path

from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.shell.desktop_aether import ProjectRow
from codepulse.desktop.theme.desktop_typography import draw_text_centred, text_font
from codepulse.desktop.theme.desktop_ui import ui_font

MODE = os.environ.get("PREVIEW_THEME", "dark")


class Stage(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedSize(320, 168)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.fillRect(self.rect(), theme.token_color("sidebar"))
            p.setFont(ui_font(11))
            p.setPen(theme.token_color("muted"))
            draw_text_centred(p, self.rect().adjusted(0, 0, 0, -142), "静止：不画动作")
            draw_text_centred(p, self.rect().adjusted(0, 76, 0, -66), "悬停：露出 + 和 ⋯")


app = QApplication(sys.argv)
app.setStyle("Fusion")
app.setFont(text_font(14))
theme.set_theme(MODE, app=app)

stage = Stage()
rows = []
for index, hovered in enumerate([False, True]):
    row = ProjectRow("lab-agent", 3)
    row.setParent(stage)
    row.setProperty("menuAction", True)
    row.setGeometry(0, 24 + index * 76, 320, ProjectRow.HEIGHT)
    if hovered:
        # 悬停态：真实窗口里由鼠标进入触发，离屏渲染直接顶掉判定。
        row.underMouse = lambda: True
        row._action_hover = "new"
    rows.append(row)

out = Path(".codepulse/ui-preview/project-row-actions")
out.mkdir(parents=True, exist_ok=True)
image = stage.grab().toImage()
target = out / f"{MODE}.png"
image.save(str(target))

# 静止那一行：动作区必须是底色，不能有墨色像素。
rest = rows[0]
blank = True
for rect in rest._action_rects().values():
    for x in range(int(rect.left()), int(rect.right())):
        for y in range(int(rect.top()), int(rect.bottom())):
            if image.pixelColor(x, y + rest.y()) != theme.token_color("sidebar"):
                blank = False
print(f"{target}  静止行动作区为空: {blank}", flush=True)
os._exit(0 if blank else 1)
