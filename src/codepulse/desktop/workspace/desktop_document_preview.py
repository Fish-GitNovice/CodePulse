"""Actual Word/PDF pagination, separate from model-facing text extraction."""
from concurrent.futures import CancelledError
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Event

from PySide6.QtCore import QDir, QObject, QRunnable, QSize, QTemporaryDir, QThreadPool, Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QFrame, QLabel, QVBoxLayout, QWidget)

from codepulse.documents.document_text import DOCUMENT_SIZE_LIMIT, read_document
from codepulse.desktop.theme import desktop_theme as theme

# 预览为什么不用 Qt WebEngine 的 PDF 插件：插件自带的页面阴影（页面四周一圈深色）
# 和内置滚动条（带上下箭头）都写在插件自己的 UI 里，样式表够不着——在右侧面板里
# 就是一圈黑边加一条原生滚动条，跟整窗观感对不上。这里改用项目已有的 PDFium 把
# 每页渲染成位图，装进普通的滚动区：白底、无阴影，滚动条直接吃
# 正文共用的 RevealScrollBar 细条样式。
PAGE_GAP = 14            # 页间距
MAX_PAGES = 200          # 超过这个页数只提示，不再建占位
MAX_PAGE_WIDTH = 2000    # 单页渲染上限，防止超宽页面吃掉一大块位图
KEEP_BAND = 4            # 视口外保留几页的位图，其余释放


def _qimage(image):
    """PIL 位图 → QImage，不依赖 Pillow 的 Qt 绑定是否装了。"""
    from PySide6.QtGui import QImage
    rgb = image.convert('RGB')
    buffer = rgb.tobytes('raw', 'RGB')
    return QImage(buffer, rgb.width, rgb.height, rgb.width * 3,
                  QImage.Format.Format_RGB888).copy()


def read_paginated_preview(path, cancelled):
    """Conversion and disk reads run in the existing cancellable preview worker."""
    from codepulse.documents.document_layout import rendered_document
    path = Path(path)
    if path.stat().st_size > DOCUMENT_SIZE_LIMIT:
        raise ValueError('文档超过 32 MB，无法预览')
    if cancelled.is_set():
        raise CancelledError()
    result = {'path': path, 'size': path.stat().st_size, 'extracted_document': True,
              'text': '', 'truncated': False}
    if path.suffix.lower() == '.docx':
        document = read_document(path, cancelled)
        result.update(text=document.text, truncated=document.truncated)
        try:
            # Consume the immutable cached PDF while its lock is held. The UI
            # never depends on a cache file that another conversion can prune.
            with rendered_document(path, cancelled) as pdf:
                data = pdf.read_bytes()
                try:
                    from codepulse.documents.document_images import pdf_page_sizes
                    page_sizes = pdf_page_sizes(pdf, cancelled=cancelled)
                except CancelledError:
                    raise
                except Exception:
                    page_sizes = None
        except CancelledError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            return dict(result, kind='text', layout_error=str(exc))
    else:
        data = path.read_bytes()
        page_sizes = None
    if cancelled.is_set():
        raise CancelledError()
    if not data.startswith(b'%PDF-') or len(data) > DOCUMENT_SIZE_LIMIT:
        raise ValueError('排版输出不是有效 PDF 或超过 32 MB')
    if path.suffix.lower() == '.pdf':
        from pypdf import PdfReader
        from codepulse.documents.document_text import TEXT_LIMIT, MAX_PAGES as TEXT_MAX_PAGES
        from codepulse.documents.pdf_probe import probe_pdf
        # 用户提供的 PDF 可能带畸形 xref / 页树或文本流：在硬超时保护的子进程内一并提取文本。
        try:
            info = probe_pdf(path, extract_text=True, max_pages=TEXT_MAX_PAGES, text_limit=TEXT_LIMIT)
        except TypeError:
            info = probe_pdf(path)
        extracted = info.get('extracted')
        if isinstance(extracted, list):
            parts = [entry.get('text') or '' for entry in extracted]
            total_chars = sum(len(part) for part in parts)
            result.update(text='\n'.join(parts), truncated=total_chars >= TEXT_LIMIT or info.get('pages', 0) > TEXT_MAX_PAGES)
        else:
            reader = PdfReader(BytesIO(data))
            if not reader.is_encrypted or reader.decrypt(''):
                parts, remaining = [], TEXT_LIMIT
                for page in reader.pages[:TEXT_MAX_PAGES]:
                    if cancelled.is_set():
                        raise CancelledError()
                    text = page.extract_text() or ''
                    parts.append(text[:remaining])
                    remaining -= len(text)
                    if remaining <= 0:
                        break
                result.update(text='\n'.join(parts), truncated=remaining <= 0 or len(reader.pages) > TEXT_MAX_PAGES)
        try:
            from codepulse.documents.document_images import pdf_page_sizes
            page_sizes = pdf_page_sizes(path, cancelled=cancelled)
        except CancelledError:
            raise
        except Exception:
            page_sizes = None
    return dict(result, kind='pdf', pdf=data, page_sizes=page_sizes)


class _PageView(QLabel):
    """一页的占位：先按页面比例占好位置，滚到附近再填位图。"""

    def __init__(self, index, aspect, parent=None):
        super().__init__(parent)
        self.index = index
        self.aspect = aspect
        self.pixmap_page = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setScaledContents(False)
        self.setProperty('paginatedPage', True)
        # 纸是白的：位图还没到位时也按白纸占位，别让深色档先闪一片深灰。
        # `light=True` 让模板钉在浅色档取值上，主题切换不把它翻黑。
        theme.style_widget(self, 'QLabel { background:#ffffff; border:0; }', light=True)

    def fit(self, width):
        width = max(80, int(width))
        self.setFixedSize(QSize(width, max(80, int(round(width * self.aspect)))))

    def fill(self, pixmap):
        self.pixmap_page = pixmap
        self.setPixmap(pixmap)

    def release(self):
        self.pixmap_page = None
        self.clear()


class _PageRenderBridge(QObject):
    done = Signal(int, str, int, int, float, object, str)


class _PageRenderJob(QRunnable):
    def __init__(self, generation, key, source, dir_ref, index, target, dpr, cancel, bridge):
        super().__init__()
        self.setAutoDelete(True)
        self._generation = generation
        self._key = key
        self._source = source
        self._dir_ref = dir_ref
        self._index = index
        self._target = target
        self._dpr = dpr
        self._cancel = cancel
        self._bridge = bridge

    def run(self):
        if self._cancel.is_set():
            return
        try:
            from codepulse.documents.document_images import render_pdf_width
            image = render_pdf_width(self._source, self._index, self._target, cancelled=self._cancel)
            if self._cancel.is_set():
                return
            qimg = _qimage(image)
        except CancelledError:
            return
        except Exception as exc:
            try:
                self._bridge.done.emit(self._generation, self._key, self._index, self._target, self._dpr, None, str(exc))
            except RuntimeError:
                pass
            return
        try:
            self._bridge.done.emit(self._generation, self._key, self._index, self._target, self._dpr, qimg, '')
        except RuntimeError:
            pass


class PaginatedPreview(QWidget):
    """分页预览：滚动区 + 按需渲染的页面位图。

    每页的位图只在进入视口附近时渲染，离开一段距离就释放，所以长文档既不会一次
    吃掉几百兆内存，也不会在打开时把界面卡住。
    """

    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data = b''
        self._key = None
        self._directory = None
        self._source = None
        self._pages = []
        self._rendered = {}
        self._prefetched_sizes = None
        self._render_generation = 0
        self._render_cancel = Event()
        self._in_flight = None
        self._render_bridge = _PageRenderBridge(self)
        self._render_bridge.done.connect(self._on_page_rendered, Qt.ConnectionType.QueuedConnection)
        # 位图页没有可选中文本，复制时用它兜底（由面板在载入时填提取文本）。
        self.fallback_text = ''
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._render_pending)
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(160)
        self._resize_timer.timeout.connect(self._relayout)

        from codepulse.desktop.theme.desktop_scrollbars import RevealScrollArea
        self.scroll = RevealScrollArea(self)
        self.scroll.setObjectName('paginatedScroll')
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.sheet = QWidget()
        self.sheet.setObjectName('paginatedSheet')
        self.stack = QVBoxLayout(self.sheet)
        self.stack.setContentsMargins(16, 16, 16, 16)
        self.stack.setSpacing(PAGE_GAP)
        self.stack.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.scroll.setWidget(self.sheet)
        # 纸面底色走 `style_widget` 登记模板：主题切换时 `refresh_widgets` 会重贴，
        # 不依赖面板那套一次性写入的大样式表。
        self.sheet.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        theme.style_widget(self.sheet, 'QWidget#paginatedSheet { background:@sheet_alt; border:0; }')
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.setStyleSheet('QScrollArea#paginatedScroll { background:transparent; border:0; }')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.scroll)
        self.scroll.verticalScrollBar().valueChanged.connect(self._schedule_render)

    # ---------------------------------------------------------------- 主题

    def sync_theme(self):
        """重贴纸面与页面的登记模板。

        面板整体是 `_codepulseDeferredTheme` 边界，主题切换时 `refresh_widgets`
        会跳过这棵子树；纸面底色和页面白纸都靠 `style_widget` 登记的模板，
        得由面板在 `apply_palette` 里显式叫一声，否则深色档下纸面还是浅灰。
        """
        theme.refresh_widgets(self)

    # ---------------------------------------------------------------- 载入

    def load(self, data):
        key = sha256(data).hexdigest()
        prefetched = getattr(self, '_prefetched_sizes', None)
        self._prefetched_sizes = None
        if key == self._key:
            return
        self._clear()
        if not data.startswith(b'%PDF-'):
            raise ValueError('预览内容不是有效 PDF')
        self.data = data
        self._key = key
        self._directory = QTemporaryDir(QDir.tempPath() + '/codepulse-pages-XXXXXX')
        if not self._directory.isValid():
            raise ValueError('无法创建预览目录')
        self._source = Path(self._directory.path()) / 'source.pdf'
        self._source.write_bytes(data)
        sizes = None
        if isinstance(prefetched, tuple) and len(prefetched) == 2 and prefetched[0] == data and prefetched[1]:
            sizes = prefetched[1]
        if sizes is None:
            try:
                sizes = self._page_sizes()
            except Exception as exc:
                raise ValueError(f'无法读取文档页数：{exc}') from exc
        if not sizes:
            raise ValueError('文档没有可显示的页面')
        for index, (width, height) in enumerate(sizes[:MAX_PAGES], start=1):
            aspect = height / width if width > 0 else 1.414
            page = _PageView(index, aspect)
            self.stack.addWidget(page)
            self._pages.append(page)
        self._relayout()

    def _page_sizes(self):
        from codepulse.documents.document_images import pdf_page_sizes
        return pdf_page_sizes(self._source)

    def _clear(self):
        self._render_generation += 1
        self._render_cancel.set()
        self._render_cancel = Event()
        self._in_flight = None
        self._timer.stop()
        self._resize_timer.stop()
        for page in self._pages:
            self.stack.removeWidget(page)
            page.deleteLater()
        self._pages = []
        self._rendered = {}

    # ---------------------------------------------------------------- 布局

    def _page_width(self):
        margins = self.stack.contentsMargins()
        available = self.scroll.viewport().width() - margins.left() - margins.right()
        return min(MAX_PAGE_WIDTH, max(120, available))

    def _relayout(self):
        if not self._pages:
            return
        self._render_generation += 1
        self._render_cancel.set()
        self._render_cancel = Event()
        self._in_flight = None
        width = self._page_width()
        for page in self._pages:
            page.fit(width)
            page.release()
        self._rendered = {}
        self._schedule_render()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_timer.start()

    # ---------------------------------------------------------------- 渲染

    def _schedule_render(self, *_):
        if self._pages and not self._timer.isActive():
            self._timer.start()

    def _visible_range(self):
        """返回视口覆盖的页序号区间（含少量预渲染）。"""
        if not self._pages:
            return 0, -1
        top = self.scroll.verticalScrollBar().value()
        bottom = top + self.scroll.viewport().height()
        first = last = None
        for page in self._pages:
            y = page.y()
            if y + page.height() >= top and y <= bottom:
                first = page.index if first is None else first
                last = page.index
        if first is None:
            return 0, -1
        return max(1, first - 1), min(len(self._pages), last + 1)

    def _render_pending(self):
        if not self._pages:
            return
        first, last = self._visible_range()
        if last < first:
            return
        for page in self._pages:
            if page.index < first - KEEP_BAND or page.index > last + KEEP_BAND:
                if page.pixmap_page is not None:
                    page.release()
                    self._rendered.pop(page.index, None)
        if self._in_flight is not None:
            return
        pending = [page for page in self._pages
                   if first <= page.index <= last and page.index not in self._rendered]
        if not pending:
            return
        page = pending[0]
        width = self._page_width()
        dpr = self.devicePixelRatioF()
        target = min(MAX_PAGE_WIDTH, max(120, int(round(width * dpr))))
        self._in_flight = (self._render_generation, page.index, target)
        job = _PageRenderJob(
            self._render_generation,
            self._key or '',
            self._source,
            self._directory,
            page.index,
            target,
            dpr,
            self._render_cancel,
            self._render_bridge,
        )
        QThreadPool.globalInstance().start(job)

    def _on_page_rendered(self, generation, key, index, target, dpr, qimg, error):
        if generation != self._render_generation or key != (self._key or ''):
            return
        self._in_flight = None
        if error:
            self.failed.emit(f'第 {index} 页渲染失败：{error}')
            self._rendered[index] = True
            return
        if qimg is None or not (1 <= index <= len(self._pages)):
            self._render_pending()
            return
        page = self._pages[index - 1]
        pixmap = QPixmap.fromImage(qimg)
        pixmap.setDevicePixelRatio(dpr)
        page.fill(pixmap)
        self._rendered[index] = True
        self._render_pending()

    # ---------------------------------------------------------------- 交互

    def selected_text(self):
        return ''

    def copy_selection(self):
        """版面页是位图，没有选区可复制：退回到整份提取文本。

        和「文字」页签里按一次复制的结果一致；提取文本由面板在载入时提供，
        预览自己不重复解析 PDF。
        """
        from PySide6.QtWidgets import QApplication
        text = self.fallback_text or ''
        if text:
            QApplication.clipboard().setText(text)
        return None

    def shutdown(self):
        self._clear()
        self.data = b''
        self._key = None
        self._directory = None
        self._source = None
