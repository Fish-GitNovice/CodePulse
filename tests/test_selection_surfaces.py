"""面上选中态保持中性，文字选区是实心蓝（浏览器式，底色 + 白字）。

`selected` / `session_selected` 这些"面上的选中态"不许带蓝；
`text_selection` 则是用户点名的蓝色高亮，两者不能互相顶替。
"""
import sys
import pytest

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QPainter, QPalette, QRegion
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QLineEdit, QListWidget,
    QPlainTextEdit, QTabBar, QVBoxLayout, QWidget,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.shell.desktop_aether import NavigationButton, ProjectRow, ThemePreview
from codepulse.desktop.settings.desktop_settings_style import ROOT_PROPERTY
from codepulse.desktop.settings.desktop_settings_widgets import SettingsSwitch
from codepulse.glass.controls import MenuRow


@pytest.fixture(scope='module')
def qapp():
    application = QApplication.instance() or QApplication([])
    application.setStyle('Fusion')
    application.setQuitOnLastWindowClosed(False)
    return application


@pytest.fixture(autouse=True)
def restore_theme(qapp):
    previous = theme.current()
    yield
    theme.set_theme(previous)


def render(widget):
    image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        widget.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    return image


def _is_blue_pixel(color) -> bool:
    return (color.alpha() > 200 and color.blue() - color.red() > 25
            and color.blue() - color.green() > 8)


def assert_no_blue_selection(image, *, allow_cleartype_fringe: bool = False):
    """面上的选中态不许带蓝。

    文字选区是实心蓝（`text_selection`），那是另一回事——这个断言只量列表行、
    开关、勾选这类"面上的选中态"，别把带选区的文本框塞进来。
    Windows DirectWrite 对不透明底色上的文字固定走 ClearType 亚像素渲染，
    字形竖笔画右缘会带 1-2px 青蓝彩边，因此带真实文字的断言允许 1-2px 离散
    水平碎点，再叠加无文字控件的逐像素严格校验（捕捉 1px 蓝边/蓝钩/蓝图标）。
    """
    tolerate_fringe = allow_cleartype_fringe and sys.platform == 'win32'
    for y in range(image.height()):
        x = 0
        while x < image.width():
            color = image.pixelColor(x, y)
            if not _is_blue_pixel(color):
                x += 1
                continue
            if not tolerate_fringe:
                raise AssertionError((x, y, color.name()))
            end = x
            while end + 1 < image.width() and _is_blue_pixel(image.pixelColor(end + 1, y)):
                end += 1
            if end - x + 1 >= 3:
                raise AssertionError((x, y, color.name()))
            x = end + 1


def test_selected_transcript_is_blue_with_white_text(qapp):
    """整段选中的正文：底色是实心蓝，字翻白（2026-11-30 用户给的参考图）。

    光改 palette 不够——正文是 `QTextBrowser` 里的富文本，选区底和选区字色都得
    真的落到那一帧上：底色必须是 `text_selection` 本身（不是某档中性灰），蓝底
    上也不许再出现墨色字。
    """
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.LIGHT)
    row = ChatMessage('assistant', '')
    row.append('里写的是 `context_window: 300000`；\n\n阈值是按比例算出来的，不是固定的。')
    row.stream.finish()
    row.resize(560, 160)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        cursor = QTextCursor(row.body.document())
        cursor.select(QTextCursor.SelectionType.Document)
        row.body.setTextCursor(cursor)
        qapp.processEvents()

        image = QImage(row.body.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(theme.token('canvas')))
        with QPainter(image) as painter:
            row.body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)

        highlight = theme.token_color('text_selection')
        bands: dict[int, list[int]] = {}
        dark_inside = 0
        for y in range(image.height()):
            for x in range(image.width()):
                color = image.pixelColor(x, y)
                if color == highlight:
                    bands.setdefault(y, []).append(x)
        assert sum(len(xs) for xs in bands.values()) > 1500, '正文没有被选区照亮'
        for y, xs in bands.items():
            for x in range(min(xs), max(xs) + 1):
                color = image.pixelColor(x, y)
                if color.red() * 0.2126 + color.green() * 0.7152 + color.blue() * 0.0722 < 60:
                    dark_inside += 1
        assert dark_inside == 0, '蓝底上还有墨色字，选中后读不清'
    finally:
        row.close()


def test_selected_list_keeps_ink_markers(qapp):
    """整段选中列表：项目符号要留在正文底色上画成墨色。

    Qt 的 `drawListItem` 在块命中选区时会把 marker 也刷成"选区底 + 选区字色"
    （小蓝块上的一枚白点），整段拖选后圆点就看不见了。正文补画过一遍之后，
    符号列里既不许有选区蓝，也必须还有墨色像素。
    """
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.LIGHT)
    row = ChatMessage('assistant', '')
    row.append('- 第一项：护栏与断言都补齐了\n- 第二项：离屏截图两套主题都看过')
    row.stream.finish()
    row.resize(520, 140)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        cursor = QTextCursor(row.body.document())
        cursor.select(QTextCursor.SelectionType.Document)
        row.body.setTextCursor(cursor)
        qapp.processEvents()

        body = row.body
        image = QImage(body.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(theme.token('canvas')))
        with QPainter(image) as painter:
            body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)

        # 第二块起才会被 Qt 刷成"选区底 + 白点"（首块的 marker 沿用正文墨色笔），
        # 所以护栏盯最后一块。
        block = body.document().begin()
        while block.next().isValid():
            block = block.next()
        top = int(block.layout().position().y())
        bottom = top + int(block.layout().lineAt(0).height()) + 4
        tinted = ink = 0
        for y in range(top, bottom):
            for x in range(0, 28):
                color = image.pixelColor(x, y)
                # 符号列里本该只有正文底色和一枚墨点：任何偏蓝的像素都是
                # Qt 那圈"选区底 + 白点"的残留。
                if color.blue() - color.red() > 8 and color.blue() > 140:
                    tinted += 1
                elif color.red() < 140 and color.green() < 140 and color.blue() < 140:
                    ink += 1
        assert tinted == 0, '项目符号上还留着选区块'
        assert ink >= 3, '项目符号被选区吃掉，符号列里没有墨色了'
    finally:
        row.close()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize('compact', [False, True])
def test_checked_navigation_matches_space_background(qapp, mode, compact):
    theme.set_theme(mode)
    space = ProjectRow('默认工作区', 0)
    button = NavigationButton('设置', 'settings', compact=compact)
    try:
        space.resize(300, space.height())
        space.underMouse = lambda: True
        button.resize(300, button.height())
        button.setCheckable(True)
        button.underMouse = lambda: False
        button.setChecked(True)
        qapp.processEvents()
        space_image, button_image = render(space), render(button)
        space_color = space_image.pixelColor(200, space.height() // 2)
        button_color = button_image.pixelColor(200, button.height() // 2)
        assert space_color == theme.token_color('sidebar_hover')
        assert button_color == theme.token_color('session_selected')
        assert_no_blue_selection(space_image, allow_cleartype_fringe=True)
        assert_no_blue_selection(button_image, allow_cleartype_fringe=True)
        blank = NavigationButton('', 'settings', compact=compact)
        try:
            blank.resize(300, blank.height())
            blank.setCheckable(True)
            blank.underMouse = lambda: False
            blank.setChecked(True)
            qapp.processEvents()
            assert_no_blue_selection(render(blank))
        finally:
            blank.close()
    finally:
        button.close()
        space.close()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_checked_menu_mark_stays_neutral(qapp, mode):
    theme.set_theme(mode)
    button = MenuRow('选项')
    blank = MenuRow('')
    try:
        for row, allow_fringe in ((button, True), (blank, False)):
            row.resize(220, 32)
            row.setCheckable(True)
            row.setChecked(True)
            assert_no_blue_selection(render(row), allow_cleartype_fringe=allow_fringe)
    finally:
        blank.close()
        button.close()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
def test_selected_theme_preview_has_neutral_border_icon_and_check(qapp, mode):
    theme.set_theme(mode)
    tile = ThemePreview('浅色', theme.LIGHT)
    blank = ThemePreview('', theme.LIGHT)
    try:
        for preview, allow_fringe in ((tile, True), (blank, False)):
            preview.resize(140, preview.height())
            preview.setChecked(True)
            assert_no_blue_selection(render(preview), allow_cleartype_fringe=allow_fringe)
    finally:
        blank.close()
        tile.close()


@pytest.mark.parametrize('initial', [theme.LIGHT, theme.DARK])
def test_cached_settings_selection_survives_theme_round_trip(qapp, initial):
    root = QWidget()
    root.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    root.setProperty(ROOT_PROPERTY, True)
    layout = QVBoxLayout(root)
    listing = QListWidget()
    listing.setObjectName('settingsCategories')
    listing.addItems(['常规', '显示'])
    listing.setCurrentRow(0)
    listing.setFixedHeight(100)
    blank_listing = QListWidget()
    blank_listing.setObjectName('settingsCategories')
    blank_listing.addItems(['  ', '  '])
    blank_listing.setCurrentRow(0)
    blank_listing.setFixedHeight(100)
    tabs = QTabBar()
    tabs.setObjectName('appearanceTabs')
    tabs.addTab('浅色')
    tabs.addTab('深色')
    blank_tabs = QTabBar()
    blank_tabs.setObjectName('appearanceTabs')
    blank_tabs.addTab('   ')
    blank_tabs.addTab('   ')
    switch = SettingsSwitch()
    switch.setChecked(True)
    checkbox = QCheckBox('启用')
    checkbox.setChecked(True)
    for widget in (listing, blank_listing, tabs, blank_tabs, switch, checkbox):
        layout.addWidget(widget)
    root.resize(340, 360)
    try:
        root.show()
        for mode in (initial, theme.DARK if initial == theme.LIGHT else theme.LIGHT, initial):
            theme.set_theme(mode)
            theme.refresh_widgets(root)
            qapp.processEvents()
            for widget in (listing, tabs):
                assert_no_blue_selection(render(widget), allow_cleartype_fringe=True)
            for widget in (blank_listing, blank_tabs, switch, checkbox):
                assert_no_blue_selection(render(widget))
    finally:
        root.close()


@pytest.mark.parametrize('initial', [theme.LIGHT, theme.DARK])
def test_native_selection_covers_existing_and_new_controls(qapp, initial):
    root = QWidget()
    fields = [QLineEdit(root), QPlainTextEdit(root), QListWidget(root), QComboBox(root)]
    try:
        for mode in (initial, theme.DARK if initial == theme.LIGHT else theme.LIGHT, initial):
            theme.set_theme(mode)
            qapp.processEvents()
            fresh = QLineEdit(root)
            for widget in (*fields, fresh):
                for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive,
                              QPalette.ColorGroup.Disabled):
                    palette = widget.palette()
                    # 文字选区走 `text_selection`：`selected` 是"面上的选中态"，
                    # 深色档与输入卡 #2c2c2e 只差 1 个灰阶，拿它画选区等于没画。
                    # 底色是实心蓝，字必须跟着 `text_selection_ink` 翻白。
                    assert palette.color(group, QPalette.ColorRole.Highlight) == theme.token_color('text_selection')
                    assert palette.color(group, QPalette.ColorRole.HighlightedText) == theme.token_color('text_selection_ink')
            fresh.deleteLater()
    finally:
        root.close()


@pytest.mark.parametrize('mode', [theme.LIGHT, theme.DARK])
@pytest.mark.parametrize('font_size', [14, 15, 18])
def test_ordered_list_markers_not_clipped_and_keep_baseline_on_selection(qapp, mode, font_size):
    """有序列表序号左缘不得被视口裁切，选中后基线与字色必须保持不变。"""
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(mode)
    row = ChatMessage('assistant', '')
    row.font_size = font_size
    row._sync_body_stylesheet()
    row.append(
        '这样看：\n\n'
        '1. 关掉旧页面。\n'
        '2. 打开新卡片。\n'
        '3. 检查序号与选中态。\n'
    )
    row.stream.finish()
    row.set_width(560)
    row.resize(560, 260)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()

        body = row.body
        canvas = QColor(theme.token('canvas'))

        def render_vp():
            img = QImage(body.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(canvas)
            with QPainter(img) as painter:
                body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
            return img

        unsel = render_vp()
        cursor = QTextCursor(body.document())
        cursor.select(QTextCursor.SelectionType.Document)
        body.setTextCursor(cursor)
        qapp.processEvents()
        sel = render_vp()

        doc_layout = body.document().documentLayout()
        block = body.document().begin()
        while block.isValid():
            if block.textList() is not None:
                rect = doc_layout.blockBoundingRect(block)
                y0 = max(0, int(rect.top()))
                y1 = min(unsel.height(), int(rect.bottom()) + 2)
                layout = block.layout()
                text_left = int((layout.position() + layout.lineAt(0).naturalTextRect().topLeft()).x())
                # 左边界 x=0 不得出现被裁切的列表墨迹，且编号左右均有留白。
                for y in range(y0, y1):
                    assert unsel.pixelColor(0, y) == canvas
                    assert sel.pixelColor(0, y) == canvas
                unsel_ys = [y for y in range(y0, y1) for x in range(1, text_left - 2)
                            if unsel.pixelColor(x, y) != canvas]
                sel_ys = [y for y in range(y0, y1) for x in range(1, text_left - 2)
                          if sel.pixelColor(x, y) != canvas]
                assert unsel_ys and sel_ys
                assert abs(min(unsel_ys) - min(sel_ys)) <= 1
                assert abs(max(unsel_ys) - max(sel_ys)) <= 1
                assert unsel.copy(0, y0, text_left - 2, y1 - y0) == sel.copy(0, y0, text_left - 2, y1 - y0)
                for y in range(y0, y1):
                    for x in range(0, text_left - 2):
                        assert not _is_blue_pixel(sel.pixelColor(x, y))
            block = block.next()

        # 仅在列表项中间拖选几个字时，序号也必须保持原样。
        list_block = body.document().begin().next()
        partial = QTextCursor(body.document())
        partial.setPosition(list_block.position() + 1)
        partial.setPosition(list_block.position() + 3, QTextCursor.MoveMode.KeepAnchor)
        body.setTextCursor(partial)
        qapp.processEvents()
        part_img = render_vp()
        rect = doc_layout.blockBoundingRect(list_block)
        layout = list_block.layout()
        text_left = int((layout.position() + layout.lineAt(0).naturalTextRect().topLeft()).x())
        y0 = max(0, int(rect.top()))
        y1 = min(unsel.height(), int(rect.bottom()) + 2)
        list_unsel_ys = [y for y in range(y0, y1) for x in range(1, text_left - 2)
                         if unsel.pixelColor(x, y) != canvas]
        part_ys = [y for y in range(y0, y1) for x in range(1, text_left - 2)
                   if part_img.pixelColor(x, y) != canvas]
        assert part_ys
        assert abs(min(list_unsel_ys) - min(part_ys)) <= 1
        assert abs(max(list_unsel_ys) - max(part_ys)) <= 1
        assert_no_blue_selection(part_img.copy(0, y0, text_left - 2, y1 - y0), allow_cleartype_fringe=True)
    finally:
        row.close()


def test_selecting_across_thematic_break_does_not_paint_tall_blue_bar(qapp):
    """全选跨过隐藏分隔线 `---` 时，左侧不应出现空行高的蓝色竖条。"""
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.DARK)
    row = ChatMessage('assistant', '')
    row.append('上一段。\n\n---\n\n下一段。')
    row.stream.finish()
    row.set_width(500)
    row.resize(500, 180)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        cursor = QTextCursor(row.body.document())
        cursor.select(QTextCursor.SelectionType.Document)
        row.body.setTextCursor(cursor)
        qapp.processEvents()

        sep = row.body.document().begin().next()
        assert not sep.text()
        assert row.body.document().documentLayout().blockBoundingRect(sep).height() <= 2.0

        img = QImage(row.body.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QColor(theme.token('canvas')))
        with QPainter(img) as painter:
            row.body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
        highlight = theme.token_color('text_selection')
        sep_rect = row.body.document().documentLayout().blockBoundingRect(sep)
        next_rect = row.body.document().documentLayout().blockBoundingRect(sep.next())
        blue_rows = [y for y in range(int(sep_rect.top()), int(next_rect.top()))
                     if img.pixelColor(1, y) == highlight]
        assert len(blue_rows) <= 2
    finally:
        row.close()


def test_shift_click_and_triple_click_preserve_selection_on_links(qapp):
    """含链接段落上的 Shift+Click 扩选与三击选整段不得被单击清环逻辑吞掉。"""
    from PySide6.QtGui import QTextCursor
    from PySide6.QtTest import QTest

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.DARK)
    row = ChatMessage('assistant', '')
    row.append('请打开 https://example.com/a/b.html 查看详情。')
    row.stream.finish()
    row.set_width(500)
    row.resize(500, 120)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        br = row.body
        doc = br.document()
        link_pos = doc.toPlainText().index('example.com')
        c = QTextCursor(doc)
        c.setPosition(link_pos)
        pt = br.cursorRect(c).center()

        c0 = QTextCursor(doc)
        c0.setPosition(0)
        br.setTextCursor(c0)
        QTest.mouseClick(br.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pt)
        qapp.processEvents()
        assert br.textCursor().hasSelection()
        assert 'https://' in br.textCursor().selectedText()

        QTest.mouseDClick(br.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt)
        qapp.processEvents()
        QTest.mousePress(br.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt)
        QTest.mouseRelease(br.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pt)
        qapp.processEvents()
        assert br.textCursor().hasSelection()
        assert '查看详情' in br.textCursor().selectedText()
    finally:
        row.close()


@pytest.mark.parametrize('dpr', [1.0, 1.5])
def test_selection_does_not_shift_list_markers_or_cleartype_unselected_lines(qapp, dpr):
    """局部拖选时，同消息内未选中的首行正文与序号不得发生 ClearType 彩边切换或亚像素横移。"""
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.DARK)
    row = ChatMessage('assistant', '')
    row.font_size = 15
    row._sync_body_stylesheet()
    row.append(
        '这样看：\n\n'
        '1. 关掉旧页面。\n'
        '2. 打开新卡片。\n'
        '3. 检查序号与选中态。\n'
    )
    row.stream.finish()
    row.set_width(560)
    row.resize(560, 260)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        body = row.body
        doc = body.document()
        canvas = QColor(theme.token('canvas'))

        def render_dpr():
            sz = body.viewport().size()
            img = QImage(
                int(round(sz.width() * dpr)),
                int(round(sz.height() * dpr)),
                QImage.Format.Format_ARGB32_Premultiplied,
            )
            img.setDevicePixelRatio(dpr)
            img.fill(canvas)
            with QPainter(img) as painter:
                body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
            return img

        unsel = render_dpr()

        first_block = doc.begin()
        third_item = first_block.next().next().next()
        partial = QTextCursor(doc)
        partial.setPosition(third_item.position() + 1)
        partial.setPosition(third_item.position() + 4, QTextCursor.MoveMode.KeepAnchor)
        body.setTextCursor(partial)
        qapp.processEvents()
        part_sel = render_dpr()

        doc_layout = doc.documentLayout()
        top_rect = doc_layout.blockBoundingRect(first_block)
        top_h = max(1, int(top_rect.bottom() * dpr))
        assert unsel.copy(0, 0, unsel.width(), top_h) == part_sel.copy(0, 0, part_sel.width(), top_h)

        # 全选跨过列表时，每个序号槽位也必须与未选中时逐像素一致（零左右/上下跳动）。
        full = QTextCursor(doc)
        full.select(QTextCursor.SelectionType.Document)
        body.setTextCursor(full)
        qapp.processEvents()
        full_sel = render_dpr()

        block = first_block.next()
        while block.isValid():
            if block.textList() is not None:
                rect = doc_layout.blockBoundingRect(block)
                layout = block.layout()
                text_left = int(((layout.position() + layout.lineAt(0).naturalTextRect().topLeft()).x() - 2) * dpr)
                y0 = max(0, int(rect.top() * dpr))
                y1 = min(unsel.height(), int((rect.bottom() + 2) * dpr))
                assert unsel.copy(0, y0, text_left, y1 - y0) == full_sel.copy(0, y0, text_left, y1 - y0)
            block = block.next()
    finally:
        row.close()


def test_ordered_marker_matches_inline_digit_baseline_and_partial_dirty_is_seam_free(qapp):
    """有序列表数字编号不得因空白符字体回退而下沉；奇偶局部重绘在 150% DPI 下不得错位。"""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QColor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.DARK)
    row = ChatMessage('assistant', '')
    row.font_size = 15
    row._sync_body_stylesheet()
    row.append('3. 等约 23 秒，加载层消失。\n')
    row.stream.finish()
    row.set_width(560)
    row.resize(560, 120)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        body = row.body
        canvas = QColor(theme.token('canvas'))
        dpr = 1.5
        sz = body.viewport().size()

        full_img = QImage(
            int(round(sz.width() * dpr)),
            int(round(sz.height() * dpr)),
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        full_img.setDevicePixelRatio(dpr)
        full_img.fill(canvas)
        with QPainter(full_img) as painter:
            body.viewport().render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)

        block = body.document().begin()
        line = block.layout().lineAt(0)
        text_left = int((block.layout().position() + line.naturalTextRect().topLeft()).x() * dpr) - 2
        marker_ys = [
            y for y in range(full_img.height())
            for x in range(1, text_left)
            if full_img.pixelColor(x, y) != canvas
        ]
        # 行尾或行中“23”的像素垂直范围：编号与行内数字必须处于同一基线高度。
        inline_pos = body.document().toPlainText().index('23')
        c = body.textCursor()
        c.setPosition(inline_pos)
        x_start = max(text_left + 4, int((body.cursorRect(c).left() - 2) * dpr))
        c.setPosition(inline_pos + 2)
        x_end = min(full_img.width(), int((body.cursorRect(c).right() + 2) * dpr))
        inline_ys = [
            y for y in range(full_img.height())
            for x in range(x_start, x_end)
            if full_img.pixelColor(x, y) != canvas
        ]
        assert marker_ys and inline_ys
        assert abs(min(marker_ys) - min(inline_ys)) <= 1
        assert abs(max(marker_ys) - max(inline_ys)) <= 1

        # 模拟鼠标点击在奇偶 x 位置触发的局部重绘区域：像素必须与整帧完全一致。
        for dirty_x in (35, 36, 37, 38, 45, 46):
            dirty = QRect(dirty_x, 0, 22, sz.height())
            part_img = full_img.copy()
            with QPainter(part_img) as painter:
                painter.fillRect(dirty, canvas)
                body.viewport().render(painter, dirty.topLeft(), QRegion(dirty), QWidget.RenderFlag.DrawChildren)
            assert part_img == full_img
    finally:
        row.close()


@pytest.mark.parametrize('dpr', [1.25, 1.5, 1.75])
def test_blit_device_pixmap_eliminates_fractional_dpr_midpoint_seam(qapp, dpr):
    """小数 DPR + 负奇数逻辑偏移下，_blit_device_pixmap 必须消除 Qt 中点 1px 跳变并与局部贴图完全一致。"""
    import math

    from PySide6.QtGui import QColor, QPixmap

    from codepulse.desktop.chat.desktop_chat_widgets import _blit_device_pixmap

    pw, ph = 80, 936
    src_img = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
    src_img.setDevicePixelRatio(dpr)
    src_img.fill(QColor(0, 0, 0))
    for py in range(0, ph, 2):
        for px in range(pw):
            src_img.setPixelColor(px, py, QColor(255, 255, 255))
    src = QPixmap.fromImage(src_img)
    src.setDevicePixelRatio(dpr)

    for wy in (-119, -118, -115, -63, -62, -61, -3, -2, -1):
        target = QImage(pw, 834, QImage.Format.Format_ARGB32_Premultiplied)
        target.setDevicePixelRatio(dpr)
        target.fill(QColor(0, 0, 0))
        with QPainter(target) as painter:
            painter.translate(0, wy)
            _blit_device_pixmap(painter, src)

        y0 = max(2, math.ceil(wy * dpr) + 2)
        y1 = min(target.height() - 2, math.floor(wy * dpr + ph) - 2)
        parities = {(target.pixelColor(20, y).red() > 128) == (y % 2 == 0) for y in range(y0, y1)}
        assert len(parities) == 1, f'mid-pixmap 1px seam at dpr={dpr}, wy={wy}'

        # 局部脏矩形贴图必须与整帧缓存贴图逐像素一致（含 dirty.top() == -wy）。
        top = -wy
        phys_y0 = math.floor(top * dpr)
        part = src.copy(0, phys_y0, pw, ph - phys_y0)
        part.setDevicePixelRatio(dpr)
        part_target = QImage(pw, 834, QImage.Format.Format_ARGB32_Premultiplied)
        part_target.setDevicePixelRatio(dpr)
        part_target.fill(QColor(0, 0, 0))
        with QPainter(part_target) as painter:
            painter.translate(0, wy)
            _blit_device_pixmap(painter, part, 0, phys_y0)
        for y in range(max(y0, math.ceil((wy * dpr) + phys_y0) + 1), y1):
            assert part_target.pixelColor(20, y) == target.pixelColor(20, y)
    assert src.devicePixelRatio() == dpr


def test_scrolled_chat_browser_selection_matches_cached_at_odd_offsets(qapp):
    """150% DPI 下正文滚动到奇数偏移后，切换选区/取消选区时未选中行不得产生 1px 偏移。"""
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QColor, QTextCursor

    from codepulse.desktop.chat.desktop_chat import ChatMessage

    theme.set_theme(theme.DARK)
    row = ChatMessage('assistant', '')
    row.font_size = 15
    row._sync_body_stylesheet()
    row.append('\n\n'.join(f'第 {i} 段：正文 `code_{i}` 与说明文字。' for i in range(1, 22)))
    row.stream.finish()
    row.set_width(560)
    row.resize(560, 1200)
    row.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    try:
        row.show()
        qapp.processEvents()
        body = row.body
        doc = body.document()
        canvas = QColor(theme.token('canvas'))
        dpr = 1.5
        vw = body.viewport().width()
        win_h = 556

        def render_scrolled(wy):
            img = QImage(round(vw * dpr), round(win_h * dpr), QImage.Format.Format_ARGB32_Premultiplied)
            img.setDevicePixelRatio(dpr)
            img.fill(canvas)
            with QPainter(img) as painter:
                painter.translate(0, wy)
                dirty = QRect(0, -wy, vw, win_h)
                body.viewport().render(painter, dirty.topLeft(), QRegion(dirty), QWidget.RenderFlag.DrawChildren)
            return img

        last_block = doc.lastBlock()
        for wy in (-61, -63, -99, -101):
            cur = body.textCursor()
            cur.clearSelection()
            body.setTextCursor(cur)
            qapp.processEvents()
            unsel = render_scrolled(wy)

            sel = QTextCursor(doc)
            sel.setPosition(last_block.position())
            sel.setPosition(last_block.position() + min(4, max(1, last_block.length() - 1)), QTextCursor.MoveMode.KeepAnchor)
            body.setTextCursor(sel)
            qapp.processEvents()
            selected = render_scrolled(wy)

            # 顶部 300 物理像素远离末尾选区，必须逐像素完全一致。
            assert unsel.copy(0, 0, unsel.width(), 300) == selected.copy(0, 0, selected.width(), 300)
    finally:
        row.close()
