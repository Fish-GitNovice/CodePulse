"""产物卡片与面板：居中紧凑（488×158px）、四阶哑光同心圆角、内嵌托盘双列文件流。

「谁是产物」的判定在 :mod:`artifacts`（不依赖 Qt，后台定时任务也要用）；
这里只管界面——固定宽度居中面板、会话信息头、内嵌托盘与无框双列文件/图片条目。
"""
from __future__ import annotations

from math import ceil
from pathlib import Path
from weakref import WeakSet

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor, QCursor, QDesktopServices, QFont, QFontMetricsF, QImageReader,
    QPainter, QPainterPath, QPen, QPixmap, QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication, QGridLayout, QHBoxLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from codepulse.artifacts import (
    ARTIFACT_TOOLS, IMPLICIT_ARTIFACT_TOOLS, artifact_path, artifact_snapshot, artifact_summary,
    history_artifact_entries, history_artifact_records, history_artifacts,
    resolve_artifact_source, verification_note,
)
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, PopupToggle, popup_open
from codepulse.desktop.theme.desktop_tooltip import anchored_position
from codepulse.desktop.theme.desktop_typography import (
    apply_font_weight, control_font, draw_text_centred, set_ui_height, ui_px,
    visual_centre_shift,
)
from codepulse.desktop.theme.desktop_ui import draw_chevron
from codepulse.desktop.workspace.desktop_workspace_data import IMAGE_SUFFIXES, WorkspaceJob

__all__ = [
    'ARTIFACT_TOOLS', 'IMPLICIT_ARTIFACT_TOOLS', 'ArtifactCard', 'ArtifactImageCard', 'ArtifactPanel',
    'artifact_description', 'artifact_icon', 'artifact_note', 'artifact_path', 'artifact_snapshot',
    'artifact_summary', 'artifact_type_meta', 'event_artifact', 'event_artifact_snapshot',
    'event_artifact_summary', 'file_size', 'history_artifact_entries', 'history_artifact_records',
    'history_artifacts', 'is_image_artifact', 'open_artifact', 'open_artifact_folder',
    'resolve_artifact_source', 'workspace_for',
]

_TYPE_META: dict[str, tuple[str, str]] = {
    '.html': ('HTML', 'HTML 交互网页'),
    '.htm': ('HTML', 'HTML 交互网页'),
    '.xhtml': ('HTML', '网页文档'),
    '.md': ('MD', 'Markdown 文档'),
    '.markdown': ('MD', 'Markdown 文档'),
    '.mdx': ('MDX', 'Markdown 文档'),
    '.pdf': ('PDF', 'PDF 文档'),
    '.doc': ('DOC', 'Word 文档'),
    '.docx': ('DOC', 'Word 文档'),
    '.odt': ('DOC', '富文本文档'),
    '.rtf': ('RTF', '富文本文档'),
    '.xls': ('XLS', '电子表格'),
    '.xlsx': ('XLS', '电子表格'),
    '.xlsm': ('XLS', '电子表格'),
    '.csv': ('CSV', 'CSV 数据表'),
    '.tsv': ('TSV', 'TSV 数据表'),
    '.ppt': ('PPT', '幻灯片文稿'),
    '.pptx': ('PPT', '幻灯片文稿'),
    '.key': ('KEY', '幻灯片文稿'),
    '.svg': ('SVG', 'SVG 矢量图'),
    '.mp4': ('MP4', 'MP4 视频'),
    '.webm': ('WEBM', 'WebM 视频'),
    '.mkv': ('MKV', 'MKV 视频'),
    '.mov': ('MOV', 'MOV 视频'),
    '.m4v': ('M4V', 'M4V 视频'),
    '.mp3': ('MP3', 'MP3 音频'),
    '.wav': ('WAV', 'WAV 音频'),
    '.flac': ('FLAC', 'FLAC 音频'),
    '.aac': ('AAC', 'AAC 音频'),
    '.ogg': ('OGG', 'OGG 音频'),
    '.m4a': ('M4A', 'M4A 音频'),
    '.py': ('PY', 'Python 脚本'),
    '.ipynb': ('IPY', 'Jupyter 笔记本'),
    '.js': ('JS', 'JavaScript 文件'),
    '.mjs': ('JS', 'JavaScript 文件'),
    '.cjs': ('JS', 'JavaScript 文件'),
    '.ts': ('TS', 'TypeScript 文件'),
    '.tsx': ('TSX', 'React 组件'),
    '.jsx': ('JSX', 'React 组件'),
    '.vue': ('VUE', 'Vue 组件'),
    '.css': ('CSS', 'CSS 样式表'),
    '.scss': ('SCSS', 'SCSS 样式表'),
    '.less': ('LESS', 'LESS 样式表'),
    '.json': ('JSON', 'JSON 数据'),
    '.jsonl': ('JSON', 'JSONL 数据'),
    '.xml': ('XML', 'XML 文档'),
    '.yaml': ('YML', 'YAML 配置'),
    '.yml': ('YML', 'YAML 配置'),
    '.toml': ('TOML', 'TOML 配置'),
    '.sql': ('SQL', 'SQL 脚本'),
    '.sh': ('SH', 'Shell 脚本'),
    '.ps1': ('PS1', 'PowerShell 脚本'),
    '.bat': ('BAT', '批处理脚本'),
    '.zip': ('ZIP', 'ZIP 压缩包'),
    '.tar': ('TAR', 'TAR 归档'),
    '.gz': ('GZ', 'GZ 压缩包'),
    '.7z': ('7Z', '7Z 压缩包'),
    '.rar': ('RAR', 'RAR 压缩包'),
    '.txt': ('TXT', '纯文本文件'),
    '.log': ('LOG', '日志文件'),
}

_DOC_BADGE_COLORS: dict[str, tuple[str, str]] = {
    '.html': ('#f97316', 'HTML'),
    '.htm': ('#f97316', 'HTML'),
    '.xhtml': ('#f97316', 'HTML'),
    '.md': ('#0ea5e9', 'MD'),
    '.markdown': ('#0ea5e9', 'MD'),
    '.mdx': ('#0ea5e9', 'MDX'),
    '.pdf': ('#f43f5e', 'PDF'),
    '.doc': ('#3b82f6', 'DOC'),
    '.docx': ('#3b82f6', 'DOC'),
    '.xls': ('#22c55e', 'XLS'),
    '.xlsx': ('#22c55e', 'XLS'),
    '.xlsm': ('#22c55e', 'XLS'),
    '.csv': ('#22c55e', 'CSV'),
    '.tsv': ('#22c55e', 'TSV'),
    '.ppt': ('#f97316', 'PPT'),
    '.pptx': ('#f97316', 'PPT'),
    '.py': ('#3b82f6', 'PY'),
    '.js': ('#eab308', 'JS'),
    '.mjs': ('#eab308', 'JS'),
    '.ts': ('#3b82f6', 'TS'),
    '.tsx': ('#06b6d4', 'TSX'),
    '.jsx': ('#06b6d4', 'JSX'),
    '.vue': ('#10b981', 'VUE'),
    '.css': ('#8b5cf6', 'CSS'),
    '.json': ('#eab308', 'JSON'),
    '.svg': ('#ec4899', 'SVG'),
    '.mp4': ('#a855f7', 'MP4'),
    '.webm': ('#a855f7', 'WEBM'),
    '.zip': ('#f59e0b', 'ZIP'),
    '.txt': ('#94a3b8', 'TXT'),
}


def is_image_artifact(path: Path | str) -> bool:
    return Path(path).suffix.lower() in IMAGE_SUFFIXES


def artifact_type_meta(path: Path | str) -> tuple[str, str]:
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        ext = suffix.lstrip('.').upper()
        return (ext or 'IMG', '图片素材')
    meta = _TYPE_META.get(suffix)
    if meta is not None:
        return meta
    ext = suffix.lstrip('.').upper()[:4]
    return (ext or 'FILE', '交付文件')


def _doc_badge_spec(path: Path) -> tuple[str, str]:
    suffix = Path(path).suffix.lower()
    spec = _DOC_BADGE_COLORS.get(suffix)
    if spec is not None:
        return spec
    ext = suffix.lstrip('.').upper()[:4]
    return ('#94a3b8', ext or 'FILE')


def _artifact_location_label(path: Path, root: Path | None) -> str:
    try:
        resolved = Path(path).resolve()
    except OSError:
        resolved = Path(path)
    if root is not None:
        try:
            rel = resolved.relative_to(Path(root).resolve())
            if rel.parent == Path('.'):
                return ''
            return rel.parent.as_posix() + '/'
        except (OSError, ValueError):
            pass
    return ''


def artifact_description(path: Path | str, summary: str = '', *,
                         root: Path | None = None, is_snapshot: bool = False) -> str:
    p = Path(path)
    clean_summary = ' '.join(str(summary or '').split()).strip()
    if clean_summary:
        return f'{clean_summary} · 快照' if is_snapshot else clean_summary
    _, default_desc = artifact_type_meta(p)
    loc = _artifact_location_label(p, root)
    parts = [default_desc]
    if loc:
        parts.append(loc)
    if is_snapshot:
        parts.append('快照')
    return ' · '.join(parts)


def event_artifact(event, root):
    from codepulse.agent.contracts import ToolPhase
    if event.phase != ToolPhase.END or event.result is None:
        return None
    return artifact_path(event.name, event.arguments, event.result.content, event.result.is_error, root)


def event_artifact_snapshot(event):
    from codepulse.agent.contracts import ToolPhase
    if event.phase != ToolPhase.END or event.result is None:
        return None
    return artifact_snapshot(event.result.content)


def event_artifact_summary(event) -> str:
    from codepulse.agent.contracts import ToolPhase
    if event.phase != ToolPhase.END or event.result is None:
        return ''
    return artifact_summary(event.name, event.arguments, event.result.content)


def artifact_note(event):
    """Keep verification metadata for internal state and history restoration."""
    if event.result is None:
        return ''
    return verification_note(event.result.content)


def artifact_icon(path):
    # 和文件树共用一份判定：同一个 .docx 在侧栏和产物卡片上必须是同一个图标。
    from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
    return file_icon_kind(path)


def file_size(path):
    try:
        size = path.stat().st_size
    except OSError:
        return '文件已移动或删除'
    if size < 1000:
        return f'{size} B'
    return f'{size / 1_000_000:.1f} MB' if size >= 1_000_000 else f'{size / 1000:.1f} KB'


def _compact_file_size(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return '—'
    if size < 1000:
        return f'{size} B'
    if size >= 1_000_000:
        return f'{size / 1_000_000:.1f}M'
    return f'{round(size / 1000)}K'


def _format_total_bytes(total: int) -> str:
    if total <= 0:
        return ''
    if total < 1000:
        return f'{total} B'
    return f'{total / 1_000_000:.1f} MB' if total >= 1_000_000 else f'{total / 1000:.1f} KB'


def workspace_for(widget):
    while widget is not None:
        workspace = getattr(widget, 'file_workspace', None)
        if workspace is not None:
            return workspace
        widget = widget.parentWidget()
    return None


def open_artifact(widget, path):
    workspace = workspace_for(widget)
    if workspace is None:
        return
    if path.is_file():
        workspace.open_file(path)
    else:
        workspace.host._set_status('文件已移动或删除：' + str(path))


def open_artifact_folder(widget, path):
    folder = Path(path).resolve().parent
    opened = folder.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
    if not opened:
        workspace = workspace_for(widget)
        if workspace is not None:
            workspace.host._set_status('无法打开文件夹：' + str(folder))
    return bool(opened)


def _open_image_lightbox(widget, path: Path):
    try:
        from codepulse.desktop.chat.desktop_attachments import preview_image, read_image
        block = read_image(Path(path))
    except (OSError, ValueError):
        open_artifact(widget, path)
        return
    preview_image(block, widget.window())


def _decode_image_with_dimensions(path: str):
    """Background worker: read native dimensions + safely downsampled QImage."""
    from codepulse.desktop.chat.desktop_image_strip import decode_image
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    native = reader.size()
    w = native.width() if native.isValid() and native.width() > 0 else 0
    h = native.height() if native.isValid() and native.height() > 0 else 0
    image = decode_image(path)
    if image is not None and not image.isNull() and (w <= 0 or h <= 0):
        w, h = image.width(), image.height()
    return image, w, h


def _palette_tokens() -> dict[str, QColor]:
    """Four-step matte material palette aligned with codepulse (15).html."""
    dark = theme.is_dark()
    if theme.animation_enabled():
        if dark:
            return {
                'panel_bg': QColor(20, 24, 38, 148),
                'panel_border': QColor(255, 255, 255, 38),
                'panel_rim': QColor(255, 255, 255, 36),
                'well_bg': QColor(8, 11, 20, 97),
                'well_border': QColor(255, 255, 255, 22),
                'row_hover': QColor(255, 255, 255, 24),
                'row_hover_ring': QColor(255, 255, 255, 30),
                'pill_bg': QColor(255, 255, 255, 20),
                'thumb_ring': QColor(255, 255, 255, 56),
                'doc_bg': QColor(255, 255, 255, 28),
                'doc_border': QColor(255, 255, 255, 46),
                'sheen': QColor(255, 255, 255, 22),
                'ink': QColor('#f5f7fc'),
                'ink_hover': QColor('#ffffff'),
                'muted': QColor('#939db2'),
                'faint': QColor('#6c778f'),
                'positive': QColor('#34d399'),
            }
        return {
            'panel_bg': QColor(255, 255, 255, 192),
            'panel_border': QColor(15, 23, 42, 26),
            'panel_rim': QColor(255, 255, 255, 220),
            'well_bg': QColor(246, 247, 249, 175),
            'well_border': QColor(15, 23, 42, 16),
            'row_hover': QColor(255, 255, 255, 215),
            'row_hover_ring': QColor(15, 23, 42, 18),
            'pill_bg': QColor(15, 23, 42, 14),
            'thumb_ring': QColor(15, 23, 42, 24),
            'doc_bg': QColor('#ffffff'),
            'doc_border': QColor(15, 23, 42, 28),
            'sheen': QColor(15, 23, 42, 8),
            'ink': QColor('#18191d'),
            'ink_hover': QColor('#09090b'),
            'muted': QColor('#767d8a'),
            'faint': QColor('#9ca3af'),
            'positive': QColor('#16a34a'),
        }
    if dark:
        return {
            'panel_bg': QColor('#141417'),
            'panel_border': QColor(255, 255, 255, 22),
            'panel_rim': QColor(255, 255, 255, 14),
            'well_bg': QColor('#0f0f12'),
            'well_border': QColor(255, 255, 255, 12),
            'row_hover': QColor(255, 255, 255, 15),
            'row_hover_ring': QColor(255, 255, 255, 17),
            'pill_bg': QColor(255, 255, 255, 15),
            'thumb_ring': QColor(255, 255, 255, 36),
            'doc_bg': QColor('#1d1d23'),
            'doc_border': QColor(255, 255, 255, 28),
            'sheen': QColor(255, 255, 255, 22),
            'sheen_well': QColor(255, 255, 255, 10),
            'sheen_border': QColor(255, 255, 255, 62),
            'ink': QColor('#eeeef2'),
            'ink_hover': QColor('#ffffff'),
            'muted': QColor('#7e7e8a'),
            'faint': QColor('#555560'),
            'positive': QColor('#34d399'),
        }
    return {
        'panel_bg': QColor('#f6f6f8'),
        'panel_border': QColor(0, 0, 0, 22),
        'panel_rim': QColor(255, 255, 255, 235),
        'well_bg': QColor('#ffffff'),
        'well_border': QColor(0, 0, 0, 16),
        'row_hover': QColor('#f3f3f6'),
        'row_hover_ring': QColor(0, 0, 0, 16),
        'pill_bg': QColor(0, 0, 0, 14),
        'thumb_ring': QColor(0, 0, 0, 20),
        'doc_bg': QColor('#fafafa'),
        'doc_border': QColor(0, 0, 0, 28),
        'sheen': QColor(255, 255, 255, 195),
        'sheen_well': QColor(15, 23, 42, 8),
        'sheen_border': QColor(0, 0, 0, 46),
        'ink': QColor('#1f1f23'),
        'ink_hover': QColor('#111114'),
        'muted': QColor('#6e6e77'),
        'faint': QColor('#9a9aa3'),
        'positive': QColor('#16a34a'),
    }


def _paint_folded_doc_icon(painter: QPainter, rect: QRectF, path: Path) -> None:
    """Paint the folded-paper document glyph with a colored format pill (from codepulse 15)."""
    accent_hex, label = _doc_badge_spec(path)
    accent = QColor(accent_hex)
    tokens = _palette_tokens()

    # Preserve 20:22 aspect ratio centered inside the 24x24 thumb box
    w = rect.width() * 0.83
    h = rect.height() * 0.92
    x = rect.x() + (rect.width() - w) / 2.0
    y = rect.y() + (rect.height() - h) / 2.0

    # Map SVG 24x26 coordinates into (x, y, w, h)
    sx = w / 24.0
    sy = h / 26.0

    def pt(vx: float, vy: float) -> QPointF:
        return QPointF(x + vx * sx, y + vy * sy)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    # Paper silhouette
    page = QPainterPath()
    page.moveTo(pt(4.5, 1.5))
    page.lineTo(pt(14.5, 1.5))
    page.lineTo(pt(20.5, 7.5))
    page.lineTo(pt(20.5, 22.5))
    page.quadTo(pt(20.5, 24.5), pt(18.5, 24.5))
    page.lineTo(pt(4.5, 24.5))
    page.quadTo(pt(2.5, 24.5), pt(2.5, 22.5))
    page.lineTo(pt(2.5, 3.5))
    page.quadTo(pt(2.5, 1.5), pt(4.5, 1.5))
    page.closeSubpath()

    painter.fillPath(page, tokens['doc_bg'])
    painter.setPen(QPen(tokens['doc_border'], 1.05))
    painter.drawPath(page)

    # Folded top-right ear
    fold = QPainterPath()
    fold.moveTo(pt(14.5, 1.7))
    fold.lineTo(pt(14.5, 6.3))
    fold.quadTo(pt(14.5, 7.5), pt(15.7, 7.5))
    fold.lineTo(pt(20.3, 7.5))
    painter.fillPath(fold, tokens['pill_bg'])
    painter.setPen(QPen(tokens['doc_border'], 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.drawPath(fold)

    # Two subtle content rules
    rule_color = QColor(tokens['faint'])
    rule_color.setAlpha(132)
    painter.setPen(QPen(rule_color, max(1.0, 1.15 * sx), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    painter.drawLine(pt(6.0, 7.4), pt(11.2, 7.4))
    painter.drawLine(pt(6.0, 10.2), pt(13.6, 10.2))

    # Colored format pill + crisp micro label (measured in SVG units so 4-letter tags never clip)
    badge_rect = QRectF(x + 2.8 * sx, y + 12.8 * sy, 17.4 * sx, 8.8 * sy)
    badge_fill = QColor(accent)
    badge_fill.setAlpha(46)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(badge_fill)
    painter.drawRoundedRect(badge_rect, 2.5 * sx, 2.5 * sy)

    font = QFont()
    font.setFamilies(['Inter', 'Segoe UI', 'Arial', 'sans-serif'])
    font.setPixelSize(max(6, round((5.2 if len(label) >= 4 else 5.8) * sy)))
    font.setWeight(QFont.Weight.Bold)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    painter.setFont(font)
    painter.setPen(accent)
    painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, label)
    painter.restore()


class _ArtifactMoreButton(QPushButton):
    """产物行右侧「更多」按钮：悬停微底 + 居中三点图标。"""

    def __init__(self, parent=None, *, is_open=None, embedded=False):
        super().__init__('', parent)
        self._is_open = is_open
        self._embedded = bool(embedded)
        self.setObjectName('artifactMore')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def paintEvent(self, event):
        opened = bool(self._is_open and self._is_open())
        hovered = self.underMouse() or self.hasFocus() or opened
        pressed = self.isDown()
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if pressed or hovered:
                radius = ui_px(5.5 if self._embedded else 8)
                if self._embedded:
                    fill = QColor(tokens['pill_bg'])
                    if pressed:
                        fill.setAlpha(min(255, fill.alpha() + 18))
                    theme.paint_surface(painter, self.rect(), radius, fill=fill, border=None)
                else:
                    fill = theme.token_color('artifact_pressed' if pressed else 'artifact_pill_hover')
                    border = (theme.token_color('artifact_border') if theme.animation_enabled()
                              else QColor(255, 255, 255, 14 if pressed else 10) if theme.is_dark()
                              else QColor(0, 0, 0, 16 if pressed else 12))
                    theme.paint_surface(painter, self.rect(), radius, fill=fill, border=border, width=1.0)
            dot_color = tokens['ink'] if (hovered or pressed) else tokens['muted']
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(dot_color)
            ratio = painter.device().devicePixelRatioF() or 1.0
            cx = round((self.width() / 2.0) * ratio) / ratio
            cy = round((self.height() / 2.0) * ratio) / ratio
            dot_r = max(0.95, ui_px(1.0))
            step = ui_px(3.5)
            for dx in (-step, 0.0, step):
                painter.drawEllipse(QPointF(cx + dx, cy), dot_r, dot_r)


class _ArtifactActionButton(QPushButton):
    """Whisper-quiet 22x22 / 26x26 icon button (folder / copy / check / chevron)."""

    def __init__(self, kind: str, parent=None, *, tooltip: str = '', small: bool = False):
        super().__init__('', parent)
        self._kind = kind
        self._small = bool(small)
        self._expanded = True
        self._checked_flash = False
        self._base_tooltip = tooltip
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        if tooltip:
            self.setToolTip(tooltip)
            self.setAccessibleName(tooltip)

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded != bool(expanded):
            self._expanded = bool(expanded)
            self.update()

    def flash_confirmed(self, label: str = '已复制') -> None:
        self._checked_flash = True
        self.setToolTip(label)
        self.update()
        QTimer.singleShot(1200, self, self._clear_flash)

    def _clear_flash(self) -> None:
        if not isValid(self):
            return
        self._checked_flash = False
        if self._base_tooltip:
            self.setToolTip(self._base_tooltip)
        self.update()

    def paintEvent(self, event):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        hovered = self.underMouse() or self.hasFocus()
        pressed = self.isDown()
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = ui_px(5.5 if self._small else 7)
            if pressed or hovered:
                fill = QColor(tokens['pill_bg'])
                if pressed:
                    fill.setAlpha(min(255, fill.alpha() + 18))
                theme.paint_surface(painter, self.rect(), radius, fill=fill, border=None)
            ink_color = tokens['positive'] if self._checked_flash else (
                tokens['ink'] if (hovered or pressed) else tokens['muted']
            )
            if self._checked_flash:
                pen = QPen(ink_color, 1.55, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                cx, cy = self.width() / 2.0, self.height() / 2.0
                s = max(2.6, self.width() * 0.17)
                path = QPainterPath()
                path.moveTo(cx - s * 1.1, cy + s * 0.1)
                path.lineTo(cx - s * 0.25, cy + s * 0.95)
                path.lineTo(cx + s * 1.2, cy - s * 0.85)
                painter.drawPath(path)
            elif self._kind == 'chevron':
                draw_chevron(
                    painter,
                    QPointF(self.rect().center()),
                    direction='down' if self._expanded else 'right',
                    color=ink_color,
                    size=max(3.4, ui_px(3.9)),
                )
            else:
                icon_px = ui_px(12.5 if self._small else 14)
                paint_icon(
                    painter, self._kind, ink_color.name(),
                    QRect((self.width() - icon_px) // 2, (self.height() - icon_px) // 2, icon_px, icon_px),
                )


def _draw_meta_aligned(painter: QPainter, rect: QRect, text: str, align: Qt.AlignmentFlag) -> None:
    """Draw meta text locked to the CJK/Latin composite visual midline so siblings stay level."""
    if not text:
        return
    painter.save()
    painter.translate(0.0, -visual_centre_shift(painter.font()))
    painter.drawText(QRectF(rect), align, text)
    painter.restore()


class _MetaPrefixLabel(QWidget):
    """Non-interactive meta prefix (`用时 … · … 步 ·`) laid out cleanly before the space link."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._text = ''
        self.setObjectName('artifactMetaPrefix')
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        set_ui_height(self, 18)
        self.hide()

    def set_text_fit(self, text: str) -> None:
        self._text = text
        if not text:
            self.setFixedWidth(0)
            self.hide()
            return
        font = control_font(11.5)
        w = max(1, ceil(QFontMetricsF(font).horizontalAdvance(text)))
        set_ui_height(self, 18)
        self.setFixedWidth(w)
        self.show()
        self.update()

    def paintEvent(self, event):
        if not self._text:
            return
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setFont(control_font(11.5))
            painter.setPen(tokens['muted'])
            _draw_meta_aligned(painter, self.rect(), self._text, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)


class _SpaceLinkButton(QPushButton):
    """Clickable workspace path link inside the header meta row (copies full path)."""

    def __init__(self, parent=None):
        super().__init__('', parent)
        self._copied = False
        self.setObjectName('artifactSpaceLink')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setToolTip('点击复制工作区路径')
        set_ui_height(self, 18)

    def set_text_fit(self, text: str) -> None:
        self.setText(text)
        font = control_font(11.5)
        set_ui_height(self, 18)
        w = ceil(QFontMetricsF(font).horizontalAdvance(text)) + ui_px(8)
        self.setFixedWidth(max(ui_px(24), w))

    def flash_copied(self) -> None:
        self._copied = True
        self.update()
        QTimer.singleShot(900, self, self._clear_copied)

    def _clear_copied(self) -> None:
        if not isValid(self):
            return
        self._copied = False
        self.update()

    def paintEvent(self, event):
        hovered = self.underMouse() or self.hasFocus()
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if hovered:
                theme.paint_surface(painter, self.rect(), ui_px(4), fill=tokens['pill_bg'], border=None)
            font = control_font(11.5)
            painter.setFont(font)
            color = tokens['positive'] if self._copied else (tokens['ink'] if hovered else tokens['muted'])
            painter.setPen(color)
            _draw_meta_aligned(painter, self.rect(), self.text(), Qt.AlignmentFlag.AlignCenter)


class ArtifactCard(QPushButton):
    """无框极简产物行：独立构造时保留 48px 圆角卡，嵌入面板内呈 36px 双列紧凑行。"""

    COMPACT_HEIGHT = 48
    ROW_HEIGHT = 36
    THUMB_SIZE = 24

    def __init__(self, path, parent=None, note='', snapshot=None, *,
                 summary='', root=None, embedded=False):
        super().__init__(parent)
        self.path = Path(path)
        self.snapshot = snapshot
        self.resolved_path = self.path
        self.is_snapshot = False
        self.size_text = ''
        self.compact_size_text = ''
        self.note = note
        self.summary = ' '.join(str(summary or '').split()).strip()
        self.root = Path(root) if root is not None else None
        self._embedded = bool(embedded)
        self._single_span = False
        self.setObjectName('artifactCard')
        set_ui_height(self, self.ROW_HEIGHT if self._embedded else self.COMPACT_HEIGHT)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._refresh_source()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu_at_cursor)
        self.clicked.connect(self._open_card)
        self._menu = None
        self._keyboard_focus = False
        self._controls_key = None

        self.more_button = _ArtifactMoreButton(
            self, is_open=lambda: popup_open(self._menu), embedded=self._embedded,
        )
        self.more_button.setToolTip('更多操作')
        self.more_button.setAccessibleName(f'{self.path.name}，更多文件操作')
        self.more_button.clicked.connect(self._show_menu)
        self.more_button.installEventFilter(self)
        self.more_button.hide()
        PopupToggle.attach(self.more_button, lambda: popup_open(self._menu), self._close_menu)

        self.copy_button = None
        if self._embedded:
            self.copy_button = _ArtifactActionButton('copy', self, tooltip='复制路径', small=True)
            self.copy_button.setObjectName('artifactCopyPathBtn')
            self.copy_button.clicked.connect(self._copy_path)
            self.copy_button.installEventFilter(self)
            self.copy_button.hide()

        self._sync_controls()

    def _refresh_source(self):
        target, is_snapshot = resolve_artifact_source(self.path, self.snapshot)
        self.resolved_path = target
        self.is_snapshot = is_snapshot
        new_size = file_size(target)
        new_compact = _compact_file_size(target)
        if new_size != self.size_text or new_compact != self.compact_size_text:
            self.size_text = new_size
            self.compact_size_text = new_compact
            self.update()
        self.setAccessibleName(f'{self.path.name}，{self.size_text}')
        tooltip_lines = [str(self.path)]
        if self.summary:
            tooltip_lines.append(self.summary)
        if is_snapshot:
            tooltip_lines.append('原路径文件已被修改或覆盖，点击打开本会话交付快照')
        self.setToolTip('\n'.join(tooltip_lines))
        return target, is_snapshot

    def _open_card(self):
        target, _is_snapshot = self._refresh_source()
        open_artifact(self, target)

    def _copy_path(self):
        QApplication.clipboard().setText(str(self.path))
        if self.copy_button is not None:
            self.copy_button.flash_confirmed('已复制路径')
        workspace = workspace_for(self)
        host = getattr(workspace, 'host', None) if workspace is not None else None
        if host is not None and hasattr(host, '_set_status'):
            host._set_status(f'已复制路径：{self.path.name}')

    def _hover_action_buttons(self) -> tuple[QPushButton, ...]:
        return (self.copy_button,) if self.copy_button is not None else ()

    def _is_hovered(self):
        if (self.underMouse() or self.more_button.underMouse()
                or self._keyboard_focus
                or self.more_button.hasFocus() or popup_open(self._menu)):
            return True
        return any(btn.underMouse() or btn.hasFocus() for btn in self._hover_action_buttons())

    def _sync_more_visibility(self):
        visible = self.isVisible() and self._is_hovered()
        self.more_button.setVisible(visible)
        for btn in self._hover_action_buttons():
            btn.setVisible(visible)
        self.update()

    def _sync_controls(self):
        from codepulse.desktop.workspace.desktop_workspace import icon
        pill_h = ui_px(22) if self._embedded else min(ui_px(28), max(22, self.height() - ui_px(16)))
        self.more_button.setFixedSize(pill_h, pill_h)
        more_px = ui_px(13 if self._embedded else 15)
        dpr = self.devicePixelRatioF()
        key = (theme.current(), theme.animation_enabled(), more_px, dpr)
        if key != self._controls_key:
            self._controls_key = key
            self.more_button.setIcon(icon('more', theme.token('muted'), dpr, more_px))
            self.more_button.setIconSize(QSize(more_px, more_px))
        if self._embedded:
            right_edge = self.width() - ui_px(7)
            center_y = (self.height() - pill_h) // 2
            more_x = max(ui_px(8), right_edge - pill_h)
            self.more_button.move(more_x, center_y)
            if self.copy_button is not None:
                self.copy_button.setFixedSize(pill_h, pill_h)
                self.copy_button.move(max(ui_px(8), more_x - ui_px(1) - pill_h), center_y)
        else:
            more_x = max(ui_px(10), self.width() - ui_px(12) - pill_h)
            self.more_button.move(more_x, (self.height() - pill_h) // 2)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.PaletteChange, QEvent.Type.FontChange):
            self._controls_key = None
            self._sync_controls()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._sync_more_visibility()

    def mouseMoveEvent(self, event):
        if not self.more_button.isVisible() and self.rect().contains(event.position().toPoint()):
            self._sync_more_visibility()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        QTimer.singleShot(0, self, self._sync_more_visibility)

    def event(self, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove):
            if not self.more_button.isVisible():
                self._sync_more_visibility()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.WindowDeactivate):
            QTimer.singleShot(0, self, self._sync_more_visibility)
        return super().event(event)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._keyboard_focus = event.reason() in {
            Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.ShortcutFocusReason}
        self._sync_more_visibility()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._keyboard_focus = False
        QTimer.singleShot(0, self, self._sync_more_visibility)

    def eventFilter(self, watched, event):
        if (watched is self.more_button or watched in self._hover_action_buttons()) and event.type() in (
                QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            QTimer.singleShot(0, self, self._sync_more_visibility)
        elif watched is self._menu and event.type() == QEvent.Type.Hide:
            QTimer.singleShot(0, self, self._sync_more_visibility)
        return super().eventFilter(watched, event)

    def _menu_actions(self, target: Path, is_snapshot: bool):
        folder_target = self.path if self.path.parent.is_dir() else target
        actions = [
            ('打开文件夹', lambda: open_artifact_folder(self, folder_target)),
            ('复制文件路径', lambda: QApplication.clipboard().setText(str(self.path))),
        ]
        icons = [
            ('artifactOpenFolder', '打开文件夹', 'folder_open'),
            ('artifactCopyPath', '复制文件路径', 'copy'),
        ]
        if is_snapshot and self.path.is_file():
            actions.append(('打开当前磁盘文件', lambda: open_artifact(self, self.path)))
            icons.append(('artifactOpenCurrent', '打开当前磁盘文件', 'open_file'))
        return actions, icons

    def build_menu(self):
        from codepulse.desktop.workspace.desktop_workspace import icon
        from codepulse.glass.controls import GlassSessionPopup
        from codepulse.desktop.theme.desktop_popup import MENU_ROW_STYLE
        target, is_snapshot = self._refresh_source()
        actions, icons = self._menu_actions(target, is_snapshot)
        menu = GlassSessionPopup(self, actions, width=168 if len(actions) > 2 else 156, compact=True)
        menu.setObjectName('artifactMenu')
        menu.trigger = self.more_button
        hover_only_style = (
            MENU_ROW_STYLE
            .replace('QPushButton:hover, QPushButton:focus', 'QPushButton:hover')
            .replace('padding: 0 12px;', 'padding: 0 8px;')
            + 'QPushButton { font-size:13px; border-radius:6px; }\n'
        )
        for row, (obj_name, label, icon_kind) in zip(menu.rows, icons):
            row.setObjectName(obj_name)
            row.setAccessibleName(label)
            theme.style_widget(row, hover_only_style)
            row.setIcon(icon(icon_kind, theme.token('ink'), self.devicePixelRatioF(), 15))
            row.setIconSize(QSize(15, 15))
        return menu

    def _show_menu(self):
        self._close_menu()
        self.more_button.show()
        self._menu = self.build_menu()
        self._menu.installEventFilter(self)
        anchor = QRect(self.more_button.mapToGlobal(self.more_button.rect().topLeft()), self.more_button.size())
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        self._menu.move(anchored_position(self._menu.size(), anchor, 'below', align='end',
                                          gap=4 - POPUP_MARGIN, bounds=screen.availableGeometry()))
        self._menu.show()

    def _show_menu_at_cursor(self, pos):
        self._close_menu()
        self._menu = self.build_menu()
        self._menu.installEventFilter(self)
        global_pos = self.mapToGlobal(pos)
        anchor = QRect(global_pos, QSize(1, 1))
        screen = QApplication.screenAt(global_pos) or QApplication.primaryScreen()
        self._menu.move(anchored_position(self._menu.size(), anchor, 'below', align='start',
                                          gap=2 - POPUP_MARGIN, bounds=screen.availableGeometry()))
        self._menu.show()

    def _close_menu(self):
        if popup_open(self._menu):
            self._menu.close()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_controls()

    def showEvent(self, event):
        super().showEvent(event)
        if self.snapshot is not None:
            self._refresh_source()

    def hideEvent(self, event):
        self._close_menu()
        super().hideEvent(event)

    def set_note(self, note):
        if note == self.note:
            return
        self.note = note
        self.update()

    def set_summary(self, summary: str):
        clean = ' '.join(str(summary or '').split()).strip()
        if clean == self.summary:
            return
        self.summary = clean
        self._refresh_source()
        self.update()

    def set_single_span(self, single: bool) -> None:
        single = bool(single)
        if self._single_span != single:
            self._single_span = single
            self.update()

    def _paint_leading_visual(self, painter: QPainter, thumb_rect: QRect) -> None:
        _paint_folded_doc_icon(painter, QRectF(thumb_rect), self.path)

    def paintEvent(self, event):
        if self._embedded:
            self._paint_embedded_row()
            return
        self._paint_standalone()

    def _paint_standalone(self):
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        hovered = self._is_hovered()
        pressed = self.isDown()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = ui_px(12)
            if not theme.paint_animation_surface(self, painter, self.rect(), radius,
                                                 hover=hovered, pressed=pressed):
                fill_token = ('artifact_pressed' if pressed else 'artifact_hover'
                              if hovered else 'artifact_bg')
                border_token = 'artifact_border_hover' if (hovered or pressed) else 'artifact_border'
                theme.paint_surface(painter, self.rect(), radius, fill=fill_token, border=border_token)
            icon_size = ui_px(20)
            paint_icon(painter, artifact_icon(self.path), theme.token('muted'),
                       QRect(ui_px(14), (self.height() - icon_size) // 2, icon_size, icon_size))
            more_space = self.more_button.width() + ui_px(16) if not self.more_button.isHidden() else ui_px(14)
            reserved_right = more_space
            text_left = ui_px(42)
            avail_width = max(0, self.width() - text_left - reserved_right)
            name_font = control_font(14)
            size_font = control_font(13)
            painter.setFont(size_font)
            size_metrics = painter.fontMetrics()
            size_w = size_metrics.horizontalAdvance(self.size_text)
            painter.setFont(name_font)
            name_metrics = painter.fontMetrics()
            show_size = avail_width >= size_w + ui_px(48)
            gap = ui_px(8)
            name_max = max(0, avail_width - size_w - gap) if show_size else avail_width
            label = name_metrics.elidedText(self.path.name, Qt.TextElideMode.ElideMiddle, name_max)
            label_w = min(name_max, name_metrics.horizontalAdvance(label))
            painter.setPen(theme.token_color('ink'))
            draw_text_centred(painter, QRect(text_left, 0, max(0, label_w + 2), self.height()), label)
            if show_size:
                size_x = text_left + label_w + gap
                painter.setFont(size_font)
                painter.setPen(theme.token_color('muted'))
                draw_text_centred(painter, QRect(size_x, 0, size_w + 2, self.height()), self.size_text)

    def _paint_embedded_row(self):
        """Borderless 36px row inside recessed tray: 24px icon + name + fixed 46px tail."""
        hovered = self._is_hovered()
        pressed = self.isDown()
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            if hovered or pressed:
                fill = QColor(tokens['row_hover'])
                if pressed and theme.is_dark():
                    fill.setAlpha(min(255, fill.alpha() + 12))
                theme.paint_surface(
                    painter, self.rect(), ui_px(6),
                    fill=fill, border=tokens['row_hover_ring'], width=1.0,
                )

            thumb_size = ui_px(self.THUMB_SIZE)
            thumb_x = ui_px(5)
            thumb_y = (self.height() - thumb_size) // 2
            self._paint_leading_visual(painter, QRect(thumb_x, thumb_y, thumb_size, thumb_size))

            text_left = thumb_x + thumb_size + ui_px(9)
            tail_w = ui_px(46)
            right_edge = self.width() - ui_px(7)
            text_right = max(text_left, right_edge - tail_w - ui_px(4))

            name_font = control_font(12.5)
            painter.setFont(name_font)
            name_metrics = painter.fontMetrics()
            avail_w = max(0, text_right - text_left)
            if self._single_span and avail_w >= ui_px(220):
                # When only 1 artifact exists, span full well width cleanly with quiet inline caption
                subtitle = self.summary or artifact_type_meta(self.path)[1]
                name_max = max(ui_px(80), int(avail_w * 0.56))
                name_text = name_metrics.elidedText(self.path.name, Qt.TextElideMode.ElideMiddle, name_max)
                name_w = min(avail_w, name_metrics.horizontalAdvance(name_text))
                painter.setPen(tokens['ink_hover'] if hovered else tokens['ink'])
                draw_text_centred(painter, QRect(text_left, 0, name_w + 2, self.height()), name_text)
                if subtitle:
                    sub_left = text_left + name_w + ui_px(10)
                    sub_avail = max(0, text_right - sub_left)
                    if sub_avail >= ui_px(48):
                        sub_font = control_font(11.5)
                        painter.setFont(sub_font)
                        sub_text = painter.fontMetrics().elidedText(subtitle, Qt.TextElideMode.ElideRight, sub_avail)
                        painter.setPen(tokens['faint'])
                        draw_text_centred(painter, QRect(sub_left, 0, sub_avail + 2, self.height()), sub_text)
            else:
                name_text = name_metrics.elidedText(self.path.name, Qt.TextElideMode.ElideMiddle, avail_w)
                painter.setPen(tokens['ink_hover'] if hovered else tokens['ink'])
                draw_text_centred(painter, QRect(text_left, 0, avail_w + 2, self.height()), name_text)

            # Right tail: show compact size at rest, replaced cleanly by copy + more on hover
            actions_visible = not self.more_button.isHidden()
            if not actions_visible and self.compact_size_text:
                size_font = control_font(11)
                painter.setFont(size_font)
                painter.setPen(tokens['faint'])
                size_rect = QRect(right_edge - tail_w, 0, tail_w, self.height())
                draw_text_centred(
                    painter, size_rect, self.compact_size_text,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                )


class ArtifactImageCard(ArtifactCard):
    """内嵌托盘中的图片条目：同高 36px，左侧 24x24 异步缩略图 + 1px 内圈描边。"""

    def __init__(self, path, parent=None, note='', snapshot=None, *,
                 summary='', root=None):
        self._pixmap: QPixmap | None = None
        self._decode_failed = False
        self._dimensions: tuple[int, int] = (0, 0)
        self._scaled_cache: dict[tuple[int, int, float], QPixmap] = {}
        self._decode_ticket = 0
        self._active_job: WorkspaceJob | None = None
        super().__init__(path, parent, note, snapshot=snapshot, summary=summary, root=root, embedded=True)
        self.setObjectName('artifactImageCard')
        self._start_decode()

    def _menu_actions(self, target: Path, is_snapshot: bool):
        actions, icons = super()._menu_actions(target, is_snapshot)
        actions.append(('查看大图', self._open_lightbox))
        icons.append(('artifactLightboxMenu', '查看大图', 'image'))
        return actions, icons

    def _open_lightbox(self):
        target, _ = self._refresh_source()
        _open_image_lightbox(self, target)

    def _refresh_source(self):
        prev = getattr(self, 'resolved_path', None)
        target, is_snapshot = super()._refresh_source()
        if prev is not None and target != prev and hasattr(self, '_decode_ticket'):
            self._pixmap = None
            self._decode_failed = False
            self._dimensions = (0, 0)
            self._scaled_cache.clear()
            self._start_decode()
        return target, is_snapshot

    def _start_decode(self):
        target = self.resolved_path
        if not target.is_file():
            self._decode_failed = True
            return
        if self._active_job is not None:
            self._active_job.cancelled.set()
        self._decode_ticket += 1
        ticket = self._decode_ticket
        path_str = str(target)
        job = WorkspaceJob('artifact_image', ticket, lambda _cancelled: _decode_image_with_dimensions(path_str))
        job.signals.completed.connect(self._on_decoded, Qt.ConnectionType.QueuedConnection)
        self._active_job = job
        QThreadPool.globalInstance().start(job)

    def _on_decoded(self, payload):
        if not isValid(self):
            return
        _kind, ticket, result, error = payload
        if ticket != self._decode_ticket:
            return
        self._active_job = None
        if error or not result:
            self._decode_failed = True
            self.update()
            return
        image, width, height = result
        self._dimensions = (int(width or 0), int(height or 0))
        if image is None or image.isNull():
            self._decode_failed = True
            self._pixmap = None
        else:
            self._decode_failed = False
            self._pixmap = QPixmap.fromImage(image)
            self._scaled_cache.clear()
        self.update()

    def _paint_leading_visual(self, painter: QPainter, thumb_rect: QRect) -> None:
        from codepulse.desktop.workspace.desktop_workspace import paint_icon
        tokens = _palette_tokens()
        rect = QRectF(thumb_rect)
        radius = float(ui_px(5.5))
        painter.save()
        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        painter.setClipPath(clip)
        painter.fillRect(rect, tokens['well_bg'])

        if self._pixmap is not None and not self._pixmap.isNull():
            dpr = self.devicePixelRatioF() or 1.0
            tw = max(1, round(rect.width() * dpr))
            th = max(1, round(rect.height() * dpr))
            key = (tw, th, dpr)
            scaled = self._scaled_cache.get(key)
            if scaled is None:
                scaled = self._pixmap.scaled(
                    tw, th, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                scaled.setDevicePixelRatio(dpr)
                self._scaled_cache[key] = scaled
            sw = scaled.width() / dpr
            sh = scaled.height() / dpr
            dx = rect.x() + (rect.width() - sw) / 2.0
            dy = rect.y() + (rect.height() - sh) / 2.0
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(QRectF(dx, dy, sw, sh), scaled, QRectF(scaled.rect()))
        else:
            icon_sz = ui_px(15)
            paint_icon(
                painter, 'image_color', theme.token('muted'),
                QRect(thumb_rect.x() + (thumb_rect.width() - icon_sz) // 2,
                      thumb_rect.y() + (thumb_rect.height() - icon_sz) // 2,
                      icon_sz, icon_sz),
            )
        painter.restore()
        theme.paint_surface(painter, rect, radius, fill=None, border=tokens['thumb_ring'], width=1.0)


class _ArtifactHeader(QWidget):
    """顶部会话信息区：标题 + 折叠态计数胶囊 + 用时/步数/可点击工作区路径 + 右侧控制按钮。"""

    toggled = Signal()
    openFolderRequested = Signal()

    EXPANDED_HEIGHT = 60
    COLLAPSED_HEIGHT = 48

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('artifactPanelHeader')
        set_ui_height(self, self.EXPANDED_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._title_text = '交付成果'
        self._collapsed_pill_text = ''
        self._duration_text = ''
        self._steps_text = ''
        self._space_text = ''
        self._space_full = ''
        self._expanded = True

        outer = QHBoxLayout(self)
        outer.setContentsMargins(ui_px(16), ui_px(10), ui_px(12), ui_px(8))
        outer.setSpacing(ui_px(10))

        # Left column: Title + Meta row
        self._brief = QWidget(self)
        self._brief.setStyleSheet('background: transparent; border: none;')
        brief_layout = QVBoxLayout(self._brief)
        brief_layout.setContentsMargins(0, 0, 0, 0)
        brief_layout.setSpacing(ui_px(2))

        self._title_spacer = QWidget(self._brief)
        self._title_spacer.setStyleSheet('background: transparent; border: none;')
        set_ui_height(self._title_spacer, 22)
        brief_layout.addWidget(self._title_spacer)

        self._meta_widget = QWidget(self._brief)
        self._meta_widget.setStyleSheet('background: transparent; border: none;')
        set_ui_height(self._meta_widget, 18)
        meta_layout = QHBoxLayout(self._meta_widget)
        meta_layout.setContentsMargins(0, 0, 0, 0)
        meta_layout.setSpacing(0)
        self._meta_prefix = _MetaPrefixLabel(self._meta_widget)
        meta_layout.addWidget(self._meta_prefix, 0, Qt.AlignmentFlag.AlignVCenter)
        self.space_button = _SpaceLinkButton(self._meta_widget)
        self.space_button.clicked.connect(self._copy_space_path)
        self.space_button.hide()
        meta_layout.addWidget(self.space_button, 0, Qt.AlignmentFlag.AlignVCenter)
        meta_layout.addStretch(1)
        self._meta_layout = meta_layout
        brief_layout.addWidget(self._meta_widget)

        outer.addWidget(self._brief, 1, Qt.AlignmentFlag.AlignVCenter)

        # Right controls
        controls = QWidget(self)
        controls.setStyleSheet('background: transparent; border: none;')
        ctrl_layout = QHBoxLayout(controls)
        ctrl_layout.setContentsMargins(0, 0, 0, 0)
        ctrl_layout.setSpacing(ui_px(2))

        self.all_button = QPushButton(controls)
        self.all_button.setObjectName('artifactShowAll')
        self.all_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.all_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.all_button.hide()
        ctrl_layout.addWidget(self.all_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.session_all_button = QPushButton(controls)
        self.session_all_button.setObjectName('artifactShowSessionAll')
        self.session_all_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.session_all_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.session_all_button.hide()
        ctrl_layout.addWidget(self.session_all_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.folder_button = _ArtifactActionButton('folder_open', controls, tooltip='打开所在目录')
        self.folder_button.setObjectName('artifactPanelFolder')
        self.folder_button.setFixedSize(ui_px(26), ui_px(26))
        self.folder_button.clicked.connect(self.openFolderRequested.emit)
        ctrl_layout.addWidget(self.folder_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.toggle_button = _ArtifactActionButton('chevron', controls, tooltip='收起面板')
        self.toggle_button.setObjectName('artifactPanelToggle')
        self.toggle_button.setFixedSize(ui_px(26), ui_px(26))
        self.toggle_button.clicked.connect(self.toggled.emit)
        ctrl_layout.addWidget(self.toggle_button, 0, Qt.AlignmentFlag.AlignVCenter)

        outer.addWidget(controls, 0, Qt.AlignmentFlag.AlignVCenter)
        self._controls = controls

        link_style = (
            'QPushButton { background:transparent; border:0; border-radius:6px; color:@muted;'
            ' font-size:11.5px; padding:4px 7px; }'
            'QPushButton:hover { color:@ink; background:@artifact_pill_hover; }'
        )
        theme.style_widget(self.all_button, link_style)
        theme.style_widget(self.session_all_button, link_style)

    def _copy_space_path(self) -> None:
        if not self._space_full:
            return
        QApplication.clipboard().setText(self._space_full)
        self.space_button.flash_copied()
        workspace = workspace_for(self)
        host = getattr(workspace, 'host', None) if workspace is not None else None
        if host is not None and hasattr(host, '_set_status'):
            host._set_status(f'已复制工作区：{self._space_text}')

    def set_header_info(
        self,
        *,
        title: str,
        collapsed_pill: str,
        duration: str,
        steps: str,
        space: str,
        space_full: str,
    ) -> None:
        self._title_text = title or '交付成果'
        self._collapsed_pill_text = collapsed_pill
        self._duration_text = duration
        self._steps_text = steps
        self._space_text = space
        self._space_full = space_full
        self._sync_meta_row()
        self.update()

    def _prefix_meta_text(self) -> str:
        parts = []
        if self._duration_text:
            parts.append(self._duration_text if self._duration_text.startswith('用时') else f'用时 {self._duration_text}')
        if self._steps_text:
            parts.append(self._steps_text)
        return ' · '.join(parts)

    def _sync_meta_row(self) -> None:
        prefix = self._prefix_meta_text()
        full_prefix = f'{prefix} ·' if (prefix and self._space_text) else prefix
        self._meta_prefix.set_text_fit(full_prefix)
        if self._space_text:
            self.space_button.set_text_fit(self._space_text)
            self.space_button.setVisible(self._expanded)
        else:
            self.space_button.hide()
        self._meta_layout.activate()

    def set_expanded(self, expanded: bool) -> None:
        expanded = bool(expanded)
        if self._expanded != expanded:
            self._expanded = expanded
            set_ui_height(self, self.EXPANDED_HEIGHT if expanded else self.COLLAPSED_HEIGHT)
            self._meta_widget.setVisible(expanded)
            self.folder_button.setVisible(expanded)
            self._sync_meta_row()
            self.toggle_button.set_expanded(expanded)
            self.toggle_button.setToolTip('收起面板' if expanded else '展开面板')
            self.toggle_button.setAccessibleName('收起面板' if expanded else '展开面板')
            self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            sz = ui_px(26)
            self.toggle_button.setFixedSize(sz, sz)
            self.folder_button.setFixedSize(sz, sz)
            self._sync_meta_row()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            child = self.childAt(event.position().toPoint())
            if child is None or child in (self, self._brief, self._title_spacer, self._meta_widget):
                self.toggled.emit()
                return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            left = self._brief.x() if self._brief.width() > 0 else ui_px(16)
            right = (self._controls.x() - ui_px(10)) if self._controls.width() > 0 else (self.width() - ui_px(16))
            avail_w = max(0, right - left)

            title_rect = self._title_spacer.geometry()
            title_y = self._brief.y() + title_rect.y()
            title_h = title_rect.height() if title_rect.height() > 0 else ui_px(19)
            if not self._expanded:
                title_y = 0
                title_h = self.height()

            title_font = control_font(13.5)
            apply_font_weight(title_font, 500)
            painter.setFont(title_font)
            title_metrics = painter.fontMetrics()

            if not self._expanded and self._collapsed_pill_text:
                pill_font = control_font(11)
                painter.setFont(pill_font)
                pill_w = painter.fontMetrics().horizontalAdvance(self._collapsed_pill_text)
                gap = ui_px(8)
                show_pill = avail_w >= pill_w + gap + ui_px(60)
                t_max = max(0, avail_w - (pill_w + gap if show_pill else 0))

                painter.setFont(title_font)
                t_draw = title_metrics.elidedText(self._title_text, Qt.TextElideMode.ElideRight, t_max)
                t_used = min(t_max, title_metrics.horizontalAdvance(t_draw))
                painter.setPen(tokens['ink'])
                draw_text_centred(painter, QRect(left, title_y, max(0, t_used + 2), title_h), t_draw)

                if show_pill:
                    painter.setFont(pill_font)
                    painter.setPen(tokens['faint'])
                    draw_text_centred(
                        painter,
                        QRect(left + t_used + gap, title_y, pill_w + 2, title_h),
                        self._collapsed_pill_text,
                    )
                return

            if avail_w > 0:
                t_draw = title_metrics.elidedText(self._title_text, Qt.TextElideMode.ElideRight, avail_w)
                painter.setPen(tokens['ink'])
                draw_text_centred(painter, QRect(left, title_y, avail_w + 2, title_h), t_draw)


class _ArtifactWell(QWidget):
    """Recessed inner tray (.ap-well) with concentric 10px radius and subtle pointer sheen."""

    def __init__(self, parent=None, *, surface=None):
        super().__init__(parent)
        self._surface = surface
        self.setObjectName('artifactPanelWell')
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def paintEvent(self, event):
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = ui_px(10)
            theme.paint_surface(
                painter, self.rect(), radius,
                fill=tokens['well_bg'], border=tokens['well_border'], width=1.0,
            )
            surface = self._surface
            if surface is not None and surface._sheen_opacity > 0.01:
                sheen_color = QColor(tokens.get('sheen_well', tokens['sheen']))
                sheen_color.setAlpha(round(sheen_color.alpha() * surface._sheen_opacity))
                if sheen_color.alpha() > 0:
                    local_pos = QPointF(self.mapFrom(surface, surface._pointer_pos.toPoint()))
                    clip = QPainterPath()
                    clip.addRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), max(1.0, radius - 1), max(1.0, radius - 1))
                    painter.save()
                    painter.setClipPath(clip)
                    grad = QRadialGradient(local_pos, float(ui_px(220)))
                    grad.setColorAt(0.0, sheen_color)
                    grad.setColorAt(0.75, QColor(0, 0, 0, 0))
                    painter.fillRect(self.rect(), grad)
                    painter.restore()


class _ArtifactSurface(QWidget):
    """488px fixed-width centered matte container with subtree pointer-tracking glow."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('artifactPanelSurface')
        self.setMinimumWidth(0)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self._hovered = False
        self._sheen_opacity = 0.0
        self._pointer_pos = QPointF(0.0, 0.0)
        self._well: QWidget | None = None
        self._tracked: WeakSet[QWidget] = WeakSet()
        self._sheen_timer = QTimer(self)
        self._sheen_timer.setInterval(16)
        self._sheen_timer.timeout.connect(self._step_sheen)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def track_subtree(self, root: QWidget) -> None:
        """Install hover/move filter on descendants so child widgets never swallow pointer sheen."""
        for obj in (root, *root.findChildren(QWidget)):
            if obj not in self._tracked:
                self._tracked.add(obj)
                obj.setMouseTracking(True)
                obj.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
                obj.installEventFilter(self)

    def _set_hovered(self, hovered: bool, pos: QPointF | None = None) -> None:
        if pos is not None:
            self._pointer_pos = pos
        if hovered != self._hovered:
            self._hovered = hovered
            if not self._sheen_timer.isActive():
                self._sheen_timer.start()
        elif hovered:
            self.update()
            if self._well is not None:
                self._well.update()

    def _step_sheen(self) -> None:
        target = 1.0 if self._hovered else 0.0
        step = 0.14 if self._hovered else 0.10
        if abs(self._sheen_opacity - target) <= step:
            self._sheen_opacity = target
            self._sheen_timer.stop()
        elif self._sheen_opacity < target:
            self._sheen_opacity = min(1.0, self._sheen_opacity + step)
        else:
            self._sheen_opacity = max(0.0, self._sheen_opacity - step)
        self.update()
        if self._well is not None:
            self._well.update()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.HoverEnter, QEvent.Type.HoverMove, QEvent.Type.Enter, QEvent.Type.MouseMove):
            if hasattr(event, 'position') and isinstance(watched, QWidget):
                mapped = QPointF(watched.mapTo(self, event.position().toPoint()))
            else:
                mapped = QPointF(self.mapFromGlobal(QCursor.pos()))
            self._set_hovered(True, mapped)
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.Leave):
            if self.isVisible():
                local = self.mapFromGlobal(QCursor.pos())
                if not self.rect().contains(local):
                    self._set_hovered(False)
        elif kind == QEvent.Type.WindowDeactivate:
            self._set_hovered(False)
        return super().eventFilter(watched, event)

    def enterEvent(self, event):
        self._set_hovered(True, event.position())
        super().enterEvent(event)

    def mouseMoveEvent(self, event):
        self._set_hovered(True, event.position())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        local = self.mapFromGlobal(QCursor.pos())
        if not self.rect().contains(local):
            self._set_hovered(False)
        super().leaveEvent(event)

    def paintEvent(self, event):
        tokens = _palette_tokens()
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = ui_px(16)
            if theme.animation_enabled():
                theme.paint_animation_surface(self, painter, self.rect(), radius)
            else:
                theme.paint_surface(
                    painter, self.rect(), radius,
                    fill=tokens['panel_bg'], border=tokens['panel_border'], width=1.0,
                )
                clip = QPainterPath()
                clip.addRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), radius - 1, radius - 1)
                painter.save()
                painter.setClipPath(clip)
                if theme.is_dark():
                    glaze = QRadialGradient(0.0, 0.0, max(self.width(), self.height()) * 0.9)
                    glaze.setColorAt(0.0, QColor(255, 255, 255, 9))
                    glaze.setColorAt(0.6, QColor(255, 255, 255, 0))
                    painter.fillRect(self.rect(), glaze)
                else:
                    glaze = QRadialGradient(0.0, 0.0, max(self.width(), self.height()) * 0.95)
                    glaze.setColorAt(0.0, QColor(255, 255, 255, 190))
                    glaze.setColorAt(0.65, QColor(255, 255, 255, 0))
                    painter.fillRect(self.rect(), glaze)
                painter.setPen(QPen(tokens['panel_rim'], 1.0))
                painter.drawLine(QPointF(radius, 1.0), QPointF(self.width() - radius, 1.0))
                painter.restore()

            if self._sheen_opacity > 0.01:
                clip = QPainterPath()
                clip.addRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), radius - 1, radius - 1)
                painter.save()
                painter.setClipPath(clip)
                sheen_c = QColor(tokens['sheen'])
                sheen_c.setAlpha(round(sheen_c.alpha() * self._sheen_opacity))
                sheen = QRadialGradient(self._pointer_pos, float(ui_px(260)))
                sheen.setColorAt(0.0, sheen_c)
                sheen.setColorAt(0.72, QColor(0, 0, 0, 0))
                painter.fillRect(self.rect(), sheen)
                painter.restore()

                # Subtle cursor-following border glow around the panel edge
                border_c = QColor(tokens.get('sheen_border', tokens['panel_border']))
                border_c.setAlpha(round(border_c.alpha() * self._sheen_opacity))
                if border_c.alpha() > 0:
                    border_grad = QRadialGradient(self._pointer_pos, float(ui_px(220)))
                    border_grad.setColorAt(0.0, border_c)
                    border_grad.setColorAt(0.75, QColor(0, 0, 0, 0))
                    painter.save()
                    pen = QPen()
                    pen.setWidthF(1.0)
                    pen.setBrush(border_grad)
                    painter.setPen(pen)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
                    painter.restore()


class ArtifactPanel(QWidget):
    """固定 488×158px 居中面板：会话信息头 + 内嵌圆角托盘 + 双列无框文件/图片行。"""

    changed = Signal()
    MAX_INLINE = 4
    PANEL_WIDTH = 488
    PANEL_HEIGHT = 158
    COLLAPSED_HEIGHT = 48

    def __init__(self, parent=None):
        super().__init__(parent)
        self.paths: list[Path] = []
        self.cards: list[ArtifactCard] = []
        self.image_cards: list[ArtifactImageCard] = []
        self.file_cards: list[ArtifactCard] = []
        self._snapshots: dict[Path, object] = {}
        self._summaries: dict[Path, str] = {}
        self.root: Path | None = None
        self.columns = 2
        self._expanded = True
        self._topic_override = ''
        self._duration_override = ''
        self._steps_override = ''
        self._space_override = ''
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 0)
        outer.setSpacing(0)
        outer.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)

        self.surface = _ArtifactSurface(self)
        self.surface.setMaximumWidth(ui_px(self.PANEL_WIDTH))
        outer.addWidget(self.surface, 1)

        surface_layout = QVBoxLayout(self.surface)
        surface_layout.setContentsMargins(0, 0, 0, 0)
        surface_layout.setSpacing(0)

        self.header = _ArtifactHeader(self.surface)
        self.header.toggled.connect(self._toggle_expanded)
        self.header.openFolderRequested.connect(self.open_primary_folder)
        surface_layout.addWidget(self.header)

        self.all_button = self.header.all_button
        self.all_button.clicked.connect(self.show_all)
        self.session_all_button = self.header.session_all_button
        self.session_all_button.clicked.connect(self.show_session_artifacts)
        self.toggle_button = self.header.toggle_button
        self.folder_button = self.header.folder_button

        # Recessed tray (.ap-well) with 6px outer gutter
        self._well_wrap = QWidget(self.surface)
        self._well_wrap.setStyleSheet('background: transparent; border: none;')
        well_wrap_layout = QVBoxLayout(self._well_wrap)
        well_wrap_layout.setContentsMargins(ui_px(6), 0, ui_px(6), ui_px(6))
        well_wrap_layout.setSpacing(0)

        self.body = _ArtifactWell(self._well_wrap, surface=self.surface)
        self.surface._well = self.body
        self._well_vbox = QVBoxLayout(self.body)
        self._well_vbox.setContentsMargins(ui_px(5), ui_px(5), ui_px(5), ui_px(5))
        self._well_vbox.setSpacing(0)

        self._grid_host = QWidget(self.body)
        self._grid_host.setStyleSheet('background: transparent; border: none;')
        self.card_grid = QGridLayout(self._grid_host)
        self.card_grid.setContentsMargins(0, 0, 0, 0)
        self.card_grid.setHorizontalSpacing(ui_px(8))
        self.card_grid.setVerticalSpacing(ui_px(4))
        self._well_vbox.addWidget(self._grid_host, 0, Qt.AlignmentFlag.AlignTop)

        well_wrap_layout.addWidget(self.body)
        surface_layout.addWidget(self._well_wrap, 1)
        self.grid = self.card_grid
        self.surface.track_subtree(self.surface)
        self._sync_surface_dimensions()

    def set_context(
        self,
        *,
        topic: str = '',
        duration: str = '',
        steps: str = '',
        space: str = '',
    ) -> None:
        if topic:
            self._topic_override = ' '.join(str(topic).split()).strip()
        if duration:
            self._duration_override = ' '.join(str(duration).split()).strip()
        if steps:
            self._steps_override = ' '.join(str(steps).split()).strip()
        if space:
            self._space_override = ' '.join(str(space).split()).strip()
        self._update_header_copy()

    def _owner_message_row(self):
        parent = self.parentWidget()
        while parent is not None:
            if hasattr(parent, 'activity') and hasattr(parent, 'artifact_root'):
                return parent
            parent = parent.parentWidget()
        return None

    def _detect_header_info(self) -> tuple[str, str, str, str, str, str]:
        title = self._topic_override
        duration_text = self._duration_override
        steps_text = self._steps_override
        space_text = self._space_override
        space_full = ''

        workspace = workspace_for(self)
        host = getattr(workspace, 'host', None) if workspace is not None else None
        if host is not None:
            if not title:
                title_widget = getattr(host, 'chat_title', None)
                raw_title = title_widget.text().strip() if title_widget is not None else ''
                if raw_title and raw_title != '新会话':
                    title = raw_title
            if not title:
                conv = getattr(host, 'conversation', None)
                history = getattr(conv, 'history', None) or ()
                for msg in reversed(history):
                    if getattr(msg, 'role', None) == 'user' and not getattr(msg, 'tool_results', None):
                        txt = ' '.join(str(getattr(msg, 'content', '') or '').split()).strip()
                        if txt:
                            title = txt[:36] + ('…' if len(txt) > 36 else '')
                            break
            project = getattr(host, 'project', None)
            if project is not None:
                p_obj = Path(project).resolve()
                space_full = str(p_obj)
                if not space_text:
                    space_text = p_obj.name

        if not space_full and self.root is not None:
            r_obj = self.root.resolve()
            space_full = str(r_obj)
            if not space_text:
                space_text = r_obj.name
        elif not space_full and self.paths:
            parent_dir = self.paths[0].resolve().parent
            space_full = str(parent_dir)
            if not space_text:
                space_text = parent_dir.name

        row = self._owner_message_row()
        activity = getattr(row, 'activity', None) if row is not None else None
        if activity is not None:
            if not duration_text:
                elapsed = getattr(activity, 'elapsed', 0) or 0
                if elapsed >= 1:
                    try:
                        from codepulse.desktop.chat.desktop_chat_widgets import short_duration
                        duration_text = short_duration(elapsed)
                    except Exception:
                        pass
            if not steps_text:
                try:
                    attempts = activity._turn_attempts()
                    if attempts:
                        steps_text = f'{len(attempts)} 步'
                except Exception:
                    pass

        if not title:
            title = '交付成果'

        total = 0
        for p in self.paths:
            target, _ = resolve_artifact_source(p, self._snapshots.get(p))
            try:
                total += target.stat().st_size
            except OSError:
                pass
        size_label = _format_total_bytes(total)
        collapsed_pill = f'{len(self.paths)} 项 · {size_label}' if size_label else f'{len(self.paths)} 项'

        if not duration_text and not steps_text and self.paths:
            steps_text = f'{len(self.paths)} 项产出'

        return title, collapsed_pill, duration_text, steps_text, space_text, space_full

    def _sync_surface_dimensions(self) -> None:
        cap = ui_px(self.PANEL_WIDTH)
        if self.surface.maximumWidth() != cap:
            self.surface.setMaximumWidth(cap)
        if not self._expanded:
            h = ui_px(self.COLLAPSED_HEIGHT)
            self.surface.setMinimumHeight(h)
            self.surface.setMaximumHeight(h)
        elif self.columns == 2:
            h = ui_px(self.PANEL_HEIGHT)
            self.surface.setMinimumHeight(h)
            self.surface.setMaximumHeight(h)
        else:
            self.surface.setMinimumHeight(0)
            self.surface.setMaximumHeight(16_777_215)

    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        expanded = bool(expanded)
        if self._expanded == expanded:
            return
        self._expanded = expanded
        self.header.set_expanded(expanded)
        self.body.setVisible(expanded)
        self._well_wrap.setVisible(expanded)
        self.all_button.setVisible(expanded and len(self.paths) > self.MAX_INLINE)
        self.refresh_session_count()
        self._sync_surface_dimensions()
        self._update_header_copy()
        self.updateGeometry()
        self.changed.emit()

    def _toggle_expanded(self) -> None:
        self.set_expanded(not self._expanded)

    def _update_header_copy(self) -> None:
        title, collapsed_pill, duration_text, steps_text, space_text, space_full = self._detect_header_info()
        self.header.set_header_info(
            title=title,
            collapsed_pill=collapsed_pill,
            duration=duration_text,
            steps=steps_text,
            space=space_text,
            space_full=space_full,
        )

    def refresh_session_count(self) -> None:
        if not self._expanded or not self.all_button.isHidden():
            self.session_all_button.hide()
            return
        session_paths = self._session_artifact_paths()
        if len(session_paths) > len(self.paths):
            self.session_all_button.setText(f'会话全部 ({len(session_paths)})  ›')
            self.session_all_button.show()
        else:
            self.session_all_button.hide()

    def _session_artifact_paths(self) -> list[Path]:
        workspace = workspace_for(self)
        if workspace is None:
            return []
        host = getattr(workspace, 'host', None)
        conversation = getattr(host, 'conversation', None)
        history = getattr(conversation, 'history', None)
        project = getattr(host, 'project', None)
        if not history or project is None:
            return []
        try:
            records = history_artifact_records(history, project)
        except Exception:
            return []
        resolved: list[Path] = []
        for rec in records:
            effective, _ = resolve_artifact_source(rec.path, rec.snapshot)
            if effective not in resolved:
                resolved.append(effective)
        return resolved

    def open_primary_folder(self) -> bool:
        if not self.paths:
            return False
        primary = self.paths[0]
        target, _ = resolve_artifact_source(primary, self._snapshots.get(primary))
        folder_target = primary if primary.parent.is_dir() else target
        return open_artifact_folder(self, folder_target)

    def add_path(self, path, note='', snapshot=None, *, summary='', root=None):
        path = Path(path)
        if root is not None:
            self.root = Path(root)
        if snapshot is not None:
            self._snapshots[path] = snapshot
        clean_summary = ' '.join(str(summary or '').split()).strip()
        if clean_summary:
            self._summaries[path] = clean_summary

        if path in self.paths:
            for card in self.cards:
                if card.path == path:
                    if snapshot is not None:
                        card.snapshot = snapshot
                    if self.root is not None:
                        card.root = self.root
                    card._refresh_source()
                    if note:
                        card.set_note(note)
                    if clean_summary:
                        card.set_summary(clean_summary)
            self._update_header_copy()
            self.refresh_session_count()
            return

        self.paths.append(path)
        if len(self.cards) < self.MAX_INLINE:
            eff_summary = self._summaries.get(path, '')
            eff_snap = self._snapshots.get(path)
            if is_image_artifact(path):
                card: ArtifactCard = ArtifactImageCard(
                    path, self._grid_host, note, snapshot=eff_snap,
                    summary=eff_summary, root=self.root,
                )
                self.image_cards.append(card)
            else:
                card = ArtifactCard(
                    path, self._grid_host, note, snapshot=eff_snap,
                    summary=eff_summary, root=self.root, embedded=True,
                )
                self.file_cards.append(card)
            self.cards.append(card)
            self.surface.track_subtree(card)

        self.all_button.setText(f'全部 {len(self.paths)} 项  ›')
        self.all_button.setVisible(self._expanded and len(self.paths) > self.MAX_INLINE)
        self._update_header_copy()
        self.refresh_session_count()
        self.reflow(force=True)
        self.changed.emit()

    def reset(self):
        """整批换掉（定时任务的执行记录每次刷新都重算）：卡片是重建的，别留旧路径。"""
        for card in self.cards:
            self.card_grid.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self.cards, self.image_cards, self.file_cards, self.paths = [], [], [], []
        self._snapshots = {}
        self._summaries = {}
        self.all_button.hide()
        self.session_all_button.hide()
        self._update_header_copy()
        self.updateGeometry()
        self.changed.emit()

    def reflow(self, *, force=False):
        avail_w = self.width() if (self.isVisible() and self.width() > 0) else ui_px(self.PANEL_WIDTH)
        effective_w = min(avail_w, ui_px(self.PANEL_WIDTH))
        columns = 2 if effective_w >= ui_px(380) else 1
        changed_cols = (columns != self.columns)
        self.columns = columns
        self._sync_surface_dimensions()
        if not changed_cols and not force:
            return

        while self.card_grid.count():
            self.card_grid.takeAt(0)

        # Single item spans both columns so it fills the tray evenly without an empty half-box void
        single_row = columns == 2 and len(self.cards) == 1
        for index, card in enumerate(self.cards):
            card.setVisible(True)
            card.set_single_span(single_row)
            if single_row:
                self.card_grid.addWidget(card, 0, 0, 1, columns)
            else:
                self.card_grid.addWidget(card, index // columns, index % columns)

        self.card_grid.setColumnStretch(0, 1)
        self.card_grid.setColumnStretch(1, 1 if columns == 2 else 0)

        # Vertically center inside the recessed well when sparse (1-2 items)
        sparse = columns == 2 and len(self.cards) <= 2
        self._well_vbox.setAlignment(
            self._grid_host, Qt.AlignmentFlag.AlignVCenter if sparse else Qt.AlignmentFlag.AlignTop,
        )

        self.card_grid.activate()
        self._grid_host.updateGeometry()
        self.body.updateGeometry()
        self.surface.updateGeometry()
        self.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()
        self.changed.emit()

    def showEvent(self, event):
        super().showEvent(event)
        self._update_header_copy()
        self.reflow(force=True)
        self.refresh_session_count()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.reflow(force=True)

    def show_all(self):
        workspace = workspace_for(self)
        if workspace is not None:
            resolved = [resolve_artifact_source(p, self._snapshots.get(p))[0] for p in self.paths]
            workspace.show_artifacts(resolved)

    def show_session_artifacts(self):
        workspace = workspace_for(self)
        if workspace is None:
            return
        session_paths = self._session_artifact_paths()
        if session_paths:
            workspace.show_artifacts(session_paths)
        else:
            self.show_all()
