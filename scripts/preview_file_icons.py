"""Native-size file glyphs, artifact cards and sidebar rows in both palettes."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.shell.desktop_aether import ProjectRow
from codepulse.desktop.workspace.desktop_artifacts import ArtifactCard
from codepulse.desktop.workspace.desktop_file_icons import file_icon_kind
from codepulse.desktop.theme.desktop_typography import load_user_fonts, text_font
from codepulse.desktop.workspace.desktop_workspace import icon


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


def capture_file_cards(app, mode, output):
    examples = [
        ('项目说明.md', '14.9 KB'), ('plane-war.html', '29.7 KB'),
        ('main.py', '8.2 KB'), ('app.ts', '12.4 KB'),
        ('settings.yaml', '1.6 KB'), ('项目报告.docx', '42.8 KB'),
        ('统计报表.xlsx', '18.3 KB'), ('界面截图.png', '236.5 KB'),
        ('演示视频.mp4', '4.2 MB'), ('notes.txt', '2.1 KB'),
    ]
    host = QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.setObjectName('fileCardPreview')
    host.setStyleSheet('QWidget#fileCardPreview {background:' + theme.token('canvas') + ';}')
    layout = QVBoxLayout(host)
    layout.setContentsMargins(24, 20, 24, 20)
    layout.setSpacing(14)
    layout.addWidget(label('文件图标 · 完整套系', 20))
    layout.addWidget(label('统一实心文件页、浅色折角与白色符号', muted=True))
    cards = QGridLayout()
    cards.setSpacing(10)
    for index, (name, size) in enumerate(examples):
        card = ArtifactCard(Path(name), host)
        card.size_text = size
        cards.addWidget(card, index // 2, index % 2)
    cards.setColumnStretch(0, 1)
    cards.setColumnStretch(1, 1)
    layout.addLayout(cards)
    sizes = QGridLayout()
    sizes.setHorizontalSpacing(8)
    sizes.setVerticalSpacing(0)
    for row, size in enumerate((16, 20, 34)):
        sizes.addWidget(label(f'{size} px', muted=True), row, 0)
        for column, (name, _) in enumerate(examples, 1):
            sizes.addWidget(Glyph(file_icon_kind(Path(name)), size), row, column)
    layout.addLayout(sizes)
    host.resize(860, 1)
    host.show()
    for _ in range(6):
        app.processEvents()
    path = output / f'{mode}-files.png'
    host.grab().save(str(path))
    print(path)
    host.close()
    host.deleteLater()


def main():
    app = QApplication([])
    app.setStyle('Fusion')
    load_user_fonts()
    output = Path('.codepulse/ui-preview/file-icons').resolve()
    output.mkdir(parents=True, exist_ok=True)
    for mode in ('light', 'dark'):
        theme.set_theme(mode)
        capture_file_cards(app, mode, output)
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
