"""Project rows stay stable while opening and refreshing conversations."""
from types import SimpleNamespace
import time
from collections import Counter
from time import monotonic

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QEnterEvent, QImage, QMouseEvent, QPainter, QWheelEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QListWidget, QListWidgetItem, QPushButton, QStyle, QStyleOptionSlider, QStyleOptionViewItem, QWidget

from codepulse.desktop import desktop_glass
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.shell import desktop_navigation as navigation
from codepulse import sessions as session_store
from codepulse.conversation import Conversation
from codepulse.desktop.theme.desktop_popup import CARD_GAP
from codepulse.desktop.shell.desktop_navigation_animation import HeightDisclosure
from codepulse.sessions import rename_session, save_session


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    yield app


def test_project_mouse_focus_does_not_leave_a_highlight_after_pointer_leaves(qapp):
    from PySide6.QtWidgets import QWidget
    from codepulse.desktop.shell.desktop_aether import ProjectRow

    host = QWidget()
    host.resize(400, 160)
    row = ProjectRow('空间', 3)
    row.setParent(host)
    row.setGeometry(10, 10, 300, row.height())
    host.show()
    host.activateWindow()
    qapp.processEvents()
    try:
        QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=QPoint(70, 15))
        QTest.mouseMove(host, QPoint(370, 130))
        qapp.processEvents()
        assert not row.paints_keyboard_focus()
        assert not row._shows_actions()
        row.clearFocus()
        row.setFocus(Qt.FocusReason.TabFocusReason)
        qapp.processEvents()
        assert row.paints_keyboard_focus(), 'Keyboard navigation must keep its visible focus feedback'
        QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=QPoint(70, 15))
        QTest.mouseMove(host, QPoint(370, 130))
        qapp.processEvents()
        assert not row.paints_keyboard_focus()
        assert not row._shows_actions()
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('state', [QStyle.StateFlag.State_Selected, QStyle.StateFlag.State_MouseOver])
def test_recent_and_space_row_highlights_match(qapp, mode, state):
    """Compare painted fills and corners, including theme and interaction states."""
    from PySide6.QtGui import QRegion
    from PySide6.QtWidgets import QWidget
    from codepulse.desktop.shell.desktop_aether import ProjectRow

    before = theme.current()
    theme.set_theme(mode)
    space = ProjectRow('', 0)
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    item = QListWidgetItem('', listing)
    delegate = navigation.ConversationDelegate(listing)
    try:
        space.resize(300, space.height())
        space.underMouse = lambda: True
        size = space.size()
        images = []
        for is_space in (True, False):
            image = QImage(size, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(Qt.GlobalColor.transparent)
            painter = QPainter(image)
            try:
                if is_space:
                    space.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
                else:
                    option = QStyleOptionViewItem()
                    option.widget = listing
                    option.rect = QRect(QPoint(), size)
                    option.state = QStyle.StateFlag.State_Enabled | state
                    delegate.paint(painter, option, listing.indexFromItem(item))
            finally:
                painter.end()
            expected_surface = theme.token_color(
                'sidebar_hover'
                if is_space or state == QStyle.StateFlag.State_MouseOver
                else 'session_selected'
            )
            assert image.pixelColor(size.width() // 2, size.height() // 2) == expected_surface
            images.append(image)
        # Keep icons, titles and trailing actions outside the compared regions.
        if state == QStyle.StateFlag.State_MouseOver:
            for corner in (QRect(0, 0, 8, 8), QRect(0, size.height() - 8, 8, 8)):
                assert images[0].copy(corner) == images[1].copy(corner)
        else:
            # 选中会话采用无硬框柔和胶囊（`session_selected`），与悬停态 `sidebar_hover` 分层且保留上下 1px 缝隙。
            selected_fill = theme.token_color('session_selected')
            assert images[1].pixelColor(size.width() // 2, 1) == selected_fill
            assert images[1].pixelColor(size.width() // 2, size.height() - 2) == selected_fill
            assert images[1].pixelColor(1, size.height() // 2) == selected_fill
            assert images[1].pixelColor(size.width() - 2, size.height() // 2) == selected_fill
            assert images[1].pixelColor(size.width() // 2, 0).alpha() == 0
            assert images[0].pixelColor(size.width() // 2, 1) == theme.token_color('sidebar_hover')
    finally:
        space.close()
        listing.close()
        theme.set_theme(before)


def _surface_bands(image, color, column=None):
    """图像里每一段「卡片底色」连续像素的上下边界（沿一列自上而下扫）。"""
    palette = color if isinstance(color, (tuple, list)) else (color,)
    x = image.width() // 2 if column is None else column
    bands = []
    start = None
    for y in range(image.height()):
        pixel = image.pixelColor(x, y)
        solid = any(
            abs(pixel.red() - c.red()) <= 2
            and abs(pixel.green() - c.green()) <= 2
            and abs(pixel.blue() - c.blue()) <= 2
            for c in palette
        )
        if solid and start is None:
            start = y
        elif not solid and start is not None:
            bands.append((start, y - 1))
            start = None
    if start is not None:
        bands.append((start, image.height() - 1))
    return bands


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_compact_session_rows_keep_a_visible_gap_between_cards(qapp, mode):
    """相邻两行的圆角卡之间必须留出一道看得见的缝。

    参考图里每一行都是各自独立的圆角卡片，行与行之间有 2px 的缝
    （150% 屏上约 3 物理像素）；之前胶囊铺满整行，两行连成一片。
    """
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    for index in range(2):
        QListWidgetItem(f'会话 {index}', listing)
    delegate = navigation.ConversationDelegate(listing)
    listing.setItemDelegate(delegate)
    listing.resize(320, 120)
    listing.show()
    qapp.processEvents()
    surface = theme.token_color('session_selected')
    try:
        row_height = listing.visualItemRect(listing.item(0)).height()
        image = QImage(320, row_height * 2, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(theme.token_color('sidebar'))
        painter = QPainter(image)
        try:
            for row, state in enumerate((QStyle.StateFlag.State_Selected,
                                         QStyle.StateFlag.State_MouseOver)):
                option = QStyleOptionViewItem()
                option.widget = listing
                option.rect = QRect(0, row * row_height, 320, row_height)
                option.state = QStyle.StateFlag.State_Enabled | state
                delegate.paint(painter, option, listing.model().index(row, 0))
        finally:
            painter.end()
        bands = _surface_bands(image, (surface, theme.token_color('sidebar_hover')))
        assert len(bands) == 2, '相邻两行必须各自是一张卡片，不能连成一片'
        (top, bottom), (next_top, next_bottom) = bands
        # 胶囊在行内上下各内缩 1px：卡片比行矮 2px。
        assert bottom - top + 1 == row_height - 2
        assert next_bottom - next_top + 1 == row_height - 2
        # 行与行之间那道缝：上下各内缩 1px 合起来是 2px。
        assert next_top - bottom - 1 >= 2
    finally:
        listing.close()
        theme.set_theme(before)


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('compact', [True, False])
@pytest.mark.parametrize('pinned,running', [(False, True), (True, False), (True, True)])
def test_session_status_dots_do_not_erase_title(qapp, mode, compact, pinned, running):
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', compact)
    item = QListWidgetItem('会话标题应该始终显示', listing)
    delegate = navigation.ConversationDelegate(listing)
    option = QStyleOptionViewItem()
    option.widget = listing
    option.rect = QRect(0, 0, 300, 30 if compact else 52)
    option.state = QStyle.StateFlag.State_Enabled | QStyle.StateFlag.State_Selected

    def render(is_pinned, is_running):
        item.setData(navigation.PINNED_ROLE, is_pinned)
        item.setData(navigation.RUNNING_ROLE, is_running)
        image = QImage(option.rect.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        try:
            delegate.paint(painter, option, listing.model().index(0, 0))
        finally:
            painter.end()
        # Exclude the status dot and the menu; compare the actual title pixels.
        return image.copy(QRect(40, 1, 180, 28))

    try:
        reference = render(False, False)
        # Offscreen outline fonts may be aliased; detect actual glyphs instead
        # of requiring an arbitrary count of antialias colours.
        item.setText('')
        blank = render(False, False)
        item.setText('会话标题应该始终显示')
        assert reference != blank
        assert render(pinned, running) == reference
        assert render(False, False) == reference
    finally:
        listing.close()
        theme.set_theme(before)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_compact_row_hides_timestamp_and_fades_title_at_right_edge(qapp, mode):
    """紧凑会话行不绘制行尾相对时间，长标题铺满并在右侧留白前平滑渐隐。"""
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    title = '帮我写一个游戏，你是一名资深游戏策划，先出完整方案再动工，越详细越好'
    item = QListWidgetItem(title, listing)
    item.setData(navigation.TIP_ROLE, ('', time.time() - 7200, '空间', ''))
    state = QStyle.StateFlag.State_None
    row_rect = QRect(0, 0, 320, navigation.ConversationDelegate.COMPACT_ROW_HEIGHT)

    def changed_pixels(before_img, after_img):
        return {(x, y) for x in range(before_img.width()) for y in range(before_img.height())
                if before_img.pixelColor(x, y) != after_img.pixelColor(x, y)}

    try:
        full, _ = _paint_row(listing, item, state, row_rect)
        item.setText('')
        with_stamp_meta, _ = _paint_row(listing, item, state, row_rect)
        item.setData(navigation.TIP_ROLE, ('', 0, '空间', ''))
        blank, _ = _paint_row(listing, item, state, row_rect)

        assert changed_pixels(blank, with_stamp_meta) == set(), '紧凑行常态不应绘制行尾相对时间'
        title_pixels = changed_pixels(blank, full)
        assert title_pixels, '行内应该画出了标题'
        title_alpha = [full.pixelColor(x, y).alpha() for x, y in title_pixels]
        assert any(0 < alpha < 100 for alpha in title_alpha), '渐隐尾部应该包含低透明度文字'
        title_right = max(x for x, _ in title_pixels)
        area_right = theme.sidebar_row_area(row_rect).right()
        assert area_right - 22 <= title_right <= area_right - 10, '标题应铺展至胶囊右缘留白处再渐隐'
    finally:
        listing.close()
        theme.set_theme(before)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_compact_hover_reveals_menu_and_keeps_title_anchor(qapp, mode):
    """选中态不画时间戳与菜单点；悬停时浮现行尾「⋯」，标题左侧起笔与字形零偏移。"""
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    item = QListWidgetItem('', listing)
    payload = ('', time.time() - 15 * 3600, '空间', '')
    item.setData(navigation.TIP_ROLE, payload)
    selected = QStyle.StateFlag.State_Selected
    hovered = selected | QStyle.StateFlag.State_MouseOver
    row_rect = QRect(0, 0, 320, navigation.ConversationDelegate.COMPACT_ROW_HEIGHT)
    try:
        selected_with_meta, _ = _paint_row(listing, item, selected, row_rect)
        menu_only, _ = _paint_row(listing, item, hovered, row_rect)
        item.setData(navigation.TIP_ROLE, ('', 0, '空间', ''))
        selected_without_meta, _ = _paint_row(listing, item, selected, row_rect)
        without_time_hover, _ = _paint_row(listing, item, hovered, row_rect)
        assert selected_with_meta == selected_without_meta, '选中态不应绘制行尾时间'
        assert menu_only == without_time_hover, '悬停时不应绘制行尾时间'
        assert menu_only != selected_with_meta, '悬停时应显示行尾三点菜单'
        assert _dark_pixels(menu_only, QRect(292, 6, 20, 16), 700) > 0

        item.setData(navigation.TIP_ROLE, payload)
        item.setText('长标题在悬停时应该保持左侧字形稳定，并在右侧三点菜单前平滑渐隐')
        plain, _ = _paint_row(listing, item, selected, row_rect)
        hover, _ = _paint_row(listing, item, hovered, row_rect)
        assert plain.copy(QRect(0, 0, 240, row_rect.height())) == hover.copy(QRect(0, 0, 240, row_rect.height()))
    finally:
        listing.close()
        theme.set_theme(before)


def _paint_row(listing, item, state, size=None, delegate=None):
    if size is None:
        size = QRect(0, 0, 320, 30)
    delegate = delegate or navigation.ConversationDelegate(listing)
    option = QStyleOptionViewItem()
    option.widget = listing
    option.rect = size
    option.state = QStyle.StateFlag.State_Enabled | state
    image = QImage(size.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        delegate.paint(painter, option, listing.model().index(listing.row(item), 0))
    finally:
        painter.end()
    return image, delegate


def _ink_left(image, threshold=40):
    """最左的实心墨迹列——用来量标题实际起笔的位置。"""
    for x in range(image.width()):
        for y in range(image.height()):
            if image.pixelColor(x, y).alpha() > threshold:
                return x
    return None


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_title_inset_property_aligns_rows_to_the_section_heading(qapp, mode):
    """「最近」区的行标题缩进可以整体改写：默认按空间名（36），区里按标题（12）。"""
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    item = QListWidgetItem('会话标题', listing)
    row = QRect(0, 0, 320, navigation.ConversationDelegate.COMPACT_ROW_HEIGHT)
    try:
        plain, _ = _paint_row(listing, item, QStyle.StateFlag.State_None, row)
        listing.setProperty('titleInset', navigation.HEADING_TEXT_INSET)
        aligned, _ = _paint_row(listing, item, QStyle.StateFlag.State_None, row)
        plain_left, aligned_left = _ink_left(plain), _ink_left(aligned)
        assert plain_left is not None and aligned_left is not None
        from codepulse.desktop.shell.desktop_aether import ProjectRow
        # 默认（空间树里的会话）压在空间名的 TEXT_LEFT 上。
        assert plain_left == pytest.approx(ProjectRow.TEXT_LEFT, abs=2)
        # 和分区标题齐平的档位：起笔就在标题文字的 HEADING_TEXT_INSET 上。
        assert aligned_left == pytest.approx(navigation.HEADING_TEXT_INSET, abs=2)
        assert plain_left - aligned_left == pytest.approx(
            ProjectRow.TEXT_LEFT - navigation.HEADING_TEXT_INSET, abs=2
        )
    finally:
        listing.close()
        theme.set_theme(before)


def test_recent_rows_align_with_their_section_heading(client, qapp):
    """「最近 (N)」下面那一列会话要和标题的文字左缘齐在一条竖线上。"""
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp.processEvents()
    recent = client.recent_box
    assert recent.count() > 0
    assert recent.property('titleInset') == navigation.HEADING_TEXT_INSET

    # 两边的坐标都换算到侧栏滚动内容里再比：标题文字 vs 行标题实际的起笔位置。
    content = client.navigation_scroll.widget()
    _, text_rect, _, _ = client.recent_heading._heading_geometry()
    heading_left = client.recent_heading.mapTo(content, QPoint(0, 0)).x() + text_rect.left()
    viewport_left = recent.viewport().mapTo(content, QPoint(0, 0)).x()
    width = recent.viewport().width()
    row_left = []
    for index in range(min(3, recent.count())):
        item = recent.item(index)
        image, _ = _paint_row(recent, item, QStyle.StateFlag.State_None,
                              QRect(0, 0, width, recent.visualItemRect(item).height()))
        row_left.append(viewport_left + _ink_left(image))
    assert all(left is not None for left in row_left)
    for left in row_left:
        assert left == pytest.approx(heading_left, abs=2.5), '最近区的行标题没有和分区标题对齐'

    from codepulse.desktop.shell.desktop_aether import ProjectRow
    # 空间树里挂在空间名下的会话仍按 ProjectRow.TEXT_LEFT 缩进，没有被这次改动带走。
    inside = client.sidebar_navigation.project_lists[client.project]
    assert inside.count() > 0
    item = inside.item(0)
    image, _ = _paint_row(inside, item, QStyle.StateFlag.State_None,
                          QRect(0, 0, width, inside.visualItemRect(item).height()))
    assert _ink_left(image) == pytest.approx(ProjectRow.TEXT_LEFT, abs=2)


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('compact', [True, False])
@pytest.mark.parametrize('recent', [True, False])
def test_row_stamp_says_just_now_within_a_minute(qapp, mode, compact, recent):
    """行尾时间一分钟以内一律「刚刚」——秒级数字在列表里只是噪音。"""
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', compact)
    if recent:
        listing.setProperty('titleInset', navigation.HEADING_TEXT_INSET)
    item = QListWidgetItem('刚发的这句话', listing)
    item.setData(navigation.TIP_ROLE, ('刚发的这句话', time.time() - 45, '空间', ''))
    try:
        delegate = navigation.ConversationDelegate(listing)
        listing.setItemDelegate(delegate)
        assert delegate.stamp_text(time.time() - 45) == '刚刚'
        assert delegate.stamp_text(time.time() - 59) == '刚刚'
        # 过一分钟才开始报分钟；没有时间戳（空行）不画。
        assert delegate.stamp_text(time.time() - 60) == '1分钟前'
        assert delegate.stamp_text(time.time() - 150) == '2分钟前'
        assert delegate.stamp_text(0) == ''
        # 文案确实落进行尾：这一行走一次真实 paint 不能抛，标题也还在。
        image, _ = _paint_row(listing, item, QStyle.StateFlag.State_None)
        assert _ink_left(image) is not None
    finally:
        listing.close()
        theme.set_theme(before)


def test_row_stamps_repaint_on_a_tick(client):
    """行尾时间靠定时重绘推进：空闲列表不会一直挂着过期的「刚刚」。"""
    nav = client.sidebar_navigation
    assert nav._stamp_timer.isActive()
    assert nav._stamp_timer.interval() <= 60_000
    listing = client.recent_box
    assert listing.count() > 0
    stamp = listing.item(0).data(navigation.TIP_ROLE)
    current = listing.currentRow()
    nav.refresh_stamps()
    # 只 update 视口：模型里的时间戳和选中都不能被 tick 动到。
    assert listing.item(0).data(navigation.TIP_ROLE) == stamp
    assert listing.currentRow() == current


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('compact', [True, False])
@pytest.mark.parametrize('recent', [True, False])
@pytest.mark.parametrize('state', [QStyle.StateFlag.State_None,
                                  QStyle.StateFlag.State_Selected,
                                  QStyle.StateFlag.State_MouseOver])
def test_running_marker_sits_at_recent_row_end_and_absent_from_spaces(qapp, mode, compact, recent, state):
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', compact)
    listing.setProperty('runningIndicator', recent)
    item = QListWidgetItem('', listing)
    # A running conversation shows its running marker only in the recent list.
    item.setData(navigation.PINNED_ROLE, False)
    item.setData(navigation.RUNNING_ROLE, True)
    size = QRect(0, 0, 320, navigation.ConversationDelegate.COMPACT_ROW_HEIGHT if compact else 52)
    # 运行标记是一个 12px 的白色 conic 环：整圈是渐变扫过，绝大多数像素都是
    # 「墨色 × 某个透明度」叠在行底色上，不可能和墨色全等。所以认定方式改成
    # 「这一块里和行底色不一样」，位置用外接框量。
    ink = theme.token_color('ink')
    marker_size = navigation.ConversationDelegate.SPIN_SIZE
    center_x = 302 if compact else 301
    # 紧凑行只有一行标题，标题的中线就是行中线；完整行是标题块
    # （顶部 ui_px(4) 起、高 ui_px(23)）的中线。
    title_center_y = (navigation.ConversationDelegate.COMPACT_ROW_HEIGHT / 2 if compact
                      else 7 + navigation.typography.ui_px(23) / 2)
    window = QRect(round(center_x) - 8, round(title_center_y) - 8, 17, 17)

    def solid_ink(color):
        """近实心的墨色：只可能是画出来的标记本身，不会是抗锯齿后的边。"""
        return (color.alpha() > 200
                and abs(color.red() - ink.red()) <= 12
                and abs(color.green() - ink.green()) <= 12
                and abs(color.blue() - ink.blue()) <= 12)

    def scan(image):
        """窗口里和底色不同的像素：底色取该窗口的众数（行底色占绝对多数）。"""
        box = window.intersected(image.rect())
        colors = Counter(image.pixelColor(x, y).getRgb()
                         for y in range(box.top(), box.bottom() + 1)
                         for x in range(box.left(), box.right() + 1))
        background = QColor(*colors.most_common(1)[0][0])
        return [(x, y) for y in range(box.top(), box.bottom() + 1)
                for x in range(box.left(), box.right() + 1)
                if max(abs(image.pixelColor(x, y).red() - background.red()),
                       abs(image.pixelColor(x, y).green() - background.green()),
                       abs(image.pixelColor(x, y).blue() - background.blue()),
                       abs(image.pixelColor(x, y).alpha() - background.alpha())) > 24]
    try:
        image, _ = _paint_row(listing, item, state, size)
        # 左侧装订线（标题起点之前）不该出现运行标记。
        assert all(not solid_ink(image.pixelColor(x, y))
                   for y in range(image.height()) for x in range(30))
        pixels = scan(image)
        hovered = state == QStyle.StateFlag.State_MouseOver
        if not recent:
            # 悬停时行尾画的本来就是三点菜单，和标记同位置，这里不判像素；
            # 菜单与标记的避让由 test_recent_running_indicator_does_not_overlap_menu_hit_target 管。
            if not hovered:
                assert not pixels
            return
        assert pixels
        left = min(x for x, _ in pixels)
        right = max(x for x, _ in pixels)
        top = min(y for _, y in pixels)
        bottom = max(y for _, y in pixels)
        assert right - left + 1 >= marker_size - 2
        assert bottom - top + 1 >= marker_size - 2
        assert (left + right + 1) / 2 == pytest.approx(center_x, abs=1.2)
        assert (top + bottom + 1) / 2 == pytest.approx(title_center_y, abs=1.2)
        item.setData(navigation.RUNNING_ROLE, False)
        if not hovered:
            stopped, _ = _paint_row(listing, item, state, size)
            assert not scan(stopped)
    finally:
        listing.close()
        theme.set_theme(before)


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('compact', [True, False])
@pytest.mark.parametrize('state', [QStyle.StateFlag.State_None, QStyle.StateFlag.State_Selected])
def test_pinned_session_draws_trailing_pin_icon_without_left_accent_dot(qapp, mode, compact, state):
    """置顶会话去掉左侧蓝点，在行尾绘制精致图钉图标，悬停时由三点菜单无跳动接替。"""
    before = theme.current()
    theme.set_theme(mode)
    listing = QListWidget()
    listing.setProperty('compactConversation', compact)
    listing.setProperty('titleInset', navigation.HEADING_TEXT_INSET)
    item = QListWidgetItem('', listing)
    size = QRect(0, 0, 320, navigation.ConversationDelegate.COMPACT_ROW_HEIGHT if compact else 52)
    try:
        item.setData(navigation.PINNED_ROLE, False)
        unpinned_img, _ = _paint_row(listing, item, state, size)
        item.setData(navigation.PINNED_ROLE, True)
        pinned_img, _ = _paint_row(listing, item, state, size)

        # 左侧装订线不再绘制蓝色置顶圆点。
        assert pinned_img.copy(QRect(0, 0, 40, size.height())) == unpinned_img.copy(QRect(0, 0, 40, size.height()))
        # 右侧行尾槽位出现图钉图标像素。
        trailing_box = QRect(size.width() - 34, 0, 32, size.height())
        assert pinned_img.copy(trailing_box) != unpinned_img.copy(trailing_box)
        # 悬停态三点菜单干净接替图钉，不叠加双图标。
        hovered_unpinned, _ = _paint_row(listing, item, QStyle.StateFlag.State_MouseOver, size)
        item.setData(navigation.PINNED_ROLE, False)
        hovered_plain, _ = _paint_row(listing, item, QStyle.StateFlag.State_MouseOver, size)
        assert hovered_unpinned.copy(trailing_box) == hovered_plain.copy(trailing_box)
    finally:
        listing.close()
        theme.set_theme(before)


def test_recent_running_spinner_rotates_and_timer_stops_when_idle_or_hidden(qapp):
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    listing.setProperty('runningIndicator', True)
    item = QListWidgetItem('', listing)
    delegate = navigation.ConversationDelegate(listing)
    listing.setItemDelegate(delegate)
    listing.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    listing.resize(320, 70)
    try:
        listing.show()
        assert not delegate._spin_timer.isActive()
        item.setData(navigation.RUNNING_ROLE, True)
        assert delegate._spin_timer.isActive()
        first, _ = _paint_row(listing, item, QStyle.StateFlag.State_Selected, delegate=delegate)
        spy = QSignalSpy(delegate._spin_timer.timeout)
        assert spy.wait(delegate.SPIN_INTERVAL + 200)
        second, _ = _paint_row(listing, item, QStyle.StateFlag.State_Selected, delegate=delegate)
        # 转了 16ms（约 7°），标记会变；标题和左侧装订线一个像素都不许动。
        assert first != second
        # Only the trailing indicator changes, never the title or left gutter.
        assert first.copy(QRect(0, 0, 290, 30)) == second.copy(QRect(0, 0, 290, 30))
        listing.hide()
        assert not delegate._spin_timer.isActive()
        listing.show()
        assert delegate._spin_timer.isActive()
        item.setData(navigation.RUNNING_ROLE, False)
        assert not delegate._spin_timer.isActive()
        item.setData(navigation.RUNNING_ROLE, True)
        assert delegate._spin_timer.isActive()
        listing.clear()
        assert not delegate._spin_timer.isActive()
    finally:
        listing.close()


def test_recent_running_indicator_does_not_overlap_menu_hit_target(qapp):
    from codepulse.glass.chrome import SessionList

    listing = SessionList()
    listing.setProperty('compactConversation', True)
    listing.setProperty('runningIndicator', True)
    item = QListWidgetItem('正在运行的会话', listing)
    item.setData(navigation.RUNNING_ROLE, True)
    delegate = navigation.ConversationDelegate(listing)
    listing.setItemDelegate(delegate)
    listing.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    listing.resize(320, 60)
    try:
        listing.show()
        qapp.processEvents()
        row = listing.visualItemRect(item)
        target = delegate.menu_rect(row, listing.indexFromItem(item))
        marker = QPoint(row.right() - 18, row.center().y())
        assert not target.contains(marker)
        spy = QSignalSpy(listing.menuRequested)
        QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton, pos=marker)
        assert spy.count() == 0
        QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton, pos=target.center().toPoint())
        assert spy.count() == 1
    finally:
        listing.close()


def _dark_pixels(image, rect, threshold=520):
    count = 0
    for y in range(rect.top(), rect.bottom()):
        for x in range(rect.left(), rect.right()):
            color = image.pixelColor(x, y)
            # 透明像素的 RGB 是 0,0,0，不能当成"深色文字"算进去。
            if color.alpha() > 0 and sum(color.getRgb()[:3]) < threshold:
                count += 1
    return count


def test_selected_row_uses_soft_grey_pill_consistent_title_weight_without_time(qapp):
    """当前会话使用大圆角柔和底色 + 恒定 Regular(400) 标题字重，行尾不显示相对时间。"""
    before = theme.current()
    theme.set_theme('light')
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    item = QListWidgetItem('协助实现待定需求', listing)
    item.setData(navigation.TIP_ROLE, ('协助实现待定需求', time.time() - 420, '空间', ''))
    row_rect = QRect(0, 0, 320, navigation.ConversationDelegate.COMPACT_ROW_HEIGHT)
    try:
        selected, delegate = _paint_row(listing, item, QStyle.StateFlag.State_Selected, row_rect)
        plain, _ = _paint_row(listing, item, QStyle.StateFlag.State_None, row_rect)
        # 行内缩进区没有文字，采到的就是底色；圆角较大故外角透明、中线实心；未选中行不铺底色。
        assert selected.pixelColor(1, 1).alpha() == 0
        assert selected.pixelColor(8, row_rect.height() // 2) == theme.token_color('session_selected')
        assert plain.pixelColor(8, row_rect.height() // 2).alpha() == 0
        # 紧凑行不绘制行尾相对时间，短标题右侧保持干净留白。
        assert _dark_pixels(selected, QRect(236, 4, 80, row_rect.height() - 8), 700) == 0
        # 常态与选中态保持同一原生 Regular(400) 字重，中英文字形与宽度完全稳定。
        assert delegate._title_font.weight() == 400
        assert delegate._title_strong_font.weight() == delegate._title_font.weight()
    finally:
        listing.close()
        theme.set_theme(before)


@pytest.mark.parametrize('mode', ['light', 'dark'])
@pytest.mark.parametrize('ui_size', [14, 16, 18])
@pytest.mark.parametrize('title', ['你知道aa榜测试模型对比分析', '创建一个HTML，内容简单点'])
def test_mixed_script_session_title_does_not_shift_on_selection(qapp, mode, ui_size, title):
    """混排标题（中英文/数字）在点击选中、取消选中与悬停切换时，字形宽度与水平落位零偏移。"""
    from codepulse.desktop.theme import desktop_typography as typography

    before_theme = theme.current()
    before_size = typography._ui_font_size
    theme.set_theme(mode)
    typography.set_ui_font_size(ui_size)
    listing = QListWidget()
    listing.setProperty('compactConversation', True)
    listing.setProperty('titleInset', navigation.HEADING_TEXT_INSET)
    item = QListWidgetItem(title, listing)
    item.setData(navigation.TIP_ROLE, (title, time.time() - 18 * 3600, '空间', ''))
    row_rect = QRect(0, 0, 212, typography.ui_px(navigation.ConversationDelegate.COMPACT_ROW_HEIGHT))
    try:
        delegate = navigation.ConversationDelegate(listing)

        def paint_on_sidebar(state):
            image = QImage(row_rect.size(), QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(theme.token_color('sidebar'))
            option = QStyleOptionViewItem()
            option.widget = listing
            option.rect = row_rect
            option.state = QStyle.StateFlag.State_Enabled | state
            painter = QPainter(image)
            try:
                delegate.paint(painter, option, listing.model().index(0, 0))
            finally:
                painter.end()
            return image

        plain = paint_on_sidebar(QStyle.StateFlag.State_None)
        hovered = paint_on_sidebar(QStyle.StateFlag.State_MouseOver)
        selected = paint_on_sidebar(QStyle.StateFlag.State_Selected)
        sel_hover = paint_on_sidebar(QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver)

        # 字体度量严格一致：选中前后文字总宽与右侧渐隐触发条件零变化。
        assert delegate._title_strong_metrics.horizontalAdvance(title) == delegate._title_metrics.horizontalAdvance(title)

        # 按各自底色与文字色还原标题区域的墨迹覆盖率（0..1），逐像素验证字形与渐隐完全重合。
        def normalized_coverage(image: QImage, bg: QColor, ink: QColor) -> list[float]:
            span = max(1.0, abs(ink.red() - bg.red()) + abs(ink.green() - bg.green()) + abs(ink.blue() - bg.blue()))
            values = []
            for y in range(2, image.height() - 2):
                for x in range(navigation.HEADING_TEXT_INSET, 140):
                    c = image.pixelColor(x, y)
                    diff = abs(c.red() - bg.red()) + abs(c.green() - bg.green()) + abs(c.blue() - bg.blue())
                    values.append(min(1.0, diff / span))
            return values

        title_ink = theme.token_color('session_title')
        selected_ink = theme.token_color('ink')
        base_cov = normalized_coverage(plain, theme.token_color('sidebar'), title_ink)
        assert max(base_cov) > 0.7, '标题区域应渲染出清晰文字墨迹'
        for img, bg_token, ink in (
            (hovered, 'sidebar_hover', title_ink),
            (selected, 'session_selected', selected_ink),
            (sel_hover, 'session_selected', selected_ink),
        ):
            other_cov = normalized_coverage(img, theme.token_color(bg_token), ink)
            max_delta = max(abs(a - b) for a, b in zip(base_cov, other_cov))
            assert max_delta < 0.03, f'选中/悬停切换导致字形或渐隐发生偏移（最大覆盖率差 {max_delta:.3f}）'
    finally:
        listing.close()
        typography.set_ui_font_size(before_size)
        theme.set_theme(before_theme)


def test_wide_row_hover_uses_neutral_grey_distinct_from_selection(qapp):
    """宽档会话行（`w.sessions_box`）悬停使用无蓝偏中性灰 `sidebar_hover`，比选中态 `session_selected` 更轻柔。"""
    before = theme.current()
    theme.set_theme('light')
    listing = QListWidget()
    item = QListWidgetItem('协助实现待定需求', listing)
    item.setData(navigation.TIP_ROLE, ('协助实现待定需求', time.time() - 420, '空间', ''))
    try:
        hovered, _ = _paint_row(listing, item, QStyle.StateFlag.State_MouseOver)
        selected, _ = _paint_row(listing, item, QStyle.StateFlag.State_Selected)
        hover_col = hovered.pixelColor(8, 15)
        select_col = selected.pixelColor(8, 15)
        assert hover_col == theme.token_color('sidebar_hover')
        assert select_col == theme.token_color('session_selected')
        assert hover_col.red() == hover_col.green() == hover_col.blue()
        assert hover_col.lightness() > select_col.lightness()
    finally:
        listing.close()
        theme.set_theme(before)


@pytest.fixture
def client(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_glass, "load", lambda _: SimpleNamespace(
        providers=[SimpleNamespace(name="local", model="test-model")]))
    # 「查看更多」的展开态持久化在共享的 QSettings 里；每个用例回到默认折叠，
    # 否则上一个点过「查看更多」的用例会把展开态漏给后面的。
    from codepulse.desktop.settings.desktop_settings import open_desktop_settings
    from PySide6.QtCore import QSettings as _QSettings
    persisted = open_desktop_settings(settings_factory=_QSettings)
    persisted.setValue("navigation/recentShowAll", False)
    persisted.setValue("navigation/spacesShowAll", False)
    # 空间树展开态 2026-11-20 起也会落盘；不回到空，前一个用例点开的空间会被
    # 下一个用例当成"用户上次留下的展开态"恢复，折叠/展开用例随机一红。
    persisted.setValue("navigation/expandedProjects", [])
    persisted.sync()
    # 预置档案要写进桌面端的作用域（`sessions/desktop/`）：会话记录按客户端分域后，
    # 按默认（终端）作用域写下的会话，桌面端列表里不会出现。
    session_store.set_client(session_store.CLIENT_DESKTOP)
    for index in range(24):
        conversation = Conversation()
        conversation.add_user(f"问题 {index}")
        conversation.add_assistant(f"回答 {index}")
        save_session(str(tmp_path), f"chat-{index:02}", conversation, title=f"对话 {index}")
    window = desktop_glass.SilverDesktopApp(tmp_path)
    window.user_config_path = tmp_path / "absent-config.yaml"
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    qapp.processEvents()
    window._refresh_sessions()
    qapp.processEvents()
    yield window
    window.close()
    window.deleteLater()


def expand_default_workspace(client, qapp):
    """启动默认收起（2026-11-19 展开态持久化后的新契约）。

    需要从"树已展开"起手的用例先走一次用户手势（`_toggle_project`）撑开——
    旧版靠启动时无条件 `expanded = {w.project}`，那个种子已删：老用户在旧版
    下收起过但没落盘，重启不能再被撑开。
    """
    nav = client.sidebar_navigation
    if client.project in nav.expanded:
        return
    nav._toggle_project(client.project)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


@pytest.mark.parametrize('compact', [True, False])
def test_reused_conversation_delegate_follows_live_font_size(qapp, compact):
    from codepulse.desktop.theme import desktop_typography as typography
    listing = QListWidget()
    listing.setProperty('compactConversation', compact)
    QListWidgetItem('会话字体随设置实时变化', listing)
    delegate = navigation.ConversationDelegate(listing)
    option = QStyleOptionViewItem()
    option.widget = listing
    option.rect = QRect(0, 0, 360, 70)
    option.state = QStyle.StateFlag.State_Enabled

    def render():
        image = QImage(option.rect.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        try:
            delegate.paint(painter, option, listing.model().index(0, 0))
        finally:
            painter.end()
        return image

    try:
        typography.set_ui_font_size(14)
        original = render()
        assert render() == original
        typography.set_ui_font_size(18)
        assert render() != original
        typography.set_ui_font_size(14)
        assert render() == original
    finally:
        listing.close()


def _seed_project_sessions(client):
    """侧栏两个列表都能点：空间树下展开着的会话 + 「最近」区。"""
    client.resize(1200, 900)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp = QApplication.instance()
    qapp.processEvents()
    navigation = client.sidebar_navigation
    tree = navigation.project_lists[client.project]
    recent = client.recent_box
    assert tree.count() > 1 and recent.count() > 1
    return tree, recent


def _click_row(client, listing, index):
    """真点一下某一行，并等它真的被打开（打开走的是排队定时器）。"""
    item = listing.item(index)
    session_id = item.data(Qt.ItemDataRole.UserRole)
    QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton,
                     pos=listing.visualItemRect(item).center())
    deadline = monotonic() + 3
    while client.session_id != session_id and monotonic() < deadline:
        QTest.qWait(5)
    assert client.session_id == session_id
    return session_id


def _row_of(listing, session_id):
    return next(index for index in range(listing.count())
                if listing.item(index).data(Qt.ItemDataRole.UserRole) == session_id)


def test_clicking_recent_row_moves_the_highlight_off_the_space_tree(client, qapp):
    """点「最近」里的会话：只有那一行有底色，空间树不再跟着点亮。"""
    tree, recent = _seed_project_sessions(client)
    navigation = client.sidebar_navigation

    # 先选一条走空间树：它应该只有树里那一行亮。
    tree_id = tree.item(1).data(Qt.ItemDataRole.UserRole)
    client._open_selected_session(tree.item(1))
    qapp.processEvents()
    _click_row(client, tree, _row_of(navigation.project_lists[client.project], tree_id))
    qapp.processEvents()
    assert navigation.project_lists[client.project].currentItem() is not None

    # 再从「最近」里点开另一条：树里的旧高亮要收掉，只剩「最近」这一行。
    recent_id = next(recent.item(index).data(Qt.ItemDataRole.UserRole)
                     for index in range(recent.count())
                     if recent.item(index).data(Qt.ItemDataRole.UserRole) != tree_id)
    client._open_selected_session(recent.item(_row_of(recent, recent_id)))
    qapp.processEvents()
    _click_row(client, recent, _row_of(recent, recent_id))
    qapp.processEvents()

    current = recent.currentItem()
    assert current is not None and current.isSelected()
    assert current.data(Qt.ItemDataRole.UserRole) == recent_id
    tree = navigation.project_lists[client.project]
    assert tree.currentItem() is None and not tree.selectedItems()
    assert not client.project_buttons[client.project].property("projectActive")


def test_clicking_space_tree_row_moves_the_highlight_off_recent(client, qapp):
    """点空间树里的会话：只有那一行有底色，「最近」不再跟着点亮。"""
    tree, recent = _seed_project_sessions(client)
    navigation = client.sidebar_navigation

    recent_id = recent.item(1).data(Qt.ItemDataRole.UserRole)
    client._open_selected_session(recent.item(_row_of(recent, recent_id)))
    qapp.processEvents()
    _click_row(client, recent, _row_of(recent, recent_id))
    qapp.processEvents()
    assert recent.currentItem() is not None

    tree = navigation.project_lists[client.project]
    tree_id = next(tree.item(index).data(Qt.ItemDataRole.UserRole)
                   for index in range(tree.count())
                   if tree.item(index).data(Qt.ItemDataRole.UserRole) != recent_id)
    client._open_selected_session(tree.item(_row_of(tree, tree_id)))
    qapp.processEvents()
    _click_row(client, tree, _row_of(tree, tree_id))
    qapp.processEvents()

    tree = navigation.project_lists[client.project]
    current = tree.currentItem()
    assert current is not None and current.isSelected()
    assert current.data(Qt.ItemDataRole.UserRole) == tree_id
    assert client.recent_box.currentItem() is None and not client.recent_box.selectedItems()


def test_opening_project_conversation_keeps_its_list_and_buttons(client, qapp):
    navigation = client.sidebar_navigation
    listing = navigation.project_lists[client.project]
    button = client.project_buttons[client.project]
    target = listing.item(2)
    identity = target.data(Qt.ItemDataRole.UserRole)

    client._open_selected_session(target)
    qapp.processEvents()

    assert navigation.project_lists[client.project] is listing
    assert client.project_buttons[client.project] is button
    assert client.session_id == identity
    # 打开会话也要让侧栏看得出"正在看哪条"——哪怕这次打开不是点击来的。
    # 仍然只亮一处，且不能亮在不上屏的 `sessions_box` 上。
    highlighted = [item for item in navigation.session_listings()
                   if item is not None and item.currentItem() is not None]
    assert len(highlighted) == 1 and highlighted[0] is not client.sessions_box
    current = highlighted[0].currentItem()
    assert current.isSelected() and current.data(Qt.ItemDataRole.UserRole) == identity
    assert identity in {listing.item(i).data(Qt.ItemDataRole.UserRole) for i in range(listing.count())}


def test_opening_a_session_outside_the_sidebar_marks_its_row(client, qapp):
    """`/resume`、启动恢复这类不经过点击的打开，侧栏也要亮出那条会话。"""
    tree, recent = _seed_project_sessions(client)
    navigation = client.sidebar_navigation
    target = recent.item(3)
    identity = target.data(Qt.ItemDataRole.UserRole)
    project = client._session_project(target)

    client.conversation_view._request_session_open(
        project, identity, title=target.text(), from_sidebar=False, announce=False)
    qapp.processEvents()

    assert client.session_id == identity
    highlighted = [listing for listing in navigation.session_listings()
                   if listing is not None and listing.currentItem() is not None]
    assert len(highlighted) == 1 and highlighted[0] is not client.sessions_box
    assert highlighted[0].currentItem().data(Qt.ItemDataRole.UserRole) == identity
    # 顺序可能因为这次访问而变，高亮要跟着行走。
    listing = highlighted[0]
    assert listing.currentItem() is listing.item(_row_of(listing, identity))


def test_click_keeps_the_highlight_on_the_list_that_was_clicked(client, qapp):
    """刷新（行会重排）之后，高亮仍留在用户点的那个列表里，不会跳去别处。"""
    tree, recent = _seed_project_sessions(client)
    navigation = client.sidebar_navigation
    identity = _click_row(client, recent, 2)
    qapp.processEvents()
    for _ in range(2):
        client._refresh_sessions()
        qapp.processEvents()

    assert recent.currentItem() is not None
    assert recent.currentItem().data(Qt.ItemDataRole.UserRole) == identity
    tree = navigation.project_lists[client.project]
    assert tree.currentItem() is None and not tree.selectedItems()


def test_repeated_refresh_keeps_rows_and_does_not_duplicate_click_signals(client, qapp):
    navigation = client.sidebar_navigation
    listing = navigation.project_lists[client.project]
    item = listing.item(1)
    spy = QSignalSpy(listing.itemClicked)
    for _ in range(3):
        client._refresh_sessions()
    qapp.processEvents()

    assert navigation.project_lists[client.project] is listing
    assert listing.item(1) is item
    QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton,
                     pos=listing.visualItemRect(item).center())
    deadline = monotonic() + 3
    while client.session_id != item.data(Qt.ItemDataRole.UserRole) and monotonic() < deadline:
        QTest.qWait(5)
    assert spy.count() == 1
    assert client.session_id == item.data(Qt.ItemDataRole.UserRole)


def _seed_default_workspace(client):
    general = client._general_project
    general.mkdir(parents=True, exist_ok=True)
    for index in range(11):
        conversation = Conversation()
        conversation.add_user(f"默认工作区的会话 {index}")
        save_session(str(general), f"general-{index:02}", conversation)
    client._settings.setValue(client._project_session_key(general), 'general-10')
    client._refresh_sessions()
    client.sidebar_navigation.select_project(general)
    # 选中不再自动展开空间树（展开只认点行本身）；这两个用例要量组内列表，
    # 播种后先显式把默认工作区撑开。
    if not client.project_buttons[general].property('expanded'):
        client.project_buttons[general].click()
        QTest.qWait(HeightDisclosure.DURATION + 40)
        QApplication.processEvents()
    return general


def test_default_workspace_uses_workspace_icon_and_refreshes_its_own_sessions(client, monkeypatch):
    def no_git_probe(*args):
        pytest.fail('默认工作区不需要在界面线程探测 Git 仓库')
    from codepulse import worktree_adapter
    monkeypatch.setattr(worktree_adapter, 'open_manager', no_git_probe)
    general = _seed_default_workspace(client)
    navigation = client.sidebar_navigation
    button = client.project_buttons[general]
    assert button.text() == '默认工作区' and button.count == 11
    assert client.project_tree_layout.itemAt(0).widget() is button
    assert button._icon_name() == 'project'
    assert client.project_registry.display_name(general) == '默认工作区'
    assert client.selected_project is None and client.session_id == 'general-10'
    assert client.worktree_manager is None
    listing = navigation.project_lists[general]
    assert listing.isVisible() and listing.count() == 5
    button.click()
    deadline = monotonic() + 1
    while listing.isVisible() and monotonic() < deadline:
        QTest.qWait(20)
    assert not listing.isVisible() and not button.property('expanded')
    button.click()
    assert listing.isVisible() and button.property('expanded')
    navigation.toggle_all(general)
    assert navigation.project_lists[general].count() == 11
    rename_session(general, 'general-09', '更新后的默认会话')
    client._refresh_sessions()
    QTest.qWait(HeightDisclosure.DURATION + 80)
    deadline = monotonic() + 1
    while navigation._project_refresh_timer.isActive() and monotonic() < deadline:
        QTest.qWait(20)
    assert any(navigation.project_lists[general].item(i).text() == '更新后的默认会话'
               for i in range(navigation.project_lists[general].count()))
    # 默认工作区恒在用户空间之前：空间列表已平铺（工作区右键不再有置顶/分区），
    # 这个先后只由内置工作区的身份决定，跟任何可切换的状态无关。
    client._refresh_sessions()
    assert client.project_tree_layout.itemAt(0).widget() is client.project_buttons[general]


def test_default_workspace_toggle_reuses_widgets_without_disk_or_whole_tree_refresh(client, monkeypatch, record_property):
    general = _seed_default_workspace(client)
    navigation = client.sidebar_navigation
    button = client.project_buttons[general]
    listing = navigation.project_lists[general]
    item = listing.item(0)
    other = next(row for project, row in client.project_buttons.items() if project != general)

    def forbidden(*args, **kwargs):
        pytest.fail('展开/收起工作区不得重扫会话、重建其他分组或同步写设置')

    samples = []
    with monkeypatch.context() as guard:
        guard.setattr(navigation, '_rebuild_projects', forbidden)
        guard.setattr(client, '_iter_recent_sessions', forbidden)
        guard.setattr(client._settings, 'sync', forbidden)
        guard.setattr(client.file_workspace, 'sync_context', forbidden)
        for _ in range(20):
            started = monotonic()
            button.click()
            samples.append(monotonic()-started)
        assert navigation.project_lists[general] is listing and listing.item(0) is item
        assert other in client.project_buttons.values()
        assert button.property('expanded') and listing.isVisible()
        record_property('default_workspace_toggle_max_ms', round(max(samples)*1000, 2))
        assert max(samples) < .1
        # An unchanged sidebar refresh must also retain the same cached groups.
        navigation.refresh_projects()
        assert navigation.project_lists[general] is listing


def test_switching_selection_does_not_reset_project_scroll(client, qapp):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)
    navigation.refresh_projects()
    qapp.processEvents()
    bar = client.navigation_scroll.verticalScrollBar()
    assert bar.maximum() > 80
    bar.setValue(80)
    listing = navigation.project_lists[client.project]
    target = listing.item(12)
    client._open_selected_session(target)
    qapp.processEvents()

    assert navigation.project_lists[client.project] is listing
    assert bar.value() == 80


def test_recent_keeps_all_sessions_and_can_open_older_than_a_hundred(client, qapp):
    for index in range(106):
        conversation = Conversation()
        conversation.add_user(f'历史问题 {index}')
        conversation.add_assistant(f'历史回答 {index}')
        save_session(str(client.project), f'older-{index:03}', conversation, title=f'历史对话 {index}')
    entries = client._iter_recent_sessions()
    assert len(entries) > 100
    oldest, project = entries[-1]
    client._refresh_sessions()
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp.processEvents()
    recent = client.recent_box
    # 默认折叠：只列前 RECENT_VISIBLE 条，余下的收进「查看更多 (N)」。
    assert recent.count() == navigation.SidebarNavigation.RECENT_VISIBLE
    more = client.recent_more
    assert more.isVisible()
    assert more.text() == f'查看更多 ({len(entries) - navigation.SidebarNavigation.RECENT_VISIBLE})'
    assert client.recent_heading.text() == f'最近 ({len(entries)})'
    # 点「查看更多」展开全部：老会话仍全部可达、可打开、可置顶。
    QTest.mouseClick(more, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert recent.count() == len(entries)
    assert more.text() == '收起'
    assert {(client._session_project(recent.item(row)), recent.item(row).data(Qt.ItemDataRole.UserRole))
            for row in range(recent.count())} == {(project, session.session_id) for session, project in entries}

    # The shared sidebar can reach the last full-height row.
    bar = client.navigation_scroll.verticalScrollBar()
    bar.setValue(bar.maximum())
    qapp.processEvents()
    item = recent.item(recent.count() - 1)
    position = recent.viewport().mapTo(client.navigation_scroll.viewport(), recent.visualItemRect(item).center())
    assert client.navigation_scroll.viewport().rect().contains(position)
    _click_row(client, recent, recent.count() - 1)
    qapp.processEvents()
    assert client.project == project and client.session_id == oldest.session_id
    assert recent.currentItem().data(Qt.ItemDataRole.UserRole) == oldest.session_id
    assert oldest.session_id in {recent.item(row).data(Qt.ItemDataRole.UserRole) for row in range(recent.count())}
    assert recent.count() == len(entries)

    # Pinning a formerly truncated record must put it at the front.
    client.sidebar_navigation.toggle_pin(oldest.session_id, project)
    assert recent.item(0).data(Qt.ItemDataRole.UserRole) == oldest.session_id
    assert recent.item(0).data(navigation.PINNED_ROLE)

    # 「收起」折回：回到截断显示，最近一条仍在列表顶端。
    QTest.mouseClick(more, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    assert recent.count() == navigation.SidebarNavigation.RECENT_VISIBLE
    assert more.text().startswith('查看更多')


@pytest.mark.parametrize('appearance', ['light', 'dark'])
@pytest.mark.parametrize('height', [720, 900])
def test_sidebar_scroll_stops_above_account_footer(client, qapp, appearance, height):
    """视口与滚动条止于账号栏上缘，不再伸到底部栏的背后。"""
    client.apply_theme(appearance)
    client.resize(1200, height)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    sidebar = client.navigation_sidebar
    viewport = client.navigation_scroll.viewport()
    footer = sidebar.account_footer
    assert footer is not None
    footer_top = footer.mapTo(sidebar, QPoint()).y()
    assert footer_top + footer.height() == sidebar.height()
    bar = client.navigation_scroll.verticalScrollBar()
    assert bar.maximum() > 0
    for position in (0, 17, bar.maximum()):
        bar.setValue(position)
        qapp.processEvents()
        assert viewport.mapTo(sidebar, QPoint(0, viewport.height())).y() == footer_top
        assert bar.mapTo(sidebar, QPoint(0, bar.height())).y() == footer_top
        assert footer.mapTo(sidebar, QPoint()).y() == footer_top
        from codepulse.desktop.shell.desktop_aether import FOOTER_BOTTOM_PAD, FOOTER_TOP_PAD
        btn = client.sidebar_navigation.settings_destination
        btn_y = btn.mapTo(sidebar, QPoint()).y()
        assert btn_y - footer_top == FOOTER_TOP_PAD
        assert sidebar.height() - btn_y - btn.height() == FOOTER_BOTTOM_PAD


@pytest.mark.parametrize('appearance', ['light', 'dark'])
def test_sidebar_bottom_fade_dissolves_list_without_divider_line(client, qapp, appearance):
    """去掉账号栏顶缘硬分隔线，改由滚动视口底端渐变淡出。"""
    from codepulse.desktop.shell.desktop_aether import NavigationEdgeFade
    from codepulse.desktop.theme.desktop_typography import ui_px

    client.apply_theme(appearance)
    client.resize(1200, 720)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    sidebar = client.navigation_sidebar
    scroll = client.navigation_scroll
    viewport = scroll.viewport()
    bar = scroll.verticalScrollBar()
    fade = scroll._bottom_fade
    assert isinstance(fade, NavigationEdgeFade)
    assert fade.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert bar.maximum() > ui_px(NavigationEdgeFade.BAND)

    # 停在中部：底端渐隐带显形，贴住视口底缘，且不吞掉鼠标命中。
    bar.setValue(bar.maximum() // 2)
    qapp.processEvents()
    expected_band = min(ui_px(NavigationEdgeFade.BAND), viewport.height() // 3)
    assert fade.isVisible()
    assert fade.geometry() == QRect(0, viewport.height() - expected_band, viewport.width(), expected_band)
    assert viewport.childAt(fade.geometry().center()) is not fade

    # 验证渐隐带内背景纯平无横纹，且贴近底缘的列表墨迹亮度更接近侧栏底色。
    surface = theme.token_color('sidebar')
    image = viewport.grab().toImage()
    ratio = image.devicePixelRatio()
    bg_x = round(4 * ratio)
    y_start = round((viewport.height() - expected_band) * ratio)
    y_end = round(viewport.height() * ratio) - 1
    assert all(image.pixelColor(bg_x, y) == surface for y in range(y_start, y_end + 1))

    def max_contrast(y0: int, y1: int) -> int:
        best = 0
        for y in range(round(y0 * ratio), round(y1 * ratio)):
            for x in range(round(12 * ratio), round((viewport.width() - 12) * ratio)):
                pixel = image.pixelColor(x, y)
                best = max(best, abs(pixel.red() - surface.red())
                           + abs(pixel.green() - surface.green())
                           + abs(pixel.blue() - surface.blue()))
        return best

    unfade_top = max(0, viewport.height() - expected_band - 48)
    assert max_contrast(unfade_top, unfade_top + 40) > 80
    # 最底端 ~6px 已完全融入侧栏底色，无生硬截断。
    assert max_contrast(viewport.height() - 4, viewport.height()) <= 12

    # 账号栏顶缘不再出现 1px 分隔线。
    footer = sidebar.account_footer
    footer_img = footer.grab().toImage()
    right_x = round((footer.width() - 6) * footer_img.devicePixelRatio())
    assert footer_img.pixelColor(right_x, 0) == surface
    assert footer_img.pixelColor(right_x, 1) == surface

    # 滚到最底端或内容不溢出时，底端渐隐带自动隐藏，末行保持清晰。
    bar.setValue(bar.maximum())
    qapp.processEvents()
    assert not fade.isVisible()

    client.projects_heading.setChecked(False)
    client.recent_heading.setChecked(False)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp.processEvents()
    assert bar.maximum() == 0 and not fade.isVisible()


@pytest.mark.parametrize('active_default', [True, False])
def test_overflow_spaces_keep_one_default_workspace_and_the_active_user_space(client, qapp, active_default):
    from codepulse.desktop.shell.desktop_aether import ProjectRow

    general = _seed_default_workspace(client)
    for index in range(13):
        project = client.project.parent / f'overflow-space-{index}'
        project.mkdir(exist_ok=True)
        client.project_registry.add(project)
    registered = client.project_registry.ordered_projects()
    assert len(registered) == 14 and general not in registered
    if not active_default:
        client._set_project(registered[-1], opened=True)
    client._refresh_sessions()
    client.projects_heading.setChecked(True)

    def settled_rows(expanded):
        QTest.qWait(HeightDisclosure.DURATION + 80)
        qapp.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        rows = [client.project_tree_layout.itemAt(index).widget()
                for index in range(client.project_tree_layout.count())]
        rows = [row for row in rows if isinstance(row, ProjectRow)]
        defaults = [row for row in rows if row.project == general]
        assert len(defaults) == 1
        assert rows[0] is defaults[0] and defaults[0]._icon_name() == 'project'
        assert defaults[0].count == 11
        paths = [str(row.project) for row in rows[1:]]
        assert len(paths) == (14 if expanded else 5)
        assert len(set(paths)) == len(paths) and set(paths) <= {str(path) for path in registered}
        if not active_default:
            assert str(client.project) in paths
        assert client.projects_heading.text() == '空间 (14)'
        more = client.navigation_sidebar.findChild(QPushButton, 'spacesMoreRow')
        assert more.text() == ('收起' if expanded else '查看更多 (9)')
        return more

    more = settled_rows(False)
    QTest.mouseClick(more, Qt.MouseButton.LeftButton)
    more = settled_rows(True)
    QTest.mouseClick(more, Qt.MouseButton.LeftButton)
    settled_rows(False)


def test_spaces_collapse_into_view_more_after_five(client, qapp, monkeypatch):
    """空间超过 5 个时折进「查看更多 (N)」；当前空间排在折断线外也保持可见。

    参考界面把超量的空间收成一行「查看更多」，标题计数仍是总数；展开后
    变「收起」，再点折回。用户正在用的空间不能被折掉——高亮和它下面的
    会话子列表都要留在屏上。
    """
    client.resize(1200, 900)
    client.projects_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    counter = iter(range(100))
    root = client.project.parent

    def fake_dialog(*args, **kwargs):
        path = root / f"extra-{next(counter)}"
        path.mkdir(exist_ok=True)
        return str(path)

    monkeypatch.setattr(desktop_glass.QFileDialog, "getExistingDirectory", fake_dialog)
    for _ in range(5):
        client.change_project()
    qapp.processEvents()
    nav = client.sidebar_navigation
    assert len(client.project_registry.ordered_projects()) == 6
    more = client.navigation_sidebar.findChild(QPushButton, 'spacesMoreRow')
    assert more is not None and more.isVisible()
    assert more.text() == "查看更多 (1)"
    assert client.project in client.project_buttons
    assert len(client.project_buttons) == nav.SPACES_VISIBLE
    assert client.projects_heading.text() == "空间 (6)"
    # 展开：全部空间列出，行变「收起」。（树重建会整行换新，旧行走
    # deleteLater——先冲刷延迟删除，findChild 才不会摸到还没销毁的旧行。）
    QTest.mouseClick(more, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(client.project_buttons) == 6
    more = client.navigation_sidebar.findChild(QPushButton, 'spacesMoreRow')
    assert more.text() == "收起"
    # 收起：回到折叠，当前空间仍在。
    QTest.mouseClick(more, Qt.MouseButton.LeftButton)
    qapp.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    more = client.navigation_sidebar.findChild(QPushButton, 'spacesMoreRow')
    assert len(client.project_buttons) == nav.SPACES_VISIBLE
    assert more.text().startswith("查看更多")
    assert client.project in client.project_buttons


def test_spaces_and_recent_share_edge_scrollbar_and_fixed_footer(client, qapp):
    client.resize(1200, 720)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    scroll = client.navigation_scroll
    bar = scroll.verticalScrollBar()
    sidebar = client.navigation_sidebar
    settings = client.sidebar_navigation.settings_destination
    assert bar.isVisible() and bar.maximum() > 80
    assert sidebar.width()-1-bar.mapTo(sidebar, bar.rect().topRight()).x() <= 2
    assert scroll.widget().isAncestorOf(client.spaces_heading_row)
    assert scroll.widget().isAncestorOf(client.recent_box)
    assert client.project_tree_scroll.verticalScrollBar().maximum() == 0
    assert client.recent_box.verticalScrollBar().maximum() == 0
    assert client.project_tree_scroll.widget().width() == client.project_tree_scroll.viewport().width()
    bar.setValue(0)
    spaces_y = client.spaces_heading_row.mapTo(sidebar, QPoint()).y()
    recent_y = client.recent_row.mapTo(sidebar, QPoint()).y()
    footer_y = settings.mapTo(sidebar, QPoint()).y()
    new_y = client.new_button.mapTo(sidebar, QPoint()).y()
    bar.setValue(80)
    qapp.processEvents()
    assert client.spaces_heading_row.mapTo(sidebar, QPoint()).y() == spaces_y-80
    assert client.recent_row.mapTo(sidebar, QPoint()).y() == recent_y-80
    assert settings.mapTo(sidebar, QPoint()).y() == footer_y
    assert client.new_button.mapTo(sidebar, QPoint()).y() == new_y
    # A wheel event over either nested list must reach the shared viewport.
    for listing in (client.sidebar_navigation.project_lists[client.project], client.recent_box):
        bar.setValue(0)
        viewport = listing.viewport()
        point = viewport.rect().center()
        event = QWheelEvent(QPointF(point), QPointF(viewport.mapToGlobal(point)),
                            QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        qapp.sendEvent(viewport, event)
        qapp.processEvents()
        assert bar.value() > 0


@pytest.mark.parametrize('appearance', ['light', 'dark'])
def test_sidebar_scrollbar_only_paints_while_hovered_without_shifting_content(client, qapp, appearance):
    client.apply_theme(appearance)
    client.resize(1200, 720)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    sidebar = client.navigation_sidebar
    scroll = client.navigation_scroll
    bar = scroll.verticalScrollBar()
    bar.setValue(0)
    assert bar.maximum() > 0
    viewport = scroll.viewport().geometry()

    def enter(widget):
        point = widget.rect().center()
        qapp.sendEvent(widget, QEnterEvent(QPointF(point), QPointF(point), QPointF(widget.mapToGlobal(point))))
        qapp.processEvents()

    def thumb_color():
        option = QStyleOptionSlider()
        bar.initStyleOption(option)
        thumb = bar.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, option,
                                          QStyle.SubControl.SC_ScrollBarSlider, bar)
        image = bar.grab().toImage()
        point = thumb.center()
        ratio = image.devicePixelRatio()
        return image.pixelColor(round(point.x()*ratio), round(point.y()*ratio))

    qapp.sendEvent(sidebar, QEvent(QEvent.Type.Leave))
    hidden = thumb_color()
    assert not bar.property('sidebarHovered')
    enter(sidebar)
    assert bar.property('sidebarHovered')
    shown = thumb_color()
    assert shown == theme.token_color('scrollbar') and shown != hidden
    if not theme.is_dark():
        assert shown.name() == '#cccccc'
    # Header, nested lists and the settings footer all belong to the sidebar.
    for child in [client.new_button, client.session_search, client.recent_box.viewport(), client.sidebar_navigation.settings_destination]:
        enter(child)
        qapp.sendEvent(child, QEvent(QEvent.Type.Leave))
        assert bar.property('sidebarHovered') and thumb_color() == shown
    bar.setValue(80)
    qapp.sendEvent(sidebar, QEvent(QEvent.Type.Leave))
    assert not bar.property('sidebarHovered')
    assert thumb_color() == hidden
    assert bar.value() == 80 and scroll.viewport().geometry() == viewport
    assert bar.isVisible()  # The reserved gutter prevents list reflow.


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_sidebar_edge_stays_flat_beside_opaque_scroll_gutter(client, qapp, mode):
    """侧栏右缘不再画分割线，整条边就是侧栏底色本身。

    参考稿（2026-11-01）里侧栏是 `#f2f2f2` 直接接到白色画布，没有 1px 描边；
    用户原话是「左侧面板的线条太明显了」。这条测试守住两件事：边缘不再出现
    `sidebar_border`，以及那块不透明的滚动条留白没有把边缘涂成别的颜色。
    底部悬浮账号栏（含投影带）是浮在列表上的另一层纸，压过右缘下段属于
    预期，所以纯底色只检查栏顶以上的边缘。
    """
    original = theme.current()
    try:
        client.apply_theme(mode)
        client.resize(1200, 800)
        qapp.processEvents()
        sidebar = client.navigation_sidebar
        scroll = client.navigation_scroll
        bar = scroll.verticalScrollBar()
        # Sample every physical pixel along the edge, including the opaque
        # viewport and gutter, both before and after scrolling and hovering.
        for position, hovered in ((0, False), (bar.maximum(), True), (0, False)):
            bar.setValue(position)
            sidebar._set_scrollbar_hover(hovered)
            qapp.processEvents()
            image = sidebar.grab().toImage()
            edge = image.width() - 1
            surface = theme.token_color('sidebar')
            divider = theme.token_color('sidebar_border')
            ratio = image.height() / sidebar.height()
            footer_top = (
                round(sidebar.account_footer.mapTo(sidebar, QPoint()).y() * ratio)
                if sidebar.account_footer is not None else image.height()
            )
            off = [y for y in range(1, footer_top - 1)
                   if image.pixelColor(edge, y) != surface]
            assert not off, f'{mode}: 侧栏右缘不是纯底色，物理行 {off[:8]}'
            assert surface != divider
    finally:
        client.apply_theme(original)


def test_recent_heading_follows_space_contents_when_groups_toggle(client, qapp):
    client.resize(1200, 1100)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(False)
    nav = client.sidebar_navigation
    # 这条测试量的是「最近」区随空间树展开/收起的位移：先把查看更多展开，
    # 让 recent 行数与档案总数一致（否则折叠行数会跟着位移量一起变）。
    if not nav.recent_show_all:
        nav.recent_show_all = True
        client.recent_box.recent_signature = None
        client._refresh_sessions()
    for project in tuple(nav.expanded):
        if project in client.project_buttons:
            client.project_buttons[project].click()

    def check_gap():
        QTest.qWait(HeightDisclosure.DURATION + 40)
        qapp.processEvents()
        qapp.processEvents()
        tree = client.project_tree_scroll
        clip = client.spaces_clip
        assert tree.height() == tree.widget().minimumHeight()
        assert 0 <= client.recent_row.y() - (clip.y() + clip.height()) <= 8
        return client.recent_row.y()

    collapsed_y = check_gap()
    client.project_buttons[client.project].click()
    assert check_gap() > collapsed_y
    client.project_buttons[client.project].click()
    assert check_gap() == collapsed_y
    client._refresh_sessions()
    assert check_gap() == collapsed_y
    client.resize(1200, 850)
    assert check_gap() == collapsed_y


@pytest.mark.parametrize('height', [720, 900, 1100])
def test_expanding_recent_keeps_project_tree_and_heading_in_place(client, qapp, height):
    client.resize(1200, height)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(False)
    # 断言里比对 recent 行数与档案总数：先展开「查看更多」，让两者一致。
    nav = client.sidebar_navigation
    if not nav.recent_show_all:
        nav.recent_show_all = True
        client.recent_box.recent_signature = None
        client._refresh_sessions()
    for _ in range(5):
        qapp.processEvents()
    tree = client.project_tree_scroll
    before = tree.geometry()
    heading_y = client.recent_row.y()
    settings = client.sidebar_navigation.settings_destination
    settings_geometry = settings.geometry()
    bar = client.navigation_scroll.verticalScrollBar()
    position = bar.value()
    for _ in range(2):
        client.recent_heading.setChecked(True)
        QTest.qWait(HeightDisclosure.DURATION + 40)
        for _ in range(5):
            qapp.processEvents()
        assert tree.geometry().topLeft() == before.topLeft() and tree.height() == before.height()
        assert client.recent_row.y() == heading_y
        assert bar.value() == position
        recent = client.recent_box
        assert recent.isVisible() and recent.count() == len(client._iter_recent_sessions())
        assert settings.geometry() == settings_geometry
        chip_row = settings.parentWidget()
        margins = chip_row.layout().contentsMargins()
        # The compact gear settings button stays right-aligned in the account/settings footer bar.
        assert settings.width() > 0 and settings.x() >= margins.left()
        assert settings.x() + settings.width() == chip_row.width() - margins.right()
        assert recent.height() == recent.maximumHeight()
        assert recent.verticalScrollBar().maximum() == 0
        client.navigation_scroll.ensureWidgetVisible(recent)
        qapp.processEvents()
        assert recent.viewport().rect().intersects(recent.visualItemRect(recent.item(recent.count() - 1)))
        bar.setValue(position)
        client.recent_heading.setChecked(False)
        QTest.qWait(HeightDisclosure.DURATION + 40)
        for _ in range(5):
            qapp.processEvents()
        assert tree.geometry().topLeft() == before.topLeft() and tree.height() == before.height()
        assert client.recent_row.y() == heading_y


@pytest.mark.parametrize('section', ['spaces', 'recent', 'project'])
def test_sidebar_disclosures_animate_reverse_and_keep_rows_separate(client, qapp, section):
    client.resize(1200, 900)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    nav = client.sidebar_navigation
    if section == 'spaces':
        toggle, body, reveal = client.projects_heading, client.spaces_clip, client.spaces_reveal
    elif section == 'recent':
        toggle, body, reveal = client.recent_heading, client.recent_box, client.recent_reveal
    else:
        expand_default_workspace(client, qapp)
        toggle = client.project_buttons[client.project]
        body = nav.project_groups[client.project]
        reveal = body.reveal
    full_height = body.height()
    settings = nav.settings_destination.geometry()
    tree_geometry = client.project_tree_scroll.geometry()
    toggle.click()
    # Drive the animation clock directly: loaded CI hosts can miss all timer
    # frames during a wall-clock wait, which does not mean easing is absent.
    reveal.animation.setCurrentTime(100)
    if section in {'spaces', 'recent'}:
        toggle.chevron._animation.setCurrentTime(75)
    qapp.processEvents()
    assert reveal.animation.state() == reveal.animation.State.Running
    assert 0 < body.height() < full_height
    assert body.isVisible()
    if section in {'spaces', 'recent'}:
        assert 0 < toggle.chevron.angle < 180
    partial_height = body.height()
    partial_limit = body.maximumHeight()
    clock = reveal.animation.currentTime()
    toggle.click()
    assert body.maximumHeight() == partial_limit
    assert reveal.animation.currentTime() == clock
    qapp.processEvents()
    assert body.height() >= partial_height
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.isVisible() and body.height() == full_height
    assert nav.settings_destination.geometry() == settings
    if section == 'recent':
        assert client.project_tree_scroll.geometry().topLeft() == tree_geometry.topLeft()
        assert client.project_tree_scroll.height() == tree_geometry.height()
    toggle.click()
    for _ in range(HeightDisclosure.DURATION // 25 + 3):
        QTest.qWait(25)
        rows = [client.project_tree_layout.itemAt(index).widget()
                for index in range(client.project_tree_layout.count())]
        rows = [row for row in rows if row is not None and not row.isHidden()]
        assert all(first.geometry().bottom() < second.y() for first, second in zip(rows, rows[1:]))
        if section == 'project' and body.isVisible():
            listing = nav.project_lists[client.project]
            assert listing.y() == 0
    assert body.isHidden()
    assert reveal.animation.state() == reveal.animation.State.Stopped
    client._refresh_sessions()
    assert body.isHidden()
    # Reverse again before the first animation frame has advanced.
    toggle.click()
    toggle.click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.isHidden()
    if section in {'spaces', 'recent'}:
        assert toggle.chevron.angle == 0


def test_spaces_disclosure_clips_without_resizing_the_project_tree(client, qapp):
    """The section animates its clipping box, not the nested project scroll area.

    Resizing ``ProjectTreeScroll`` on every tick made it recalculate its
    viewport and the whole tree layout, which is what made「空间」feel heavier
    than the flat「最近」list.
    """
    client.resize(1200, 900)
    client.projects_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    clip = client.spaces_clip
    tree = client.project_tree_scroll
    full = clip.extent
    assert full > 0
    assert clip.height() == full == tree.height()

    client.projects_heading.setChecked(False)
    client.spaces_reveal.animation.setCurrentTime(100)
    qapp.processEvents()
    assert client.spaces_reveal.animation.state() == client.spaces_reveal.animation.State.Running
    assert 0 < clip.height() < full
    # Only the clip moves; the nested scroll area keeps its full layout and the
    # tree content is not re-measured per animation tick.
    assert tree.height() == full
    assert tree.widget().minimumHeight() == full

    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert clip.isHidden()


@pytest.mark.parametrize('default_workspace', [False, True])
def test_show_all_conversations_animates_in_place_and_reverses(client, qapp, monkeypatch, default_workspace):
    project = _seed_default_workspace(client) if default_workspace else client.project
    expand_default_workspace(client, qapp)
    client.resize(1200, 1100)
    client.projects_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    nav = client.sidebar_navigation
    group = nav.project_groups[project]
    listing = nav.project_lists[project]
    body = group.session_body
    toggle = group.more_button
    first_items = [listing.item(index) for index in range(5)]
    other_rows = dict(client.project_buttons)
    small_height = body.height()
    row_height = navigation.ConversationDelegate.COMPACT_ROW_HEIGHT
    total = sum(owner == project for _, owner in nav.entries)
    full_height = total * row_height + 2

    def forbidden(*args, **kwargs):
        pytest.fail('展开全部／收起应复用会话列表，不得重建空间树或读取档案')

    monkeypatch.setattr(nav, '_rebuild_projects', forbidden)
    monkeypatch.setattr(client, '_iter_recent_sessions', forbidden)
    toggle.click()
    QTest.qWait(100)
    assert body.reveal.animation.state() == body.reveal.animation.State.Running
    assert small_height < body.height() < full_height
    assert toggle.text() == '收起' and toggle.isVisible()
    assert toggle.y() >= body.y() + body.height()
    assert group.height() >= toggle.y() + toggle.height()
    partial = body.height()
    partial_limit = body.maximumHeight()
    clock = body.reveal.animation.currentTime()
    toggle.click()
    assert body.maximumHeight() == partial_limit
    assert body.reveal.animation.currentTime() == clock
    qapp.processEvents()
    assert body.height() <= partial
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.height() == small_height and listing.count() == 5
    assert toggle.text() == '展开全部'

    toggle.click()
    nav.refresh_projects()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.height() == full_height and listing.count() == total
    assert group.height() >= toggle.y() + toggle.height()
    toggle.click()
    for _ in range(HeightDisclosure.DURATION // 25 + 3):
        QTest.qWait(25)
        assert listing.y() == 0
        assert toggle.y() >= body.y() + body.height()
        assert group.height() >= toggle.y() + toggle.height()
    assert body.height() == small_height and listing.count() == 5
    assert nav.project_groups[project] is group
    assert nav.project_lists[project] is listing
    assert [listing.item(index) for index in range(5)] == first_items
    assert client.project_buttons == other_rows
    toggle.click()
    toggle.click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert body.height() == small_height and listing.count() == 5


@pytest.mark.parametrize('section', ['spaces', 'project'])
def test_nested_collapses_do_not_restart_the_parent_animation(client, qapp, section):
    nav = client.sidebar_navigation
    if section == 'project':
        expand_default_workspace(client, qapp)
    nav.show_all.add(client.project)
    nav.refresh_projects()
    client.projects_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 100)
    group = nav.project_groups[client.project]
    group.more_button.click()
    toggle = client.projects_heading if section == 'spaces' else client.project_buttons[client.project]
    outer = client.spaces_reveal if section == 'spaces' else group.reveal
    toggle.click()
    outer.animation.setCurrentTime(120)
    states = QSignalSpy(outer.animation.stateChanged)
    for clock in (100, 150, 220, 300):
        group.session_body.reveal.animation.setCurrentTime(clock)
        assert outer.animation.currentTime() == 120
    assert states.count() == 0
    group.session_body.reveal.animation.setCurrentTime(HeightDisclosure.DURATION)
    outer.animation.setCurrentTime(HeightDisclosure.DURATION)
    assert outer.widget.isHidden()


def test_recent_disclosure_does_not_refresh_sessions_or_layout_the_chat(client, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('折叠最近列表不应扫描会话、同步设置或重排聊天区')

    monkeypatch.setattr(client, '_refresh_sessions', forbidden)
    monkeypatch.setattr(client, '_iter_recent_sessions', forbidden)
    monkeypatch.setattr(client, '_layout_stage', forbidden)
    monkeypatch.setattr(client._settings, 'sync', forbidden)
    client.recent_heading.click()
    client.recent_heading.click()


def test_first_space_expansion_uses_prepared_conversation_rows(client, qapp, monkeypatch):
    project = client.project / 'cold-space'
    project.mkdir()
    history = Conversation()
    history.add_user('另一个空间')
    save_session(str(project), 'cold-chat', history, title='首次展开的会话')
    client.project_registry.add(project)
    client._refresh_sessions()
    group = client.sidebar_navigation.project_groups[project]
    listing = client.sidebar_navigation.project_lists[project]
    item = listing.item(0)
    assert group.isHidden()

    def forbidden(*args, **kwargs):
        pytest.fail('开合应复用准备好的列表，不能重建、整理全部会话或解析项目路径')

    monkeypatch.setattr(client.sidebar_navigation, '_session_group', forbidden)
    with monkeypatch.context() as click_patch:
        click_patch.setattr(client.sidebar_navigation, '_projects_state', forbidden)
        click_patch.setattr(client.project_registry, 'ordered_projects', forbidden)
        client.project_buttons[project].click()
        QTest.qWait(HeightDisclosure.DURATION + 40)
        assert group.isVisible() and listing.item(0) is item
        client.project_buttons[project].click()
        QTest.qWait(HeightDisclosure.DURATION + 40)
        assert group.isHidden()
    # A routine refresh after disclosure must not invalidate the cached rows.
    client.sidebar_navigation.refresh_projects()
    assert client.sidebar_navigation.project_groups[project] is group


@pytest.mark.parametrize('appearance', ['light', 'dark'])
@pytest.mark.parametrize('section', ['spaces', 'recent', 'project'])
def test_navigation_animation_does_not_repaint_the_window_background(client, qapp, appearance, section):
    client.apply_theme(appearance)
    client.projects_heading.setChecked(True)
    client.recent_heading.setChecked(True)
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp.processEvents()
    scroll = client.navigation_scroll
    target = QRect(scroll.mapTo(client, QPoint()), scroll.size())

    class BackgroundPaints(QObject):
        def __init__(self):
            super().__init__()
            self.regions = []

        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint and event.region().intersects(target):
                self.regions.append(event.rect())
            return False

    trace = BackgroundPaints()
    client.installEventFilter(trace)
    if section == 'spaces':
        toggle, reveal = client.projects_heading, client.spaces_reveal
    elif section == 'recent':
        toggle, reveal = client.recent_heading, client.recent_reveal
    else:
        toggle = client.project_buttons[client.project]
        reveal = client.sidebar_navigation.project_groups[client.project].reveal
    try:
        toggle.click()
        reveal.animation.pause()
        for clock in range(0, HeightDisclosure.DURATION + 1, 20):
            reveal.animation.setCurrentTime(clock)
            qapp.processEvents()
        assert not trace.regions, f'局部开合不应重绘窗口底层：{trace.regions}'
        assert not client._light_timer.isActive()
    finally:
        client.removeEventFilter(trace)


def test_idle_navigation_does_not_restart_the_task_progress_timer(client, monkeypatch):
    updates = []
    monkeypatch.setattr(client.transcript, 'activity', lambda: SimpleNamespace(
        set_phase=lambda phase: updates.append(('phase', phase)), tick=lambda: updates.append(('tick',))))
    client.busy = True
    assert client._light_timer.isActive()
    client._refresh_light()
    # 定时器只推时钟：阶段文案由事件经 `_stage()` 落地，这里再回写一次就会把
    # 已经收口的段落重新点亮（插话切段时那两处「正在执行工具…」）。
    assert updates == [('tick',)]
    client.busy = False
    assert not client._light_timer.isActive()
    client._refresh_light()
    assert len(updates) == 1
    client._keep_animating()
    client.projects_heading.click()
    client.recent_heading.click()
    assert not client._light_timer.isActive()


def test_metadata_refresh_waits_for_the_disclosure_then_applies_latest_entries(client, qapp):
    nav = client.sidebar_navigation
    group = nav.project_groups[client.project]
    listing = nav.project_lists[client.project]
    client.project_buttons[client.project].click()
    group.reveal.animation.setCurrentTime(120)
    states = QSignalSpy(group.reveal.animation.stateChanged)
    session_id = listing.item(0).data(Qt.ItemDataRole.UserRole)
    for title in ('更新中的标题', '最终标题'):
        rename_session(client.project, session_id, title)
        client._refresh_sessions()
        assert nav.project_groups[client.project] is group
        assert group.reveal.animation.currentTime() == 120
    assert states.count() == 0
    group.reveal.animation.setCurrentTime(HeightDisclosure.DURATION)
    deadline = monotonic() + 1
    while nav._project_refresh_timer.isActive() and monotonic() < deadline:
        QTest.qWait(20)
    assert not nav._project_refresh_timer.isActive()
    client.project_buttons[client.project].click()
    listing = nav.project_lists[client.project]
    assert listing.item(0).text() == '最终标题'


def test_changed_project_rows_rebuild_atomically_and_keep_scroll(client, qapp):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)
    navigation.refresh_projects()
    qapp.processEvents()
    bar = client.navigation_scroll.verticalScrollBar()
    bar.setValue(80)
    listing = navigation.project_lists[client.project]
    item = listing.item(0)
    rename_session(client.project, item.data(Qt.ItemDataRole.UserRole), "新的标题")

    client._refresh_sessions()
    # Geometry and scroll position must be ready before the next paint.
    assert client.project_tree_scroll.updatesEnabled()
    assert bar.value() == 80
    assert navigation.project_lists[client.project] is listing
    assert navigation.project_lists[client.project].item(0).text() == "新的标题"
    qapp.processEvents()
    assert bar.value() == 80


def test_project_refresh_preserves_an_outer_update_lock(client):
    navigation = client.sidebar_navigation
    client.setUpdatesEnabled(False)
    try:
        navigation.show_all.add(client.project)
        navigation.refresh_projects()
        assert not client.project_tree_scroll.updatesEnabled()
    finally:
        client.setUpdatesEnabled(True)
    assert client.project_tree_scroll.updatesEnabled()


def test_project_refresh_restores_updates_when_rebuilding_fails(client, monkeypatch):
    navigation = client.sidebar_navigation
    navigation.show_all.add(client.project)

    def fail(_):
        raise RuntimeError("模拟更新失败")

    monkeypatch.setattr(navigation, "_rebuild_projects", fail)
    with pytest.raises(RuntimeError, match="模拟更新失败"):
        navigation.refresh_projects()
    assert client.project_tree_scroll.updatesEnabled()


def test_recent_refresh_reuses_rows_and_preserves_scroll(client, qapp):
    listing = client.sessions_box
    listing.doItemsLayout()
    bar = listing.verticalScrollBar()
    assert bar.maximum() > 6
    bar.setValue(6)
    rows = [listing.item(index) for index in range(listing.count())]
    client._refresh_sessions()
    qapp.processEvents()
    assert [listing.item(index) for index in range(listing.count())] == rows
    assert all(listing.item(index) is item for index, item in enumerate(rows))
    assert bar.value() == 6


def test_opening_recent_chat_keeps_rows_in_place(client, qapp):
    """点开一条会话不再把它顶到最前：「最近」按轮次结束时间排，点击不动顺序。

    顺序没变时行对象也不重建——列表整体保持原样。
    """
    listing = client.sessions_box
    rows = {listing.item(index).data(Qt.ItemDataRole.UserRole): listing.item(index)
            for index in range(listing.count())}
    target = listing.item(8)
    identity = target.data(Qt.ItemDataRole.UserRole)
    client._open_selected_session(target)
    qapp.processEvents()
    assert listing.item(8) is target
    assert client.session_id == identity
    assert all(listing.item(index) is rows[listing.item(index).data(Qt.ItemDataRole.UserRole)]
               for index in range(listing.count()))


def test_clicking_current_chat_keeps_history_rows_and_its_list(client, qapp):
    """反复点开当前会话：历史行、列表归属都不动，行也停在原来的位置。"""
    listing = client.sessions_box
    target = listing.item(2)
    identity = target.data(Qt.ItemDataRole.UserRole)
    client._open_selected_session(target)
    qapp.processEvents()
    history = list(client.transcript.messages)
    projects = dict(client.sidebar_navigation.project_lists)
    for _ in range(4):
        client._open_selected_session(target)
        qapp.processEvents()
        assert listing.item(2) is target
        assert client.session_id == identity
        assert client.transcript.messages == history
        assert client.sidebar_navigation.project_lists == projects



# ── 会话行的悬停信息卡 ────────────────────────────────────────
#
# 这三条守的是用户提的那句"不要随内容滚动或布局变化而移动"。卡片的坐标由会话行的
# 矩形算出来，一旦列表滚动、内容刷新、或者指针离开，锚点就失效了——卡片必须收起来，
# 而不是留在原地（旧的原生提示会跟着飘，还会盖住下面那条记录）。


def _row_anchor(client, listing, index):
    """第 index 行在**窗口坐标**里的矩形——跟 `SessionList` 报给卡片的是同一个。"""
    item = listing.item(index)
    row = listing.visualItemRect(item)
    return item, QRect(listing.viewport().mapTo(client, row.topLeft()), row.size())


def test_hovering_a_session_row_puts_the_card_on_the_right(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()

    card = navigation.hover_card
    assert card.isVisible()
    # 图五的版式：卡面贴在行的右侧（缝 = CARD_GAP，与 tooltip 同源），不压住
    # 这一行、也不盖住下一行。窗口坐标含透明投影环，卡面 = 窗口左缘缩一圈。
    from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN
    assert card.x() + POPUP_MARGIN == anchor.left() + anchor.width() + CARD_GAP
    assert card.y() == anchor.top()
    assert card.x() + POPUP_MARGIN > anchor.right()
    # 内容来自这一行，且是**短名**而不是完整项目路径
    assert card.title.text() == item.text()
    assert card.project.accessibleName() == client.project.name
    assert client.project.name.startswith(card.project.text().removesuffix("…"))
    assert "\\" not in card.project.text() and "/" not in card.project.text()
    assert card.meta.isVisible()
    assert card.time.isVisible()
    assert not hasattr(card, "preview")


def test_clicking_the_hover_card_opens_and_follows_the_session(client, qapp, monkeypatch):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)
    session_id = item.data(Qt.ItemDataRole.UserRole)
    if session_id == client.session_id:
        item, anchor = _row_anchor(client, listing, 2)
        session_id = item.data(Qt.ItemDataRole.UserRole)
    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()

    opened = {}
    def fake_open(project, target, **kwargs):
        opened.update(project=project, session_id=target, kwargs=kwargs)
        callback = kwargs.get("on_opened")
        if callback is not None:
            callback()
        return True
    monkeypatch.setattr(client.conversation_view, "_request_session_open", fake_open)

    navigation.hover_card.activated.emit()
    qapp.processEvents()
    assert opened["session_id"] == session_id
    assert opened["project"] == client.project
    assert opened["kwargs"]["from_sidebar"] is True
    assert client.transcript.follow_bottom is True


def test_the_session_card_hides_when_the_pointer_leaves_the_list(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()

    listing.hoverCleared.emit()
    qapp.processEvents()
    assert not navigation.hover_card.isVisible()


def test_the_session_card_hides_when_the_list_scrolls(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    bar = listing.verticalScrollBar()
    assert bar.maximum() > bar.minimum(), "这个夹具得有足够多的会话才滚得动"
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()

    bar.setValue(bar.minimum() + 1)
    qapp.processEvents()
    assert not navigation.hover_card.isVisible(), "滚动后锚点已经挪了，卡片不能留在旧位置"


def test_the_session_card_hides_when_the_list_is_rebuilt(client, qapp):
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item, anchor = _row_anchor(client, listing, 1)

    listing.rowHovered.emit(item, anchor)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()

    client._refresh_sessions()
    qapp.processEvents()
    assert not navigation.hover_card.isVisible(), "行会被原地改写，卡片上的内容可能已经过期"


def test_a_mouse_move_over_a_row_raises_the_card_without_a_click(client, qapp):
    """端到端：走 `viewportEvent` 这条真路，而不是直接 emit 信号。"""
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item = listing.item(1)
    row = listing.visualItemRect(item)
    centre = row.center()
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(centre), QPointF(listing.viewport().mapToGlobal(centre)),
                        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(listing.viewport(), event)
    qapp.processEvents()

    assert navigation.hover_card.isVisible()
    assert navigation.hover_card.title.text() == item.text()


def test_reentering_the_same_row_after_leave_shows_the_hover_card_again(client, qapp):
    """离开会话列表后再移回同一条会话，悬停预览卡必须重新弹出。"""
    listing = client.sessions_box
    navigation = client.sidebar_navigation
    item = listing.item(1)
    row = listing.visualItemRect(item)
    centre = row.center()
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(centre),
        QPointF(listing.viewport().mapToGlobal(centre)),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )

    QApplication.sendEvent(listing.viewport(), move)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()

    QApplication.sendEvent(listing.viewport(), QEvent(QEvent.Type.Leave))
    qapp.processEvents()
    assert not navigation.hover_card.isVisible()

    QApplication.sendEvent(listing.viewport(), move)
    qapp.processEvents()
    assert navigation.hover_card.isVisible()
    assert navigation.hover_card.title.text() == item.text()


def test_session_hover_card_has_fixed_width_and_stays_clear_of_conversation(client, qapp):
    """侧栏会话悬浮卡保持固定宽度（短标题不缩窄），并留在左侧留白内不遮挡对话内容。"""
    from codepulse.desktop.shell.desktop_navigation import TIP_ROLE
    from codepulse.desktop.theme import desktop_typography as typography
    from codepulse.desktop.theme.desktop_popup import CARD_GUTTER_GAP, POPUP_MARGIN

    client.show()
    client._set_chat_mode(True)
    listing = client.recent_box
    navigation = client.sidebar_navigation
    assert listing.count() >= 2
    short_item = listing.item(0)
    long_item = listing.item(1)
    short_item.setData(TIP_ROLE, ("你知道一人之下吗？", 1_700_000_000.0, "默认工作区", ""))
    long_item.setData(
        TIP_ROLE,
        ("你是一位资深 HTML5 游戏开发工程师与视觉设计师。请帮我制作一款高完成度、具有视觉冲击力的飞机大战游戏",
         1_700_000_000.0, "飞机大战", ""),
    )

    previous_size = typography._ui_font_size
    try:
        for font_size in (14, 15, 16, 18):
            typography.set_ui_font_size(font_size)
            for win_w in (1440, 1536, 1680, 1707, 1920):
                client.resize(win_w, 900)
                client._layout_stage()
                qapp.processEvents()
                conv_left = client.transcript.viewport().mapTo(client, QPoint(0, 0)).x()

                _, short_anchor = _row_anchor(client, listing, 0)
                listing.rowHovered.emit(short_item, short_anchor)
                qapp.processEvents()
                card = navigation.hover_card
                assert card.isVisible()
                short_width = card.width()
                short_visual_right = card.x() + card.width() - POPUP_MARGIN
                assert short_visual_right <= conv_left - CARD_GUTTER_GAP

                _, long_anchor = _row_anchor(client, listing, 1)
                listing.rowHovered.emit(long_item, long_anchor)
                qapp.processEvents()
                assert card.isVisible()
                long_width = card.width()
                long_visual_right = card.x() + card.width() - POPUP_MARGIN
                assert long_width == short_width
                assert long_visual_right <= conv_left - CARD_GUTTER_GAP
                navigation._hide_session_card()
    finally:
        typography.set_ui_font_size(previous_size)


# ── 侧栏项目树：项目行 + 缩进在下面的会话 ──────────────────────
#
# 侧栏不再是平铺的「最近会话」清单：一行一个项目，点开展开该项目下的会话。
# 这几条守的是树的结构（会话确实挂在项目下面）、展开/收起，以及搜索只筛会话、
# 不会把项目行整块弄丢。


def test_sessions_are_nested_under_their_project_row(client, qapp):
    expand_default_workspace(client, qapp)
    navigation = client.sidebar_navigation
    layout = client.project_tree_layout
    row = client.project_buttons[client.project]
    listing = navigation.project_lists[client.project]
    container = navigation.project_groups[client.project]

    assert row.property("expanded") is True
    assert row.count == 24
    assert listing.count() == 5, "默认只展开最近 5 条，更多靠「展开全部」"
    assert layout.indexOf(row) >= 0
    assert layout.indexOf(container) == layout.indexOf(row) + 1, "会话没有紧跟在项目行下面"
    assert container.isAncestorOf(listing)
    # Only the title is indented. The task surface spans the same width as its
    # project, so its selection background has a complete left rounded edge.
    assert listing.mapTo(client.project_tree_scroll.widget(), QPoint()).x() == row.x()
    assert listing.width() == row.width()


def test_project_more_button_aligns_with_conversation_titles(client, qapp):
    from PySide6.QtGui import QRegion
    from codepulse.desktop.shell.desktop_aether import ProjectRow, SidebarMoreButton

    expand_default_workspace(client, qapp)
    navigation = client.sidebar_navigation
    row = client.project_buttons[client.project]
    listing = navigation.project_lists[client.project]
    container = navigation.project_groups[client.project]
    more = container.more_button
    assert isinstance(more, SidebarMoreButton)
    assert more.text() == "展开全部"
    assert more.mapTo(client.project_tree_scroll.widget(), QPoint()).x() == row.x()
    assert more.width() == row.width()
    assert more._text_left == ProjectRow.TEXT_LEFT

    def leftmost_ink_x(widget):
        image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        widget.render(image, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
        for x in range(image.width()):
            for y in range(image.height()):
                if image.pixelColor(x, y).alpha() > 20:
                    return x
        return None

    # 清掉选中/悬停底色，只量第一条会话标题与「展开全部」自身墨迹的左缘。
    navigation.clear_session_selections()
    qapp.processEvents()
    session_left = leftmost_ink_x(listing.viewport())
    more_left = leftmost_ink_x(more)
    assert session_left is not None and more_left is not None
    session_x = listing.viewport().mapTo(container, QPoint()).x() + session_left
    more_x = more.mapTo(container, QPoint()).x() + more_left
    assert abs(more_x - session_x) <= 1, f"more={more_x}, session={session_x}"


def test_clicking_the_current_project_row_collapses_and_reopens_it(client, qapp):
    expand_default_workspace(client, qapp)
    navigation = client.sidebar_navigation
    listing = navigation.project_lists[client.project]
    client.project_buttons[client.project].click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    deadline = monotonic() + 1.0
    while (client.project in navigation.expanded or listing.isVisible()) and monotonic() < deadline:
        QTest.qWait(20)
    qapp.processEvents()

    assert client.project not in navigation.expanded
    assert not listing.isVisible()
    assert client.project_buttons[client.project].property("expanded") is False

    client.project_buttons[client.project].click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    deadline = monotonic() + 1.0
    while (client.project not in navigation.expanded or not listing.isVisible()) and monotonic() < deadline:
        QTest.qWait(20)
    qapp.processEvents()

    assert client.project in navigation.expanded
    assert navigation.project_lists[client.project] is listing
    assert navigation.project_lists[client.project].count() == 5


@pytest.mark.parametrize('target_kind', ['default', 'peer', 'empty'])
@pytest.mark.parametrize('busy', [False, True])
def test_other_workspace_rows_only_disclose_sessions_and_keep_current_chat(client, qapp, monkeypatch, target_kind, busy):
    navigation = client.sidebar_navigation
    client._open_selected_session(navigation.project_lists[client.project].item(2))
    qapp.processEvents()
    original_project, session_id = client.project, client.session_id
    original_conversation, original_page = client.conversation, client.transcript
    original_rows = tuple(client.transcript.messages)
    original_text = client.transcript.toPlainText()
    client.input.setPlainText('当前会话尚未发送的草稿')
    if target_kind == 'default':
        target = client._general_project
    else:
        target = client.project / target_kind
        target.mkdir()
        client.project_registry.add(target)
    if target_kind != 'empty':
        history = Conversation()
        history.add_user('其他工作区的问题')
        history.add_assistant('其他工作区的回答')
        save_session(str(target), 'other-chat', history, title='其他会话')
    client._refresh_sessions()
    qapp.processEvents()
    row = client.project_buttons[target]
    assert not row.property('expanded')
    client.busy = busy

    def forbidden(*args, **kwargs):
        pytest.fail('展开/收起其他工作区不应切换项目、读取档案或改变当前会话')

    try:
        with monkeypatch.context() as guard:
            for name in ('_set_project', 'clear_project_selection', '_iter_recent_sessions', '_open_selected_session'):
                guard.setattr(client, name, forbidden)
            guard.setattr(navigation, 'new_chat', forbidden)
            guard.setattr(client._settings, 'sync', forbidden)
            guard.setattr(client.file_workspace, 'sync_context', forbidden)
            for expected in (True, False, True):
                QTest.mouseClick(row, Qt.MouseButton.LeftButton)
                QTest.qWait(HeightDisclosure.DURATION + 40)
                qapp.processEvents()
                assert row.property('expanded') is expected
                if target_kind != 'empty':
                    assert navigation.project_lists[target].isVisible() is expected
                assert client.project == original_project
                assert client.session_id == session_id
                assert client.conversation is original_conversation
                assert client.transcript is original_page
                assert tuple(client.transcript.messages) == original_rows
                assert client.transcript.toPlainText() == original_text
                assert client.input.toPlainText() == '当前会话尚未发送的草稿'
                # 空间行不再标"当前空间"：点别的空间行只会开合，不涂任何底色。
                assert all(not button.property('projectActive')
                           for button in client.project_buttons.values())
    finally:
        client.busy = False


def test_only_clicking_a_session_in_another_workspace_switches_context(client, qapp):
    navigation = client.sidebar_navigation
    original_project = client.project
    client._open_selected_session(navigation.project_lists[original_project].item(2))
    original_session = client.session_id
    client.input.setPlainText('原会话的草稿')
    other = client._general_project
    history = Conversation()
    history.add_user('默认工作区的会话内容')
    history.add_assistant('默认工作区的回答')
    save_session(str(other), 'explicit-target', history, title='目标会话')
    client._refresh_sessions()
    client.project_buttons[other].click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    assert client.project == original_project and client.session_id == original_session
    listing = navigation.project_lists[other]
    item = next(listing.item(index) for index in range(listing.count())
                if listing.item(index).data(Qt.ItemDataRole.UserRole) == 'explicit-target')
    QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton,
                     pos=listing.visualItemRect(item).center())
    deadline = monotonic() + 3
    while client.session_id != 'explicit-target' and monotonic() < deadline:
        QTest.qWait(5)
    assert client.project == other and client.session_id == 'explicit-target'
    assert '默认工作区的会话内容' in client.transcript.toPlainText()
    assert client.selected_project is None
    client.project_buttons[original_project].click()
    if original_project not in navigation.expanded:
        client.project_buttons[original_project].click()
    client._refresh_sessions()
    navigation.toggle_all(original_project)
    listing = navigation.project_lists[original_project]
    original = next(listing.item(index) for index in range(listing.count())
                    if listing.item(index).data(Qt.ItemDataRole.UserRole) == original_session)
    client._open_selected_session(original)
    qapp.processEvents()
    assert client.project == original_project and client.session_id == original_session
    assert client.input.toPlainText() == '原会话的草稿'


def test_sidebar_has_no_session_search_field(client, qapp):
    assert client.session_search.isVisible()
    assert not hasattr(client.sidebar_navigation, "header_search")
    assert client.project_tree_scroll.isVisible()
    assert not client.sidebar_navigation.empty.isVisible()


def test_the_space_heading_counts_spaces_not_conversations(client, qapp):
    """标题写「空间 (N)」：N 是空间数量，不是会话数。

    这里夹具里只有一个空间、24 条会话——标题必须写 (1) 而不是 (24)。
    """
    assert len(client.project_buttons) == 1
    # 折叠箭头由 SectionHeading 现画，不进文本；计数仍只写空间数量。
    assert client.projects_heading.text() == "空间 (1)"


def test_a_space_row_shows_an_open_or_closed_folder_instead_of_a_chevron(client, qapp):
    """开合状态由文件夹本身表达，左侧不再画折叠箭头。"""
    expand_default_workspace(client, qapp)
    row = client.project_buttons[client.project]

    assert not hasattr(row, "ARROW_LEFT"), "折叠箭头已按用户要求删除"
    assert row._icon_name() == "folder_open", "展开的空间用打开的文件夹"

    row.click()
    qapp.processEvents()
    assert client.project_buttons[client.project]._icon_name() == "folder_closed"


def test_space_row_actions_only_appear_on_mouse_hover(qapp):
    """行尾「+」「⋯」只在鼠标悬停时露出来，键盘焦点也不顶出来。"""
    from codepulse.desktop.shell.desktop_aether import ProjectRow

    row = ProjectRow('空间', 2)
    row.setProperty('menuAction', True)
    try:
        assert not row._shows_actions(), '静止的行不该画动作'
        row._keyboard_focus = True
        row.hasFocus = lambda: True
        assert not row._shows_actions(), 'Tab 停在行上不该把动作顶出来'
        row.underMouse = lambda: True
        assert row._shows_actions(), '悬停才露出动作'
        # 命中判定与悬停解耦：合成点击（测试、辅助输入）照样生效。
        assert row._hit_action(row._action_rects()['new'].center()) == 'new'
        assert row._hit_action(row._action_rects()['more'].center()) == 'more'
    finally:
        row.deleteLater()


def test_the_plus_on_a_space_row_starts_an_empty_task_without_toggling(client, qapp):
    """行尾不再是会话数：那一小块是「+」，点它落一张空白会话页。"""
    expand_default_workspace(client, qapp)
    navigation = client.sidebar_navigation
    client._open_selected_session(navigation.project_lists[client.project].item(2))
    qapp.processEvents()
    assert client.conversation.history, "先打开一条有内容的会话作为起点"
    project, expanded = client.project, client.project_buttons[client.project].property('expanded')

    row = client.project_buttons[client.project]
    QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=row._action_rects()["new"].center().toPoint())
    QTest.qWait(60)
    qapp.processEvents()

    assert client.project == project, "点「+」不该换空间"
    assert client.project_buttons[project].property('expanded') is expanded, "点「+」不该开合空间"
    assert not client.conversation.history, "「+」要的是没有对话的界面"


def test_the_plus_on_another_space_row_switches_project_and_lands_on_an_empty_page(client, qapp):
    """「+」落在别的空间上：切过去，但停空白页，不是那个空间上次的会话。

    用**用户空间**做目标：默认工作区行已按用户要求去掉「+」（它自己就是新会话
    的兜底去处），行内新建只剩用户空间这一路。
    """
    other = _peer_space(client, '另一个空间')
    history = Conversation()
    history.add_user('另一个空间的旧会话')
    history.add_assistant('旧回答')
    save_session(str(other), 'peer-chat', history, title='旧会话')
    client._refresh_sessions()
    qapp.processEvents()

    row = client.project_buttons[other]
    assert "new" in row._action_rects()
    QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=row._action_rects()["new"].center().toPoint())
    deadline = monotonic() + 3
    while client.project != other and monotonic() < deadline:
        QTest.qWait(5)
    qapp.processEvents()

    assert client.project == other
    # selected_project 是派生值（project == 默认工作区时为 None），切到用户空间
    # 后它就等于该空间——这里要的是"空间真的切过去了"。
    assert client.selected_project == other
    assert not client.conversation.history, "切空间后要停在空白页，而不是恢复旧会话"


def test_the_default_workspace_row_has_no_plus(client, qapp):
    """默认工作区行尾不画「+」：它自己就是新会话的去处，这一枚是重复入口。

    判定走 ``_action_rects()``（绘制与命中都读它），所以"不画"和"点不到"是
    同一件事，不会出现图标消失但仍有一块隐形热区。
    """
    general = client._general_project
    history = Conversation()
    history.add_user('默认工作区的旧会话')
    save_session(str(general), 'general-chat', history, title='旧会话')
    client._refresh_sessions()
    qapp.processEvents()

    row = client.project_buttons[general]
    assert row.text() == '默认工作区'
    assert row._action_rects() == {}, "默认工作区行尾不该有任何动作"
    row.underMouse = lambda: True
    assert not row._shows_actions(), "悬停也不该露出动作"
    assert row._hit_action(QPoint(row.width() - 16, row.height() // 2)) == ""


def _blank_archive(client, qapp):
    """在夹具空间里落一条没开始对话的「新任务」，返回 (session_id, 档案路径)。"""
    client.sidebar_navigation.new_chat()
    qapp.processEvents()
    session_id = client.session_id
    assert session_id and not client.conversation.history
    archive = session_store.get_session_file_path(str(client.project), session_id)
    assert archive.exists(), "「新任务」先落盘，侧栏才看得见、才改得了名"
    return session_id, archive


def _peer_space(client, name='另一个空间'):
    other = client.project / name
    other.mkdir()
    client.project_registry.add(other)
    return other


def test_a_blank_new_task_leaves_no_archive_when_switching_spaces(client, qapp):
    """一句话没说就换空间：这条空会话不该跟着进历史。"""
    _, archive = _blank_archive(client, qapp)
    other = _peer_space(client)

    client._set_project(other, opened=True)
    qapp.processEvents()

    assert client.project == other
    assert not archive.exists(), "没开始对话的新任务切走后不该留档案"


def test_a_blank_new_task_leaves_no_archive_when_closing(client, qapp):
    """一句话没说就退出：下次启动不该恢复出一条空会话。"""
    _, archive = _blank_archive(client, qapp)

    client.close()
    qapp.processEvents()

    assert not archive.exists(), "没开始对话的新任务退出后不该留档案"


def test_a_blank_new_task_is_dropped_when_opening_another_conversation(client, qapp):
    """同一个空间里从空会话跳到别的会话，空的那条也不该留下。"""
    blank, archive = _blank_archive(client, qapp)
    listing = client.sidebar_navigation.project_lists[client.project]
    # 列表按时间倒序，第 0 条就是刚建的空任务；要挑一条真有内容的。
    item = next(listing.item(index) for index in range(listing.count())
                if listing.item(index).data(Qt.ItemDataRole.UserRole) != blank)

    client._open_selected_session(item)
    deadline = monotonic() + 3
    while not client.conversation.history and monotonic() < deadline:
        QTest.qWait(5)
    qapp.processEvents()

    assert client.conversation.history
    assert not archive.exists(), "跳到别的会话后，之前那条空档案不该留下"


def test_a_started_conversation_survives_a_space_switch(client, qapp):
    """有内容的会话当然要留着——只清没开始对话的那种。"""
    listing = client.sidebar_navigation.project_lists[client.project]
    client._open_selected_session(listing.item(0))
    deadline = monotonic() + 3
    while not client.conversation.history and monotonic() < deadline:
        QTest.qWait(5)
    qapp.processEvents()
    archive = session_store.get_session_file_path(str(client.project), client.session_id)
    assert client.conversation.history and archive.exists()
    other = _peer_space(client)

    client._set_project(other, opened=True)
    qapp.processEvents()

    assert client.project == other
    assert archive.exists(), "有对话的会话不能被当成空任务删掉"


def test_a_renamed_blank_task_is_kept(client, qapp):
    """用户改过名的空会话是他有意留下的草稿，不删。"""
    _, archive = _blank_archive(client, qapp)
    client._set_chat_title('我的草稿')
    other = _peer_space(client)

    client._set_project(other, opened=True)
    qapp.processEvents()

    assert client.project == other
    assert archive.exists(), "改过名的空会话是有意保留的草稿"


def test_clicking_recent_row_does_not_unfold_the_space_tree(client, qapp):
    """点「最近」里别的空间的会话：只切会话，空间树里那个空间保持折叠。

    用户原话：「我点『最近』里的一条，上面的项目就自动打开了」。展开是项目行
    自己的手势（`_toggle_project`），在别的区点会话不该替用户做这个决定——
    树一撑开，下面整段内容就被推走了。
    """
    other = _peer_space(client)
    conversation = Conversation()
    conversation.add_user("另一个空间的问题")
    conversation.add_assistant("另一个空间的回答")
    save_session(str(other), "peer-chat", conversation, title="另一个空间的对话")
    client._refresh_sessions()
    qapp.processEvents()

    navigation = client.sidebar_navigation
    client.recent_heading.setChecked(True)
    qapp.processEvents()
    assert other not in navigation.expanded, "新加的空间默认是折叠的"

    recent = client.recent_box
    _click_row(client, recent, _row_of(recent, "peer-chat"))
    qapp.processEvents()

    assert client.project == other
    assert other not in navigation.expanded, "点「最近」里的会话不该把上面的空间展开"
    group = navigation.project_groups.get(other)
    assert group is None or not group.reveal.expanded


def test_selecting_project_does_not_unfold_it_in_sidebar(client, qapp):
    """通过空间胶囊或项目切换选中项目后，左侧空间树里的该项目保持折叠，不自动打开。"""
    other = _peer_space(client)
    conversation = Conversation()
    conversation.add_user("另一个空间的问题")
    save_session(str(other), "peer-chat-2", conversation, title="另一个空间的对话")
    client._refresh_sessions()
    qapp.processEvents()
    navigation = client.sidebar_navigation
    assert other not in navigation.expanded

    client._select_workspace(other)
    qapp.processEvents()

    assert client.project == other
    assert other not in navigation.expanded, "选中项目后左侧面板里的项目不应该自动展开"
    assert client.project_buttons[other].property("expanded") is False
    group = navigation.project_groups.get(other)
    assert group is None or not group.reveal.expanded

    # 在已选中状态下建新任务，同样不自动撑开左侧项目。
    navigation.new_chat()
    qapp.processEvents()
    assert other not in navigation.expanded
    assert client.project_buttons[other].property("expanded") is False

    # 用户显式点击左侧项目行本身时，仍可正常手动展开。
    client.project_buttons[other].click()
    QTest.qWait(HeightDisclosure.DURATION + 40)
    qapp.processEvents()
    assert other in navigation.expanded
    assert client.project_buttons[other].property("expanded") is True


def test_sidebar_and_workspace_picker_have_no_redundant_tooltips(client, qapp):
    """默认工作区与侧栏空间行、标题及导航按钮不挂多余原生 QToolTip。"""
    general = _seed_default_workspace(client)
    other = _peer_space(client)
    for index in range(6):
        project = client.project.parent / f'tip-space-{index}'
        project.mkdir(exist_ok=True)
        client.project_registry.add(project)
    conversation = Conversation()
    conversation.add_user("占位消息")
    save_session(str(other), "tip-chat", conversation, title="占位会话")
    client._refresh_sessions()
    # 侧栏重建被合并到 16ms 定时器上，等它落位再取按钮。
    deadline = monotonic() + 2
    while client.sidebar_navigation._project_refresh_timer.isActive() and monotonic() < deadline:
        QTest.qWait(10)
    qapp.processEvents()

    assert client.project_buttons[general].toolTip() == ""
    assert client.project_buttons[other].toolTip() == ""
    assert client.projects_heading.toolTip() == ""
    assert client.recent_heading.toolTip() == ""
    assert client.schedules_button.toolTip() != ""
    assert client.plugins_button.toolTip() != ""
    assert client.workspace_picker.toolTip() == ""

    spaces_more = client.navigation_sidebar.findChild(QPushButton, 'spacesMoreRow')
    assert spaces_more is not None and spaces_more.toolTip() == ""
    group = client.sidebar_navigation.project_groups.get(general)
    assert group is not None and group.more_button is not None
    assert group.more_button.toolTip() == ""


def test_project_list_row_syncs_fresh_timestamp_without_order_change(client, qapp, monkeypatch):
    """同一会话顺序与标题未变时，项目子列表行尾时间仍随 updated_at 原地刷新（不会停在「4天前」）。"""
    from time import time as now_epoch

    expand_default_workspace(client, qapp)
    nav = client.sidebar_navigation
    listing = nav.project_lists[client.project]
    top_item = listing.item(0)
    sid = top_item.data(Qt.ItemDataRole.UserRole)
    assert top_item.data(navigation.TIP_ROLE)[1] > 0

    four_days_ago = now_epoch() - 4 * 86400
    fresh_now = now_epoch()

    def _entry(ts: float):
        return (
            SimpleNamespace(session_id=sid, title=top_item.text(), updated_at=ts, message_count=4, preview=""),
            client.project,
        )

    monkeypatch.setattr(client, "_iter_recent_sessions", lambda: [_entry(four_days_ago)])
    client._refresh_sessions()
    listing = nav.project_lists[client.project]
    assert navigation.ConversationDelegate.stamp_text(listing.item(0).data(navigation.TIP_ROLE)[1]) == "4天前"

    monkeypatch.setattr(client, "_iter_recent_sessions", lambda: [_entry(fresh_now)])
    client._refresh_sessions()
    assert nav.project_lists[client.project] is listing
    assert navigation.ConversationDelegate.stamp_text(listing.item(0).data(navigation.TIP_ROLE)[1]) == "刚刚"


def test_project_list_and_recent_rows_disable_running_spinner(client, qapp, monkeypatch):
    """空间子列表和「最近」列表均不显示行尾加载环。"""
    from pathlib import Path

    expand_default_workspace(client, qapp)
    nav = client.sidebar_navigation
    listing = nav.project_lists[client.project]
    assert not listing.property("runningIndicator")
    item = listing.item(0)
    sid = item.data(Qt.ItemDataRole.UserRole)

    recent_item = navigation.SidebarNavigation._session_row(client.recent_box, client.project, sid)
    assert recent_item is not None
    assert not client.recent_box.property("runningIndicator")

    running = True

    class _FakeRuns:
        @staticmethod
        def find(project, target_sid):
            if running and Path(project) == client.project and target_sid == sid:
                return SimpleNamespace(running=True)
            return None

    with monkeypatch.context() as mp:
        mp.setattr(client, "session_runs", _FakeRuns())
        client.conversation_view._sync_running_rows()
        assert bool(item.data(navigation.RUNNING_ROLE)) is True
        delegate = listing.itemDelegate()
        assert isinstance(delegate, navigation.ConversationDelegate)
        assert delegate._shows_running(listing.indexFromItem(item)) is False
        assert delegate._spin_timer.isActive() is False

        recent_delegate = client.recent_box.itemDelegate()
        assert isinstance(recent_delegate, navigation.ConversationDelegate)
        assert bool(recent_item.data(navigation.RUNNING_ROLE)) is True
        assert recent_delegate._shows_running(client.recent_box.indexFromItem(recent_item)) is False
        assert recent_delegate._spin_timer.isActive() is False

        running = False
        client.conversation_view._sync_running_rows()
        assert bool(item.data(navigation.RUNNING_ROLE)) is False
        assert delegate._spin_timer.isActive() is False
        assert bool(recent_item.data(navigation.RUNNING_ROLE)) is False
        assert recent_delegate._spin_timer.isActive() is False


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_project_row_action_buttons_paint_circular_hover_and_pressed_fill(qapp, mode):
    """空间行行尾「+」「⋯」悬停与按压时绘制纯中性圆形底色，离开后立即清除。"""
    from PySide6.QtGui import QRegion
    from codepulse.desktop.shell.desktop_aether import ProjectRow

    before = theme.current()
    theme.set_theme(mode)
    row = ProjectRow('植物大战僵尸', 3)
    row.setProperty('menuAction', True)
    row.resize(280, row.height())
    row.underMouse = lambda: True

    def snap():
        image = QImage(row.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            row.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
        return image

    try:
        row_bg = theme.token_color('sidebar_hover')
        hover_bg = theme.token_color('sidebar_action_hover')
        pressed_bg = theme.token_color('sidebar_action_pressed')
        rects = row._action_rects()
        assert set(rects) == {'new', 'more'}

        for name in ('new', 'more'):
            rect = rects[name]
            cx = int(round(rect.center().x()))
            top_inside = int(round(rect.top())) + 2
            corner_x = int(rect.left())
            corner_y = int(rect.top())

            # 未悬停在具体图标上时，图标周围保持整行胶囊底色。
            row._action_hover = ''
            row._action_armed = ''
            idle_img = snap()
            assert idle_img.pixelColor(cx, top_inside) == row_bg

            # 鼠标移入图标：圆内填充 sidebar_action_hover，外接正方形四角仍为行底色（真圆形）。
            move = QMouseEvent(
                QEvent.Type.MouseMove, rect.center(), rect.center(),
                Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            )
            row.mouseMoveEvent(move)
            assert row._action_hover == name
            hover_img = snap()
            assert hover_img.pixelColor(cx, top_inside) == hover_bg
            assert hover_img.pixelColor(corner_x, corner_y) == row_bg

            # 按下态加深圆形底色，松开后清除按压态。
            press = QMouseEvent(
                QEvent.Type.MouseButtonPress, rect.center(), rect.center(),
                Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
            )
            row.mousePressEvent(press)
            assert row._action_armed == name
            assert snap().pixelColor(cx, top_inside) == pressed_bg

            release = QMouseEvent(
                QEvent.Type.MouseButtonRelease, rect.center(), rect.center(),
                Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            )
            row.mouseReleaseEvent(release)
            assert row._action_armed == ''

            # 移到行标题区后清除圆形底色。
            away = QMouseEvent(
                QEvent.Type.MouseMove, QPointF(40.0, row.height() / 2.0), QPointF(40.0, row.height() / 2.0),
                Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            )
            row.mouseMoveEvent(away)
            assert row._action_hover == ''
            assert snap().pixelColor(cx, top_inside) == row_bg
    finally:
        row.close()
        row.deleteLater()
        theme.set_theme(before)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_session_row_more_button_paints_circular_hover_and_keeps_menu_click(qapp, mode):
    """会话行行尾「⋯」悬停时绘制与空间行一致的圆形底色，且点击仍触发菜单信号。"""
    from codepulse.glass.chrome import SessionList

    before = theme.current()
    theme.set_theme(mode)
    listing = SessionList()
    listing.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    listing.setProperty('compactConversation', True)
    item = QListWidgetItem('帮我优化左侧面板交互', listing)
    delegate = navigation.ConversationDelegate(listing)
    listing.setItemDelegate(delegate)
    listing.resize(280, 64)
    listing.show()
    qapp.processEvents()

    def snap(row_rect):
        image = QImage(row_rect.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        opt = QStyleOptionViewItem()
        opt.widget = listing
        opt.rect = QRect(QPoint(), row_rect.size())
        opt.state = QStyle.StateFlag.State_Enabled | QStyle.StateFlag.State_MouseOver
        with QPainter(image) as painter:
            delegate.paint(painter, opt, listing.indexFromItem(item))
        return image

    try:
        row_rect = listing.visualItemRect(item)
        btn = delegate.menu_button_rect(row_rect, listing.indexFromItem(item))
        cx = int(round(btn.center().x() - row_rect.left()))
        top_inside = int(round(btn.top() - row_rect.top())) + 2
        corner_x = int(btn.left() - row_rect.left())
        corner_y = int(btn.top() - row_rect.top())
        row_bg = theme.token_color('sidebar_hover')
        hover_bg = theme.token_color('sidebar_action_hover')

        # 悬停在行标题上时不画圆形底色。
        away = QMouseEvent(
            QEvent.Type.MouseMove, QPointF(40.0, row_rect.center().y()), QPointF(40.0, row_rect.center().y()),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        )
        listing.viewportEvent(away)
        assert listing._menu_hover_row == -1
        assert snap(row_rect).pixelColor(cx, top_inside) == row_bg

        # 悬停在「⋯」上时圆内铺 sidebar_action_hover，四角保持行底色。
        over = QMouseEvent(
            QEvent.Type.MouseMove, btn.center(), btn.center(),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        )
        listing.viewportEvent(over)
        assert listing._menu_hover_row == 0
        hovered_img = snap(row_rect)
        assert hovered_img.pixelColor(cx, top_inside) == hover_bg
        assert hovered_img.pixelColor(corner_x, corner_y) == row_bg

        # 点击圆形「⋯」正常发出 menuRequested 并复位按压态。
        spy = QSignalSpy(listing.menuRequested)
        QTest.mouseClick(listing.viewport(), Qt.MouseButton.LeftButton, pos=btn.center().toPoint())
        qapp.processEvents()
        assert spy.count() == 1
        assert listing._menu_pressed_row == -1
    finally:
        listing.close()
        listing.deleteLater()
        theme.set_theme(before)
