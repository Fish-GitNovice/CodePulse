"""Lazy embedded browser, with navigation and a quiet new-page surface."""
from pathlib import Path
import re

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QProgressBar, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from . import desktop_theme as theme

# 启动期预热的隐藏视图（含 profile）。首次创建 QWebEngineView/Profile 会同步
# 加载 QtWebEngine 资源并拉起浏览器与渲染子进程——主窗口已经显示后再做这件事，
# 毛玻璃窗口会被 DWM 重合成，用户看到整窗闪一下。把初始化挪到启动画面期间，
# 首次打开网址就只剩常规加载。全局引用防止视图被垃圾回收。
_prewarmed = None


def prewarm_web_engine():
    """主窗口可见之前把 Chromium 拉起来（桌面端 main() 在启动画面期间调用）。

    建一个隐藏视图加载 about:blank 即可触发子进程创建；信号连接留给
    `_ensure_view` 收养时再做，预热阶段不依赖任何工作区状态。组件未安装时
    静默跳过。
    """
    global _prewarmed
    if _prewarmed is not None:
        return
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
    except ImportError:
        return
    view = QWebEngineView()
    profile = QWebEngineProfile(view)
    view.setPage(QWebEnginePage(profile, view))
    view.load(QUrl('about:blank'))
    _prewarmed = view


def take_prewarmed_view():
    global _prewarmed
    view, _prewarmed = _prewarmed, None
    return view


def discard_prewarmed_view():
    """浏览器从未用过就关窗时，把预热视图删掉，让 Chromium 进程随之退出。"""
    global _prewarmed
    if _prewarmed is not None:
        view, _prewarmed = _prewarmed, None
        view.deleteLater()


def browser_url(raw, root):
    """Resolve local paths before URL schemes (including Windows drive letters)."""
    text = raw.strip().strip('"')
    if not text:
        return QUrl()
    path = Path(text).expanduser()
    if path.is_absolute() or re.match(r'^[A-Za-z]:[\\/]', text):
        return QUrl.fromLocalFile(str(path.resolve()))
    if (Path(root) / path).is_file():
        return QUrl.fromLocalFile(str((Path(root) / path).resolve()))
    if re.match(r'^(https?|file)://', text, re.I):
        return QUrl(text)
    if re.match(r'^[a-z][a-z\d+.-]*:', text, re.I) and not re.match(r'^localhost:\d+', text):
        raise ValueError('支持 http、https 和本地文件地址')
    if not re.search(r'\s', text) and ('.' in text or text.startswith('localhost')):
        return QUrl.fromUserInput(('http://' if text.startswith(('localhost', '127.')) else 'https://') + text)
    return QUrl('https://www.google.com/search?q=' + bytes(QUrl.toPercentEncoding(text)).decode())


class WorkspaceBrowser(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.root = Path(owner.host.project)
        self.view = None
        self._loading = False
        self.setObjectName('workspaceBrowser')
        self.setAcceptDrops(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        bar = QWidget()
        bar.setObjectName('workspaceBrowserBar')
        head = QHBoxLayout(bar)
        head.setContentsMargins(18, 12, 18, 12)
        head.setSpacing(10)
        self.back_button = owner._tool('back', '后退 (Alt+←)', self.back, head)
        self.forward_button = owner._tool('forward', '前进 (Alt+→)', self.forward, head)
        self.back_button.setEnabled(False)
        self.forward_button.setEnabled(False)
        self.url = QLineEdit()
        self.url.setObjectName('workspaceBrowserUrl')
        self.url.setPlaceholderText('搜索或输入网址')
        self.url.setAccessibleName('搜索或输入网址')
        self.url.setMinimumWidth(40)
        self.url.setFixedHeight(34)
        self.url.returnPressed.connect(self.open_location)
        head.addWidget(self.url, 1)
        self.reload_button = owner._tool('refresh', '刷新 (Ctrl+R)', self.reload, head)
        self.menu_button = owner._tool('more', '浏览器菜单', self.show_menu, head)
        layout.addWidget(bar)
        self.progress = QProgressBar()
        self.progress.setObjectName('workspaceBrowserProgress')
        self.progress.setFixedHeight(2)
        self.progress.setTextVisible(False)
        self.progress.hide()
        layout.addWidget(self.progress)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        self.empty = QWidget()
        column = QVBoxLayout(self.empty)
        column.setContentsMargins(24, 24, 24, 24)
        column.setSpacing(24)
        column.addStretch(1)
        self.mark = QLabel()
        self.mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        column.addWidget(self.mark)
        self.hint = QLabel('输入网址，或打开对话中的链接')
        self.hint.setObjectName('workspaceBrowserHint')
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setWordWrap(True)
        column.addWidget(self.hint)
        self.retry = QPushButton('重新加载')
        self.retry.setObjectName('workspaceBrowserAction')
        self.retry.clicked.connect(self.reload)
        self.retry.hide()
        column.addWidget(self.retry, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch(1)
        self.pages.addWidget(self.empty)
        for sequence, callback in [('Ctrl+L', self.setFocus_url), ('Alt+Left', self.back),
                                   ('Alt+Right', self.forward), ('Ctrl+R', self.reload)]:
            shortcut = QShortcut(QKeySequence(sequence), self, activated=callback)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.sync_theme()

    def sync_theme(self):
        from .desktop_workspace import icon_pixmap
        self.mark.setPixmap(icon_pixmap('browser_empty', theme.token('muted'), self.devicePixelRatioF(), 56))
        if self.view is not None:
            self.view.page().setBackgroundColor(theme.token_color('canvas'))

    def _ensure_view(self):
        if self.view is not None:
            return True
        view = take_prewarmed_view()
        if view is not None:
            # 启动期预热过的视图：收养过来直接用，Chromium 已经活着。
            self.profile = view.page().profile()
            view.setParent(self)
        else:
            try:
                from PySide6.QtWebEngineWidgets import QWebEngineView
                from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
            except ImportError:
                self.hint.setText('浏览器组件未安装，请安装项目依赖后重启。')
                return False
            self.view = QWebEngineView(self)
            # A private profile isolates conversation browsing from system cookies.
            self.profile = QWebEngineProfile(self)
            self.view.setPage(QWebEnginePage(self.profile, self.view))
            view = self.view
        self.view = view
        self.view.page().newWindowRequested.connect(lambda request: request.openIn(self.view.page()))
        self.profile.downloadRequested.connect(self._download)
        self.view.urlChanged.connect(self._url_changed)
        self.view.titleChanged.connect(self._title_changed)
        self.view.loadStarted.connect(self._load_started)
        self.view.loadProgress.connect(self.progress.setValue)
        self.view.loadFinished.connect(self._load_finished)
        self.pages.addWidget(self.view)
        self.sync_theme()
        return True

    def sync_project(self, root):
        self.root = Path(root)
        if self.view is not None:
            self.view.stop()
            self.view.history().clear()
            self.view.setUrl(QUrl('about:blank'))
        self.url.clear()
        self.hint.setText('输入网址，或打开对话中的链接')
        self.retry.hide()
        self.pages.setCurrentWidget(self.empty)

    def set_location(self, location):
        self.url.setText(str(location))

    def setFocus_url(self):
        self.url.setFocus()
        self.url.selectAll()

    def open_path(self, path):
        self.set_location(path)
        self.open_location()

    def open_location(self):
        try:
            target = browser_url(self.url.text(), self.root)
        except ValueError as exc:
            self.owner.host._set_status(str(exc))
            return
        if target.isEmpty() or not self._ensure_view():
            return
        self.pages.setCurrentWidget(self.view)
        self.view.load(target)

    def _url_changed(self, url):
        if url.toString() != 'about:blank':
            self.url.setText(url.toDisplayString())
        self._sync_navigation()

    def _title_changed(self, title):
        index = self.owner._find_tab(self.owner.TAB_BROWSER)
        if index >= 0:
            self.owner.tabs.setTabText(index, title if title and title != 'about:blank' else '新标签页')
            self.owner.tabs.setTabToolTip(index, self.url.text() or '浏览器')

    def _sync_navigation(self):
        if self.view is not None:
            self.back_button.setEnabled(self.view.history().canGoBack())
            self.forward_button.setEnabled(self.view.history().canGoForward())

    def _load_started(self):
        self._loading = True
        self.progress.setValue(0)
        self.progress.show()

    def _load_finished(self, ok):
        self._loading = False
        self.progress.hide()
        self._sync_navigation()
        if self.view.url().toString() == 'about:blank':
            return
        if ok:
            self.pages.setCurrentWidget(self.view)
        else:
            self.hint.setText('无法打开此网页\n请检查地址或网络连接')
            self.retry.show()
            self.pages.setCurrentWidget(self.empty)

    def back(self):
        if self.view is not None:
            self.pages.setCurrentWidget(self.view)
            history = self.view.history()
            if history.canGoBack():
                history.goToItem(history.itemAt(history.currentItemIndex() - 1))

    def forward(self):
        if self.view is not None:
            self.pages.setCurrentWidget(self.view)
            history = self.view.history()
            if history.canGoForward():
                history.goToItem(history.itemAt(history.currentItemIndex() + 1))

    def reload(self):
        if self.view is not None:
            self.pages.setCurrentWidget(self.view)
            self.view.reload()
        elif self.url.text():
            self.open_location()

    def _download(self, download):
        target, _ = QFileDialog.getSaveFileName(self, '保存下载文件', download.suggestedFileName())
        if target:
            download.setDownloadDirectory(str(Path(target).parent))
            download.setDownloadFileName(Path(target).name)
            download.accept()
        else:
            download.cancel()

    def show_menu(self):
        menu = QMenu(self)
        menu.addAction('在系统浏览器打开', lambda: QDesktopServices.openUrl(browser_url(self.url.text(), self.root)))
        menu.addAction('复制地址', lambda: QApplication.clipboard().setText(self.url.text()))
        menu.addSeparator()
        menu.addAction('打开本地文件…', self.choose_file)
        if self.view is not None:
            menu.addAction('放大', lambda: self.view.setZoomFactor(min(3, self.view.zoomFactor() + .1)))
            menu.addAction('缩小', lambda: self.view.setZoomFactor(max(.25, self.view.zoomFactor() - .1)))
            menu.addAction('重置缩放', lambda: self.view.setZoomFactor(1))
        menu.exec(self.menu_button.mapToGlobal(self.menu_button.rect().bottomLeft()))

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, '打开网页', str(self.root), '网页 (*.html *.htm);;所有文件 (*)')
        if path:
            self.open_path(path)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        self.set_location((urls[0].toLocalFile() or urls[0].toString()) if urls else event.mimeData().text())
        self.open_location()
        event.acceptProposedAction()

    def shutdown(self):
        if self.view is not None:
            self.view.stop()
        discard_prewarmed_view()
