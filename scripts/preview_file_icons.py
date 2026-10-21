"""Native-size file glyphs and real sidebar rows in both palettes."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from codepulse import desktop_theme as theme
from codepulse.desktop_aether import ProjectRow
from codepulse.desktop_typography import load_user_fonts, text_font
from codepulse.desktop_workspace import icon


class Glyph(QWidget):
    def __init__(self, name, size=16):
        super().__init__()
        self.name, self.size = name, size
        self.setFixedSize(size + 12, 36)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            icon(self.name, theme.token('ink_soft'), self.devicePixelRatioF(), self.size).paint(
                painter, 6, (self.height() - self.size) // 2, self.size, self.size)


def label(text, size=14, muted=False):
    widget = QLabel(text)
    widget.setFont(text_font(size))
    widget.setStyleSheet('color:' + theme.token('muted' if muted else 'ink') + ';background:transparent;')
    return widget


def main():
    app = QApplication([])
    app.setStyle('Fusion')
    load_user_fonts()
    output = Path('.codepulse/ui-preview/file-icons').resolve()
    output.mkdir(parents=True, exist_ok=True)
    for mode in ('light', 'dark'):
        theme.set_theme(mode)
        host = QWidget()
        host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        host.setObjectName('fileIconPreview')
        host.setStyleSheet('QWidget#fileIconPreview {background:' + theme.token('canvas') + ';}')
        rows = QVBoxLayout(host)
        rows.setContentsMargins(28, 24, 28, 24)
        rows.setSpacing(14)
        rows.addWidget(label('目录与文件图标', 20))
        rows.addWidget(label('统一轮廓、轻量填色，按实际尺寸绘制', muted=True))
        columns = QHBoxLayout()
        columns.setSpacing(36)
        side = QVBoxLayout()
        side.setSpacing(6)
        side.addWidget(label('工作区', muted=True))
        for title, expanded, symbol, active in [('默认工作区', False, 'project', False),
                                                ('lab-agent', True, 'folder', True),
                                                ('文档资料', False, 'folder', False)]:
            row = ProjectRow(title, 3, expanded=expanded, symbol=symbol)
            row.setProperty('projectActive', active)
            side.addWidget(row)
        side.addStretch()
        columns.addLayout(side, 1)
        files = QGridLayout()
        files.setHorizontalSpacing(8)
        files.setVerticalSpacing(2)
        for index, (name, text) in enumerate([('directory', '目录结构'), ('folder_open', 'src'),
                                             ('folder_closed', 'assets'), ('code', 'main.py'),
                                             ('file', 'README.md'), ('image', 'cover.png')]):
            files.addWidget(Glyph(name), index, 0)
            files.addWidget(label(text), index, 1)
        files.setColumnStretch(1, 1)
        columns.addLayout(files, 1)
        rows.addLayout(columns)
        rows.addWidget(label('图案细节 · 24px', muted=True))
        details = QHBoxLayout()
        for name in ('folder_closed', 'folder_open', 'file', 'code', 'image', 'directory'):
            details.addWidget(Glyph(name, 24))
        details.addStretch()
        rows.addLayout(details)
        host.resize(780, 440)
        host.show()
        for _ in range(6):
            app.processEvents()
        path = output / f'{mode}.png'
        host.grab().save(str(path))
        print(path)
        host.close()


if __name__ == '__main__':
    main()
