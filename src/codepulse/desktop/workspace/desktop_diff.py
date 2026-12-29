"""Turn differences rendered in the existing right-hand workspace."""
from __future__ import annotations

import re

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QLabel, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import draw_sidebar_text

ADDED_COLOR = "#00ae54"
REMOVED_COLOR = "#df2626"
_STATS_TOKEN_RE = re.compile(r"([+−-]\d+)")
_TRAILING_STATS_RE = re.compile(r"([+−-]\d+(?:\s+[+−-]\d+)*)\s*$")


def format_diff_stats(added: int, removed: int, *, file_count: int = 0) -> str:
    """Format file count and non-zero diff line counts without noisy +0 / -0."""
    added = max(0, int(added or 0))
    removed = max(0, int(removed or 0))
    file_count = max(0, int(file_count or 0))
    counts: list[str] = []
    if added > 0:
        counts.append(f"+{added}")
    if removed > 0:
        counts.append(f"-{removed}")
    if file_count > 0 and counts:
        return f"{file_count} 个文件  {' '.join(counts)}"
    if file_count > 0:
        return f"{file_count} 个文件"
    return " ".join(counts)


def _stats_font(base_font):
    font = type(base_font)(base_font)
    try:
        font.setFeature(font.Tag.fromString("tnum"), 1)
    except Exception:
        pass
    return font


class DiffStatsLabel(QLabel):
    """Keep ordinary label sizing while painting +/- counts in semantic colors."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)

    def sizeHint(self):
        from PySide6.QtGui import QFontMetricsF

        base = super().sizeHint()
        metrics = QFontMetricsF(_stats_font(self.font()))
        margins = self.contentsMargins()
        width = int(-(-metrics.horizontalAdvance(self.text()) // 1)) + margins.left() + margins.right() + 2
        height = int(-(-metrics.height() // 1)) + margins.top() + margins.bottom()
        return QSize(max(base.width(), width), max(base.height(), height))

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
            painter.setFont(_stats_font(self.font()))
            area = self.contentsRect()
            painter.setClipRect(area)
            metrics = painter.fontMetrics()
            text = self._fit_text(metrics, area.width())
            x = float(area.x())
            for part in _STATS_TOKEN_RE.split(text):
                if not part:
                    continue
                if part.startswith("+"):
                    color = theme.color(ADDED_COLOR)
                elif part.startswith(("−", "-")):
                    color = theme.color(REMOVED_COLOR)
                else:
                    color = theme.token_color("muted")
                painter.setPen(color)
                width = metrics.horizontalAdvance(part)
                draw_sidebar_text(
                    painter, QRectF(x, area.y(), width + 1.0, area.height()), part,
                    shift_text=text,
                )
                x += width


class DiffRatioBar(QWidget):
    """Compact proportional added/removed diffstat bar (e.g. for the Changes top bar)."""

    def __init__(self, parent=None, *, width: int = 28, height: int = 4):
        super().__init__(parent)
        self._added = 0
        self._removed = 0
        self.setFixedSize(width, max(12, height))
        self._bar_h = float(height)

    def set_counts(self, added: int, removed: int) -> None:
        added = max(0, int(added or 0))
        removed = max(0, int(removed or 0))
        if (added, removed) != (self._added, self._removed):
            self._added = added
            self._removed = removed
            self.update()

    def paintEvent(self, event) -> None:
        total = self._added + self._removed
        if total <= 0:
            return
        w = float(self.width())
        h = self._bar_h
        y = (float(self.height()) - h) * 0.5
        r = h * 0.5
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            add_color = theme.color(ADDED_COLOR)
            rem_color = theme.color(REMOVED_COLOR)
            if self._added > 0 and self._removed > 0:
                gap = 1.5
                usable = max(8.0, w - gap)
                min_seg = min(5.0, usable * 0.3)
                add_w = max(min_seg, min(usable - min_seg, usable * (self._added / total)))
                rem_w = max(min_seg, usable - add_w)
                painter.setBrush(add_color)
                painter.drawRoundedRect(QRectF(0.0, y, add_w, h), r, r)
                painter.setBrush(rem_color)
                painter.drawRoundedRect(QRectF(add_w + gap, y, rem_w, h), r, r)
            else:
                painter.setBrush(add_color if self._added > 0 else rem_color)
                painter.drawRoundedRect(QRectF(0.0, y, w, h), r, r)


def turn_diff_rows(files, *, explicit_presence=False):
    from codepulse.desktop.workspace.desktop_workspace_data import text_change

    rows, seen = [], set()
    for name, before, after in files:
        name = str(name)
        if name in seen:
            continue
        seen.add(name)
        # Older callers use an empty side for absent files. Checkpoint callers
        # provide None explicitly so that edits of zero-byte files remain M.
        if not explicit_presence and before is not None and after is not None:
            before, after = before or None, after or None
        rows.append(text_change(name, before, after))
    return rows


def show_turn_diff(host, title, files):
    workspace = host.file_workspace
    workspace.show_turn_changes(turn_diff_rows(files), title=title)
    return workspace
