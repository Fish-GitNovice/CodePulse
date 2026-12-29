"""正文里的网址与本地路径：既要是链接色，也要真的点得动。

交付回答里模型常把产物路径直接写成纯文本（或者整行包在一对反引号里），
用户看到的就是一串和正文同色的灰字——看不出能点，也点不动。

反过来也不能全给成链接：一段话里顺手提到几个盘符目录（`D:\\REA`、
`C:\\Program Files\\nodejs`），点开只会在浏览器里铺一页目录索引，属于"没有
详情可跳"。这类保持普通文字，手型、下划线、锚点一概不给。
"""
from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QMouseEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from codepulse.desktop.chat.desktop_chat import ChatMessage
from codepulse.desktop.chat.desktop_chat_code import path_is_file
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.preferences import Preferences

PATH = r'C:\Users\admin\.codepulse\users\0db0f91525639196\chats\dji-action4-3d\index.html'
URL = 'http://127.0.0.1:8123/'


def build(source, *, streamed=False, role='assistant', root=None):
    app = QApplication.instance() or QApplication([])
    row = ChatMessage(role, '')
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    row.show()
    row.set_width(900)
    if root is not None:
        # 相对路径的落点由消息行给出的项目根决定，必须在正文落进文档之前钉好。
        row.artifact_root = root
    if streamed:
        row.set_generating(True)
        for offset in range(0, len(source), 7):
            row.append(source[offset:offset + 7])
            row.stream.flush()
    else:
        row.append(source)
    row.stream.finish()
    row.set_generating(False)
    for _ in range(5):
        app.processEvents()
    return row


def fragments(row, needle):
    """文档里所有包含 ``needle`` 的片段及其字符格式（合并仅边界让位不同的同一行内芯片/链接）。"""
    found = []
    block = row.body.document().firstBlock()
    while block.isValid():
        merged = []
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                fmt = fragment.charFormat()
                sig = (
                    fmt.fontFixedPitch(),
                    fmt.isAnchor(),
                    fmt.anchorHref(),
                    fmt.foreground().color().rgba(),
                    fmt.font().pixelSize(),
                )
                pos = fragment.position()
                length = fragment.length()
                if merged and merged[-1][0] + merged[-1][1] == pos and merged[-1][2] == sig:
                    p0, pl, s, txt, f0 = merged[-1]
                    merged[-1] = (p0, pl + length, s, txt + fragment.text(), f0)
                else:
                    merged.append((pos, length, sig, fragment.text(), fmt))
            iterator += 1
        for _, _, _, text, fmt in merged:
            if needle in text:
                found.append((text, fmt))
        block = block.next()
    return found


@pytest.mark.parametrize('streamed', [False, True])
def test_bare_url_and_delivery_path_become_link_coloured_anchors(streamed):
    source = f'预览地址\n\n{URL}\n\n交付入口\n\n`{PATH}`\n'
    row = build(source, streamed=streamed)
    link = theme.token_color('link')
    try:
        (text, url), = fragments(row, '127.0.0.1')
        assert url.isAnchor(), '裸网址必须能点'
        assert url.anchorHref() == URL
        assert url.foreground().color().name() == link.name(), '链接不能和正文同色'
        assert not url.fontUnderline(), '下划线只在悬停时才画（见 test_link_underline_only_appears_under_the_pointer）'

        (chip, path), = fragments(row, 'index.html')
        assert chip == PATH
        assert path.isAnchor(), '交付路径必须能点'
        assert path.anchorHref().startswith('file:///')
        assert path.anchorHref().endswith('/dji-action4-3d/index.html')
        assert path.foreground().color().name() == link.name()
        assert not path.fontUnderline(), '常显的下划线会在正文里横出一道线'
        assert path.fontFixedPitch(), '行内芯片的字形保留，只换链接色'
    finally:
        row.close()
        row.deleteLater()


def test_fenced_code_keeps_paths_as_plain_text():
    row = build(f'示例：\n\n```bash\ncd {PATH}\n```\n')
    try:
        (_, code), = fragments(row, 'index.html')
        assert not code.isAnchor(), '围栏代码里的路径是示例，不该变成链接'
        assert code.foreground().color().name() != theme.token_color('link').name()
    finally:
        row.close()
        row.deleteLater()


def test_links_follow_the_theme_switch():
    """切主题时链接要跟着换档，锚点不能丢。"""
    # 同一进程里前面的用例可能把主题留在深色档，这里先钉到浅色再切。
    previous = theme.DARK if theme.is_dark() else theme.LIGHT
    theme.set_theme(theme.LIGHT)
    row = build(f'{URL}\n')
    light = theme.token_color('link').name()
    try:
        theme.set_theme(theme.DARK)
        row.apply_appearance(replace(Preferences(), chat_font_size=16))
        for _ in range(5):
            QApplication.instance().processEvents()
        (_, url), = fragments(row, '127.0.0.1')
        assert url.foreground().color().name() == theme.token_color('link').name()
        assert url.foreground().color().name() != light, '深色档要换一档链接蓝'
        assert url.isAnchor(), '换色不能把锚点弄丢'
    finally:
        theme.set_theme(previous)
        row.close()
        row.deleteLater()


@pytest.mark.parametrize('candidate, file', [
    (r'C:\Users\admin\.codepulse\users\1\chats\x\index.html', True),
    (r'C:\Users\admin\.workbuddy\mcp.json', True),
    (r'D:\out\.env.local', True),
    (r'D:\REA', False),
    (r'D:\nodejs', False),
    (r'C:\Program Files\nodejs', False),
    (r'C:\Users\admin\.codepulse', False),
    (r'D:\releases\v1.2024-11-17-nightly', False),
])
def test_only_file_shaped_paths_are_openable(candidate, file):
    assert path_is_file(candidate) is file


@pytest.mark.parametrize('streamed', [False, True])
def test_directory_paths_are_plain_text_not_links(streamed):
    """目录只是位置说明：不上链接色、没有下划线、不是锚点。"""
    source = ('`D:\\REA` 是资料目录，npx 在 `D:\\nodejs` 和 `C:\\Program Files\\nodejs` 都有。\n\n'
              '配置在 `C:\\Users\\admin\\mcp.json`。\n')
    row = build(source, streamed=streamed)
    link = theme.token_color('link')
    try:
        for needle in (r'D:\REA', r'D:\nodejs', r'C:\Program Files\nodejs'):
            (text, fmt), = fragments(row, needle)
            assert not fmt.isAnchor(), f'{text} 点开只有目录索引，不该是锚点'
            assert not fmt.fontUnderline(), '目录不该带链接下划线'
            assert fmt.foreground().color().name() != link.name(), '目录不该用链接色'
            assert fmt.fontFixedPitch(), '反引号芯片的字形保留，只是不再像链接'

        (_, config), = fragments(row, 'mcp.json')
        assert config.isAnchor(), '文件路径仍然要能点'
        assert config.anchorHref().startswith('file:///')
    finally:
        row.close()
        row.deleteLater()


def _text_point(row, needle):
    """正文里 ``needle`` 起点处的一个视口坐标（用于悬停/命中判定）。"""
    document = row.body.document()
    cursor = QTextCursor(document)
    block = document.firstBlock()
    while block.isValid():
        text = block.text()
        if needle in text:
            cursor.setPosition(block.position() + text.index(needle))
            rect = row.body.cursorRect(cursor)
            return QPointF(rect.left() + 4, rect.center().y())
        block = block.next()
    raise AssertionError(f'正文里找不到 {needle}')


def _hover(view, point):
    QApplication.sendEvent(view.viewport(), QMouseEvent(
        QEvent.Type.MouseMove, point, QPointF(view.mapToGlobal(point.toPoint())),
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))


def _blue_rows(row):
    """视口里每一行的蓝色墨迹像素数：链接字与那条下划线都算。"""
    image = row.body.viewport().grab().toImage()
    scale = image.width() / max(1, row.body.viewport().width())
    result = {}
    for y in range(image.height()):
        count = 0
        for x in range(image.width()):
            pixel = image.pixelColor(x, y)
            if pixel.blue() > 120 and pixel.blue() - pixel.red() > 40:
                count += 1
        if count:
            logical_y = round(y / scale)
            result[logical_y] = max(result.get(logical_y, 0), count)
    return result


def _painted_link_lines(row, baseline):
    """悬停之后才多出来的墨迹行（就是那条线），返回行号。

    判据是"这一行比不悬停时多出整行宽度的墨迹"：链接行本身也有字（小写字母
    的下伸部会落到同一条基线上），单看行号分不开。
    """
    return [y for y, count in _blue_rows(row).items()
            if count - baseline.get(y, 0) >= 30]


def test_link_underline_only_appears_under_the_pointer():
    """下划线只在指针压着的那条链接下面出现。

    常显的下划线会被满屏交付路径连成一道道横线，比正文还抢眼（2026-11-18
    用户截图的 `C:\\Users\\admin\\.workbuddy\\mcp.json`）；所以它既不进文档格式，
    也不想让链接只剩"颜色"这一个线索：指针压上去时补一条。
    """
    row = build(f'配置落在 `{PATH}` 里，改完要重启。\n')
    try:
        static = _blue_rows(row)
        assert not _painted_link_lines(row, static), '不悬停时不该有这条线'

        _hover(row.body, _text_point(row, 'index.html'))
        for _ in range(4):
            QApplication.instance().processEvents()
        painted = _painted_link_lines(row, static)
        assert painted, '悬停时链接下面应该多出一整道线'
        assert min(painted) > _text_point(row, 'index.html').y(), '线要画在文字下面'

        # 指针挪到同一行的普通正文上就收回去。
        _hover(row.body, _text_point(row, '配置'))
        for _ in range(4):
            QApplication.instance().processEvents()
        assert not _painted_link_lines(row, static), '离开链接要立刻收线'
        assert row.body._hover_link is None
    finally:
        row.close()
        row.deleteLater()


def test_hover_over_a_directory_shows_no_hand_and_no_target():
    row = build('- `D:\\REA` 是资料目录。\n- 配置在 `C:\\Users\\admin\\mcp.json`。\n')
    try:
        _hover(row.body, _text_point(row, r'D:\REA'))
        assert row.body.anchorAt(_text_point(row, r'D:\REA').toPoint()) == ''
        assert row.body.viewport().cursor().shape() == Qt.CursorShape.ArrowCursor

        _hover(row.body, _text_point(row, 'mcp.json'))
        assert row.body.anchorAt(_text_point(row, 'mcp.json').toPoint()).startswith('file:///')
        assert row.body.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    finally:
        row.close()
        row.deleteLater()


def test_inline_code_chip_sits_one_notch_below_the_prose_size():
    """行内芯片比正文小一档，围栏代码块保持正文字号。

    等宽字体的字面比中文大一圈，同号排下去那一小段读起来像"比正文大一号"
    （2026-11-17 用户截图：正文里的 `D://REA` 顶出来），上下伸展还会把行高
    顶开。按 0.9 缩一档后字面高度与正文齐平；围栏块是整段代码，不能跟着缩。
    """
    from PySide6.QtGui import QTextFormat
    from codepulse.desktop.theme import desktop_typography as typography

    row = build('正文 D://REA 与 `D://REA` 混排。\n\n```text\ncode line\n```\n')
    try:
        body = row.font_size
        chip_size = round(body * typography.INLINE_CODE_SCALE)
        assert chip_size < body

        def pixel_size(needle, *, chip=None):
            for _text, fmt in fragments(row, needle):
                if chip is None or fmt.fontFixedPitch() == chip:
                    return fmt.property(QTextFormat.Property.FontPixelSize)
            raise AssertionError(f'找不到 {needle}')

        assert pixel_size('正文', chip=False) == body
        assert pixel_size('REA', chip=False) == body, '正文里的裸路径不该缩'
        assert pixel_size('REA', chip=True) == chip_size
        assert pixel_size('code line') == body, '围栏块跟正文同号'

        # 改字号设定后两边的比例不变（芯片始终跟着正文缩一档）。
        row.apply_appearance(replace(Preferences(), chat_font_size=18))
        for _ in range(5):
            QApplication.instance().processEvents()
        assert pixel_size('正文', chip=False) == 18
        assert pixel_size('REA', chip=True) == round(18 * typography.INLINE_CODE_SCALE)
    finally:
        row.close()
        row.deleteLater()


@pytest.mark.parametrize('streamed', [False, True])
def test_project_relative_file_names_become_clickable(tmp_path, streamed):
    """正文里写的相对文件名/相对路径：项目里真有这个文件就能点。

    模型交付时习惯把产物直接写成文件名（`workBuddy链路实测闭环报告.md`），
    既没有盘符也没有 scheme——以前这类是纯黑正文，看着和普通词没区别，
    入口只能靠手抄。判据交给磁盘：`artifact_root` 下真有这个文件才上锚点。
    """
    report = tmp_path / 'workBuddy链路实测闭环报告.md'
    report.write_text('# 报告\n', encoding='utf-8')
    shot = tmp_path / 'output' / 'workspace-json-preview.png'
    shot.parent.mkdir()
    shot.write_bytes(b'x')
    source = ('报告已经生成：workBuddy链路实测闭环报告.md 1 份，'
              '截图在 output/workspace-json-preview.png。\n\n'
              '| 产物 | 数量 |\n| --- | --- |\n| workBuddy链路实测闭环报告.md | 1 |\n')
    row = build(source, streamed=streamed, root=tmp_path)
    link = theme.token_color('link')
    try:
        name = 'workBuddy链路实测闭环报告.md'
        found = [fmt for text, fmt in fragments(row, name) if text.strip() == name]
        assert len(found) >= 2, '正文与表格里的文件名都要能点'
        for fmt in found:
            assert fmt.isAnchor(), '文件名必须能点'
            assert fmt.anchorHref() == QUrl.fromLocalFile(str(report)).toString()
            assert fmt.foreground().color().name() == link.name(), '要和正文区分开'
            assert not fmt.fontUnderline(), '下划线归悬停，不写进文档格式'

        (_, nested), = [pair for pair in fragments(row, 'output/workspace-json-preview.png')
                        if pair[0].strip() == 'output/workspace-json-preview.png']
        assert nested.isAnchor()
        assert nested.anchorHref().endswith('/output/workspace-json-preview.png')

        # 悬停要有手型，和盘符路径同一个观感。
        point = _text_point(row, 'workBuddy链路')
        _hover(row.body, point)
        assert row.body.anchorAt(point.toPoint()).startswith('file:///')
        assert row.body.viewport().cursor().shape() == Qt.CursorShape.PointingHandCursor
    finally:
        row.close()
        row.deleteLater()


def test_relative_names_outside_the_project_stay_plain(tmp_path):
    """项目里没有的相对名、越界路径、版本号：一律普通文字。"""
    root = tmp_path / 'proj'
    root.mkdir()
    (root / 'README.md').write_text('x', encoding='utf-8')
    outside = tmp_path / 'secret.md'
    outside.write_text('x', encoding='utf-8')
    source = ('见 `docs/missing.md`、`../secret.md` 与 `README.md`，'
              '版本 v1.0 以及 missing-report.md 都不是入口。\n')
    row = build(source, root=root)
    link = theme.token_color('link')
    try:
        for needle in ('docs/missing.md', '../secret.md', 'v1.0', 'missing-report.md'):
            for _text, fmt in fragments(row, needle):
                assert not fmt.isAnchor(), f'{needle} 不该是锚点'
                assert fmt.foreground().color().name() != link.name()

        (_, readme), = [pair for pair in fragments(row, 'README.md') if pair[0].strip() == 'README.md']
        assert readme.isAnchor(), '项目根下的 README.md 仍然要能点'
        assert readme.anchorHref() == QUrl.fromLocalFile(str(root / 'README.md')).toString()
    finally:
        row.close()
        row.deleteLater()


def test_relative_link_gets_a_link_href_only_after_resolving():
    """`link_href` 只管地址形状：相对名不解析就原样落成 `file://`。"""
    from codepulse.desktop.chat.desktop_chat_code import link_href, link_matches

    assert link_matches('见 README.md', None) == []
    resolved = link_matches('见 README.md', lambda token: 'file:///C:/proj/README.md')
    assert resolved == [(2, 'README.md')]
    assert link_href('README.md', lambda token: 'file:///C:/proj/README.md') == 'file:///C:/proj/README.md'
    assert link_href('https://example.com/a.md', lambda token: None) == 'https://example.com/a.md'


def _anchor_span(row, needle='workBuddy'):
    """文档里第一段锚点的 (起点, 右边界)。"""
    block = row.body.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and needle in fragment.text() \
                    and fragment.charFormat().isAnchor():
                return fragment.position(), fragment.position() + len(fragment.text())
            iterator += 1
        block = block.next()
    raise AssertionError(f'文档里没有锚点：{needle}')


def _point_inside(row, position):
    from PySide6.QtCore import QPoint
    cursor = QTextCursor(row.body.document())
    cursor.setPosition(position)
    rect = row.body.cursorRect(cursor)
    return QPoint(rect.left() + 4, rect.center().y())


def _settle(row, rounds=4):
    for _ in range(rounds):
        QApplication.instance().processEvents()


def test_clicking_a_link_does_not_leave_a_focus_ring_around_it(tmp_path):
    """点完链接，正文里不能留一圈点线框，也不能留一层看不见的选中。

    Qt 点链接会把「当前锚点」整段选上，再给这一圈描点线（键盘链接导航的焦点
    提示）。正文是只读流：选区本来就看不见，框却一直留在屏幕上，看着像按钮
    没弹起来（用户两次截图都指着它）。点完把光标收到链接右侧即可。
    """
    report = tmp_path / 'workBuddy链路实测闭环报告.md'
    report.write_text('# 报告\n', encoding='utf-8')
    row = build('报告已经生成：workBuddy链路实测闭环报告.md 1 份。\n', root=tmp_path)
    try:
        start, stop = _anchor_span(row)
        QTest.mouseClick(row.body.viewport(), Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, _point_inside(row, start + 3))
        _settle(row)
        cursor = row.body.textCursor()
        assert not cursor.hasSelection(), '点完不能把整段链接选上（正文里看不见这层选区）'
        assert cursor.position() == stop, '光标应停在链接右侧'
        assert row.body.anchor_stop(cursor.position()) is None
    finally:
        row.close()
        row.deleteLater()


def test_dragging_across_the_answer_keeps_the_selection():
    """拖选出来的是人要有意保留的选区，不能被"收焦点框"顺手清掉。"""
    row = build('交付说明：这一行的文字是给人拖选复制用的。\n')
    try:
        body = row.body
        point = _point_inside(row, 4)
        QTest.mousePress(body.viewport(), Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, point)
        QTest.mouseMove(body.viewport(), QPoint(point.x() + 70, point.y()))
        QTest.mouseRelease(body.viewport(), Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier, QPoint(point.x() + 70, point.y()))
        _settle(row)
        assert body.textCursor().hasSelection()
        assert body.textCursor().selectedText().strip()
    finally:
        row.close()
        row.deleteLater()


def test_double_clicking_a_link_still_selects_its_text(tmp_path):
    """双击链接取词照旧：那层选区是用户要的，不该被收掉。"""
    report = tmp_path / 'workBuddy链路实测闭环报告.md'
    report.write_text('# 报告\n', encoding='utf-8')
    row = build('报告已经生成：workBuddy链路实测闭环报告.md 1 份。\n', root=tmp_path)
    try:
        start, stop = _anchor_span(row)
        point = _point_inside(row, start + 3)
        QTest.mouseDClick(row.body.viewport(), Qt.MouseButton.LeftButton,
                          Qt.KeyboardModifier.NoModifier, point)
        # QTest 的双击停在第二次按下，补齐释放，避免后续窗口误判为持续拖动。
        QTest.mouseRelease(row.body.viewport(), Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier, point)
        assert not (QApplication.mouseButtons() & Qt.MouseButton.LeftButton)
        _settle(row)
        cursor = row.body.textCursor()
        assert cursor.hasSelection(), '双击取词不能失效'
        # 具体范围交给 Qt 的取词规则（合成事件下会给得宽一点），这里只钉"没被收掉"：
        # 把光标收到链接右侧那一步只属于"单击"。
        assert cursor.selectedText().strip()
    finally:
        row.close()
        row.deleteLater()
