"""Browser navigation targets, origins and stacked pages."""
import logging
from pathlib import Path
import re

_LOG = logging.getLogger(__name__)


from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFrame

from codepulse.desktop.theme import desktop_theme as theme


def local_file_path(raw, root):
    """链接指向的本机文件；不是磁盘上的文件就返回 None。

    和 `browser_url` 用同一套判定顺序（本地绝对路径先于 URL scheme，Windows
    盘符不能当协议），但只回答一个问题：这是不是一块打开就能读的文件。网页、
    搜索词、目录一律 None —— 那些仍旧归浏览器。

    为什么需要这个分流：本地 txt/json/md 交给 Chromium 之后，JSON 由它自己的
    查看器接管，会在地址栏下面插一条自带样式的「Pretty-print」工具条和白底
    内容区，跟工作面的底色、字体、行号全部接不上；同一批文件走 `TAB_FILE`
    才是统一的等宽高亮视图。
    """
    text = str(raw).strip().strip('"')
    if not text:
        return None
    if re.match(r'^file:', text, re.I):
        try:
            path = Path(QUrl(text).toLocalFile())
        except (TypeError, ValueError):
            return None
        try:
            # `file://` 也要看磁盘：聊天里的文件名链接是渲染那一刻解析成绝对
            # 地址的，点到之前文件可能已经被移走。不检查的话工作面会开一个
            # 空标签，而不是在状态栏说"文件已移动或删除"。
            return path if path.is_absolute() and path.is_file() else None
        except OSError:
            return None
    if re.match(r'^[a-z][a-z\d+.-]*://', text, re.I):
        return None
    path = Path(text).expanduser()
    if not (path.is_absolute() or re.match(r'^[A-Za-z]:[\\/]', text)):
        path = Path(root or '.') / path
    try:
        return path if path.is_file() else None
    except OSError:
        # 权限、坏符号链接、超长路径：当作"不是可打开的文件"，让浏览器去报错。
        return None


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


def local_static_page_url(target: QUrl, root):
    """本地文件地址：一律走本机静态服务，起不来才退回 `file://`。

    `file://` 页面在 `page_security_policy` 下是无脚本的：`<script
    type="module">` 的外链导入会被 Chromium 直接丢掉——Three.js 这类单文件
    产物打开后只剩 HUD，画布停在默认 300×150、时间码永远 00:00（实测导入的
    模块资源根本没有发起请求）。图片/视频虽然已在策略里放行，但 JS、模块、
    `fetch` 仍然只有 http 才有——要跟系统浏览器同等的体验，必须走本机 HTTP。

    2026-12-10 起不再要求入口在项目根之内：这条路径只服务**用户手动输入**
    的地址栏导航（聊天里的本地文件链接走 `open_url` → 文件预览，不经过
    这里；agent 预览走 `open_preview`，也不经过这里）。用户把地址指到哪个
    本地文件，就是对那个目录的明确授权，与他自己开 `python -m http.server`
    等价；静态服务只绑 127.0.0.1 并校验 Host。审计 P2-10/P2-11 针对的
    "agent 自动为陌生目录起服务 / 聊天链接带脚本读本地"两个场景都不经过
    此函数。

    失败（组件缺失、端口占尽、探活失败）退回 `file://` 降级，并打 WARNING
    到 desktop.log，不再静默吞掉。
    """
    if not target.isLocalFile():
        return target
    path = Path(target.toLocalFile())
    try:
        from codepulse.tool.static_preview import previews
        static_url = QUrl(previews.start(path)['url'])
        fragment = target.fragment()
        if fragment:
            static_url.setFragment(fragment)
        return static_url
    except Exception:
        _LOG.warning("本地页面改走静态服务失败，回退 file://%s（root=%s）",
                     path, root, exc_info=True)
        return target


def browser_url_origin(url) -> tuple[str, str, int] | None:
    """Return normalized (scheme, host, effective_port) for HTTP(S) URLs."""
    qurl = url if isinstance(url, QUrl) else QUrl(str(url))
    if not qurl.isValid() or qurl.isEmpty():
        return None
    scheme = qurl.scheme().lower()
    if scheme not in ('http', 'https'):
        return None
    host = qurl.host().lower()
    if not host:
        return None
    port = qurl.port()
    if (scheme == 'http' and port == 80) or (scheme == 'https' and port == 443):
        port = -1
    return (scheme, host, port)


def normalize_browser_url(url) -> str:
    """Return a canonical comparison key so trailing slashes/default ports match."""
    qurl = url if isinstance(url, QUrl) else QUrl(str(url))
    if not qurl.isValid() or qurl.isEmpty():
        return ''
    scheme = qurl.scheme().lower()
    if scheme == 'file':
        return qurl.toString(QUrl.UrlFormattingOption.NormalizePathSegments)
    host = qurl.host().lower()
    if not host:
        return qurl.toString()
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    port = qurl.port()
    if (scheme == 'http' and port == 80) or (scheme == 'https' and port == 443):
        port = -1
    path = qurl.path() or '/'
    query = qurl.query()
    fragment = qurl.fragment()
    authority = f'{host}:{port}' if port != -1 else host
    base = f'{scheme}://{authority}{path}'
    if query:
        base += f'?{query}'
    if fragment:
        base += f'#{fragment}'
    return base


class BrowserPages(QFrame):
    """页面区：网页页在前面时自己就是一层实心 canvas。

    配合 `release_opaque_backdrop`：撤掉渲染委托的不透明声明后，Qt 会把
    「最近的不透明祖先」之下整条链重画一遍，而那正好是 Chromium 每一帧的
    频率（视频、canvas 动画）。把实心底铺在这一层，重画链就到此为止 ——
    每帧只多一次整块 `fillRect`，不用再让 FileWorkspace 去采一次壁纸。

    空状态页（输入网址的提示）要保持工作台的壁纸玻璃，所以只有真正的网页页
    在前面时才置位 `WA_OpaquePaintEvent`：置位而不画会留下上一帧的残影。
    """

    currentChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._widgets = []
        self._current = -1
        self._held = None
        self._solid = False

    def count(self):
        return len(self._widgets)

    def indexOf(self, widget):
        try:
            return self._widgets.index(widget)
        except ValueError:
            return -1

    def widget(self, index):
        if 0 <= index < len(self._widgets):
            return self._widgets[index]
        return None

    def currentIndex(self):
        return self._current

    def currentWidget(self):
        return self.widget(self._current)

    def addWidget(self, widget):
        if widget in self._widgets:
            return self._widgets.index(widget)
        widget.setParent(self)
        index = len(self._widgets)
        self._widgets.append(widget)
        widget.setGeometry(self.rect())
        if self._current == -1:
            self._current = 0
            widget.setVisible(True)
            self.currentChanged.emit(0)
        else:
            widget.setVisible(False)
        return index

    def setCurrentIndex(self, index):
        if not (0 <= index < len(self._widgets)) or index == self._current:
            return
        previous = self.widget(self._current)
        self._current = index
        current = self._widgets[index]
        if current is not self._held:
            current.setGeometry(self.rect())
        if previous is not None:
            previous.setVisible(False)
        current.setVisible(True)
        self.currentChanged.emit(index)

    def setCurrentWidget(self, widget):
        index = self.indexOf(widget)
        if index >= 0:
            self.setCurrentIndex(index)

    def set_held_widget(self, widget):
        self._held = widget

    def sync_widgets_geometry(self):
        rect = self.rect()
        for child in self._widgets:
            if child is not self._held and child.geometry() != rect:
                child.setGeometry(rect)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_widgets_geometry()

    def set_solid(self, solid):
        solid = bool(solid)
        if solid == self._solid:
            return
        self._solid = solid
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, solid)
        self.update()

    def paintEvent(self, event):
        if self._solid:
            with QPainter(self) as painter:
                painter.fillRect(event.rect(), theme.token_color('canvas'))
            return
        super().paintEvent(event)
