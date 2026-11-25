"""Turn differences rendered in the existing right-hand workspace."""
from __future__ import annotations

import difflib
import re

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QLabel

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_text_centred

ADDED_COLOR = "#00ae54"
REMOVED_COLOR = "#df2626"
MAX_RENDER_LINES = 4000
_STATS_TOKEN_RE = re.compile(r"([+−-]\d+)")
_TRAILING_STATS_RE = re.compile(r"([+−-]\d+(?:\s+[+−-]\d+)*)\s*$")


class DiffStatsLabel(QLabel):
    """Keep ordinary label sizing while painting +/- counts in semantic colors."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def sizeHint(self):
        base = super().sizeHint()
        metrics = self.fontMetrics()
        margins = self.contentsMargins()
        width = round(metrics.horizontalAdvance(self.text())) + margins.left() + margins.right() + 2
        return QSize(max(base.width(), width), max(base.height(), metrics.height() + margins.top() + margins.bottom()))

    def _fit_text(self, metrics, available_width):
        text = self.text()
        if not text or available_width <= 0 or metrics.horizontalAdvance(text) <= available_width:
            return text
        match = _TRAILING_STATS_RE.search(text)
        if match and match.start(1) > 0:
            stats_text = match.group(1)
            stats_width = metrics.horizontalAdvance(stats_text)
            if stats_width <= available_width:
                prefix = text[:match.start(1)].rstrip()
                if prefix:
                    gap = " "
                    gap_width = metrics.horizontalAdvance(gap)
                    room = available_width - stats_width - gap_width
                    if room > metrics.horizontalAdvance("…"):
                        return metrics.elidedText(prefix, Qt.TextElideMode.ElideRight, int(room)) + gap + stats_text
                return stats_text
        return metrics.elidedText(text, Qt.TextElideMode.ElideRight, int(available_width))

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setFont(self.font())
            area = self.contentsRect()
            painter.setClipRect(area)
            metrics = painter.fontMetrics()
            text = self._fit_text(metrics, area.width())
            x = float(area.x())
            for part in _STATS_TOKEN_RE.split(text):
                if not part:
                    continue
                color = ADDED_COLOR if part.startswith("+") else REMOVED_COLOR if part.startswith(("−", "-")) else None
                painter.setPen(theme.color(color) if color else self.palette().windowText().color())
                width = metrics.horizontalAdvance(part)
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
