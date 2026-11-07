"""Turn differences rendered in the existing right-hand workspace."""
from __future__ import annotations

import difflib
import re

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QLabel

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_text_centred

ADDED_COLOR = "#00ae54"
REMOVED_COLOR = "#df2626"
MAX_RENDER_LINES = 4000


class DiffStatsLabel(QLabel):
    """Keep ordinary label sizing while painting +/- counts in semantic colors."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setFont(self.font())
            area = self.contentsRect()
            x = area.x()
            for part in re.split(r"([+−-]\d+)", self.text()):
                color = ADDED_COLOR if part.startswith("+") else REMOVED_COLOR if part.startswith(("−", "-")) else None
                painter.setPen(theme.color(color) if color else self.palette().windowText().color())
                width = painter.fontMetrics().horizontalAdvance(part)
                draw_text_centred(painter, QRectF(x, area.y(), width, area.height()), part)
                x += width


def turn_diff_rows(files):
    rows, seen = [], set()
    for name, before, after in files:
        name = str(name)
        if name in seen:
            continue
        seen.add(name)
        patch = list(difflib.unified_diff((before or "").splitlines(), (after or "").splitlines(),
                                         fromfile="a/" + name, tofile="b/" + name, lineterm=""))
        added = sum(line.startswith("+") for line in patch[2:])
        removed = sum(line.startswith("-") for line in patch[2:])
        rows.append((name, added, removed, "\n".join(patch[:MAX_RENDER_LINES])))
    return rows


def show_turn_diff(host, title, files):
    workspace = host.file_workspace
    workspace.show_turn_changes(turn_diff_rows(files), title=title)
    return workspace
