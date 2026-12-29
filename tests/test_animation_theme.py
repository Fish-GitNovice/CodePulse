"""Animation is a complete reversible palette, including existing rich content."""
from dataclasses import replace

import pytest

pytest.importorskip("codepulse_transparent_theme")
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QTextCursor
from PySide6.QtWidgets import QLabel

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_menu import rounded_menu
from codepulse.desktop.theme.desktop_popup import POPUP_MARGIN, HoverCard, WhitePopup
from codepulse.desktop.settings.desktop_settings_style import palette as settings_palette
from codepulse.desktop.workspace.desktop_tables import paint_tables
from codepulse.desktop.theme.desktop_tooltip import _current_tip_colors, ensure_tip_style
from test_desktop_redesign import app, settle, window  # noqa: F401


@pytest.fixture(autouse=True)
def restore_animation_palette():
    yield
    theme.set_animation_theme(False)


def toggle(window, enabled):
    window._apply_settings(replace(window.preferences, wallpaper_effects_enabled=enabled),
                           changed_fields={'wallpaper_effects_enabled'}, announce=False)
    settle(window)


def table_surface(browser):
    """Render only the real table backdrop, without wallpaper or text noise."""
    image = QImage(browser.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        paint_tables(browser, painter)
    return image


def test_change_overlay_without_toggling_animation_recolors_existing_widgets(window):
    from codepulse.desktop.plugins.contracts import ThemePaletteOverlay
    from codepulse.desktop.plugins.registry import sync_active_theme_overlay
    from codepulse.desktop.settings.desktop_settings_style import _fast_palette

    window._set_chat_mode(True)
    card = HoverCard(window)
    card.show_for('会话', '今天', '项目', QRect(20, 100, 220, 32))
    answer = window.transcript.start_message('assistant', '已显示的回答')
    answer.stream.flush()
    settle(window)
    try:
        for color in ('#155879', '#713567'):
            overlay = ThemePaletteOverlay(light={'ink': color}, dark={'ink': color})
            theme.register_palette_overlay(overlay)
            theme.set_animation_theme(True)
            window.apply_theme('light')
            settle(window)
            assert color in card.title.styleSheet()
            assert theme.css('color:@ink') == 'color:' + color
            assert _fast_palette()['text'] == color
            assert answer._appearance_signature[-2:] == (theme.overlay_revision(), True)
            revision = theme.overlay_revision()
            theme.register_palette_overlay(overlay)
            assert theme.overlay_revision() == revision
    finally:
        card.close()
        theme.set_animation_theme(False)
        sync_active_theme_overlay(window)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_existing_messages_popups_and_native_controls_switch_and_restore(window, mode):
    window._apply_settings(replace(window.preferences, theme=mode, wallpaper_effects_enabled=False),
                           changed_fields={'theme', 'wallpaper_effects_enabled'}, announce=False)
    window._set_chat_mode(True)
    user = window.transcript.start_message('user', '问题 2')
    answer = window.transcript.start_message('assistant',
        '当前状态\n\n| 阶段 | 文件状态 |\n| --- | --- |\n| 读取 | 内容完整 |\n| 修改 | 保留原文件 |\n\n'
        '```python\nprint("hello")\n```')
    user.stream.flush()
    answer.stream.flush()
    settle(window)
    card = HoverCard(window)
    card.show_for('对话 5', '2天前', 'CodePulse', QRect(20, 100, 220, 32), '回答 5')
    popup = WhitePopup(window)
    menu = rounded_menu(window)
    menu.addAction('复制')
    tip = QLabel('复制', window, Qt.WindowType.ToolTip)
    ensure_tip_style(tip)
    theme.refresh_widgets(window)
    original = dict(theme.tokens())
    original_styles = card.title.styleSheet(), menu.styleSheet(), tip.styleSheet()
    bubble_before = user.user_bubble.grab().toImage()
    table_before = table_surface(answer.body)
    source = answer.body.toPlainText()
    cursor = answer.body.textCursor()
    cursor.setPosition(2)
    cursor.setPosition(6, QTextCursor.MoveMode.KeepAnchor)
    answer.body.setTextCursor(cursor)
    selected = cursor.selectedText()
    signature = answer._appearance_signature
    toggle(window, True)
    # Stop playback for deterministic subsequent pixel comparisons.
    window._wallpaper_motion._failed()
    assert theme.animation_enabled() and window.preferences.theme == mode
    assert user.user_bubble.grab().toImage() != bubble_before
    assert table_surface(answer.body) != table_before
    assert theme.token_color('user_bg').alpha() < 255
    assert theme.token_color('table_bg').alpha() < 255
    assert theme.token_color('session_selected').blue() > theme.token_color('session_selected').red()
    assert theme.token('hover') in menu.styleSheet()
    menu.resize(240, 120)
    assert menu.grab().toImage().pixelColor(120, 100) != theme.token_color('sheet')
    assert theme.token('ink') in card.title.styleSheet()
    popup.resize(200, 120)
    assert popup.grab().toImage().pixelColor(100, 90) != theme.token_color('sheet')
    assert _current_tip_colors()[0] == theme.token('glass_bg')
    assert theme.token('ink') in tip.styleSheet()
    assert settings_palette()['panel'] == theme.token('sheet')
    assert answer._appearance_signature != signature
    first_fragment = answer.body.document().begin().begin().fragment()
    assert first_fragment.charFormat().foreground().color().name() == answer._ink()
    assert answer.body.toPlainText() == source
    assert answer.body.textCursor().selectedText() == selected
    # Newly created controls must agree with the cached ones as well.
    new_menu = rounded_menu(window)
    assert theme.token('hover') in new_menu.styleSheet()
    toggle(window, False)
    assert theme.tokens() == original and window.preferences.theme == mode
    restored_bubble = user.user_bubble.grab().toImage()
    assert restored_bubble.pixelColor(12, restored_bubble.height() // 2) == bubble_before.pixelColor(12, bubble_before.height() // 2)
    assert table_surface(answer.body) == table_before
    assert (card.title.styleSheet(), menu.styleSheet(), tip.styleSheet()) == original_styles
    assert popup.grab().toImage().pixelColor(100, 90) == QColor(original['sheet'])
    assert answer.body.toPlainText() == source
    assert answer.body.textCursor().selectedText() == selected
    first_fragment = answer.body.document().begin().begin().fragment()
    assert first_fragment.charFormat().foreground().color().name() == answer._ink()
    for widget in (card, popup, menu, new_menu, tip):
        widget.close()


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_animation_tokens_are_not_converted_to_legacy_grays(app, mode):
    theme.set_theme(mode)
    theme.set_animation_theme(True)
    rendered = theme.css('background:@sheet; color:@ink; border:1px solid @border;')
    assert theme.token('sheet') in rendered and theme.token('border') in rendered
    assert theme.css(rendered) == rendered
    assert theme.DESIGN_TOKENS[mode]['sheet'] != theme.token('sheet')


def test_cached_history_updates_when_it_enters_viewport(window):
    window._set_chat_mode(True)
    for index in range(25):
        row = window.transcript.start_message('user', f'历史消息 {index}\n' + '保留内容\n' * 5)
        row.stream.flush()
    settle(window)
    first = window.transcript.messages[0]
    signature = first._appearance_signature
    bar = window.transcript.verticalScrollBar()
    bar.setValue(bar.maximum())
    toggle(window, True)
    assert first._appearance_signature == signature  # Offscreen history stays lazy.
    bar.setValue(0)
    settle(window)
    assert first._appearance_signature[-1] is True
    toggle(window, False)
    assert first._appearance_signature[-1] is False


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_file_cards_and_popups_share_transparent_fill_and_follow_video(window, tmp_path, monkeypatch, mode):
    from codepulse.desktop.workspace.desktop_artifacts import ArtifactCard

    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'}, announce=False)
    toggle(window, True)
    window._wallpaper_motion._failed()
    monkeypatch.setattr(window, '_paint_background_image',
                        lambda painter, **_kwargs: painter.fillRect(window.rect(), Qt.GlobalColor.white))
    fixture = tmp_path / 'example.html'
    fixture.write_text('<title>example</title>', encoding='utf-8')
    artifact = ArtifactCard(fixture, window)
    artifact.setGeometry(400, 240, 300, ArtifactCard.COMPACT_HEIGHT)
    artifact.show()
    popup = WhitePopup(window)
    popup.resize(300, 120)
    popup.move(window.mapToGlobal(QPoint(400, 100)))
    card = HoverCard(window)
    card.show_for('对话', '2天前', 'CodePulse', QRect(20, 200, 220, 32), '回答')
    settle(window)

    def sample(widget, x, y):
        image = widget.grab().toImage()
        ratio = image.devicePixelRatio()
        composed = QImage(image.size(), QImage.Format.Format_ARGB32_Premultiplied)
        composed.fill(Qt.GlobalColor.white)
        image.setDevicePixelRatio(1)
        with QPainter(composed) as painter:
            painter.drawImage(0, 0, image)
        return composed.pixelColor(round(x * ratio), round(y * ratio))

    # Child cards and detached popups must show the same tint over the same
    # wallpaper. This catches opaque legacy fills and double-stacked surfaces.
    expected = sample(popup, 150, 90)
    assert expected != theme.token_color('sheet')
    assert expected.lightness() > 140
    assert sample(artifact, 200, 24) == expected
    # 卡面下沿往上 4px：窗口底部那一圈是透明投影环（宽 = POPUP_MARGIN），
    # 环里是影子渐变，不是卡面色。
    assert sample(card, card.width() / 2, card.height() - POPUP_MARGIN - 4) == expected
    updates = []
    monkeypatch.setattr(card, 'update', lambda: updates.append(True))
    window._refresh_background_surfaces()
    assert updates
    card.hide()
    updates.clear()
    window._refresh_background_surfaces()
    assert not updates
    for widget in (artifact, popup, card):
        widget.close()


def test_hidden_workbench_adopts_animation_and_restores_without_base_theme_change(window):
    workspace = window.file_workspace
    window._apply_settings(replace(window.preferences, theme='dark'), changed_fields={'theme'}, announce=False)
    workspace.set_open(True)
    original = workspace.styleSheet()
    workspace.set_open(False)
    toggle(window, True)
    window._wallpaper_motion._failed()
    workspace.set_open(True)
    settle(window)
    assert workspace._animation_palette
    assert theme.token('glass_bg') in workspace.styleSheet()
    assert '#29292e' not in workspace.styleSheet()
    workspace.set_open(False)
    toggle(window, False)
    workspace.set_open(True)
    settle(window)
    assert not workspace._animation_palette
    assert workspace.styleSheet() == original


def test_navigation_has_own_top_right_curve_only_in_animation_theme(window):
    from codepulse.glass.surface import window_surface_path

    sidebar = window.navigation_sidebar
    probe = QPoint(sidebar.width() - 1, 1)
    assert window_surface_path(sidebar).contains(probe)
    toggle(window, True)
    window._wallpaper_motion._failed()
    outline = window_surface_path(sidebar)
    assert not outline.contains(probe)
    assert outline.contains(QPoint(sidebar.width() - 20, 1))
    assert outline.contains(QPoint(sidebar.width() - 1, 20))
    toggle(window, False)
    assert window_surface_path(sidebar).contains(probe)


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_navigation_corner_cutout_matches_the_adjacent_header(window, monkeypatch, mode):
    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'}, announce=False)
    toggle(window, True)
    window._wallpaper_motion._failed()
    monkeypatch.setattr(window, '_paint_background_image',
                        lambda painter, **_kwargs: painter.fillRect(window.rect(), QColor('#345078')))
    sidebar = window.navigation_sidebar
    for width in (258, 344):
        sidebar.setFixedWidth(width)
        settle(window)
        image = window.grab().toImage()
        scale = image.devicePixelRatio()
        corner = sidebar.mapTo(window, QPoint(sidebar.width() - 1, 1))
        header = window.topbar.mapTo(window, QPoint(16, 4))
        sample = lambda point: image.pixelColor(round(point.x() * scale), round(point.y() * scale))
        assert sample(corner) == sample(header), 'Rounded cutout must continue the header background'
    toggle(window, False)
    settle(window)
    image = sidebar.grab().toImage()
    scale = image.devicePixelRatio()
    assert image.pixelColor(round((sidebar.width() - 1) * scale), round(scale)) == theme.token_color('sidebar')


def test_wallpaper_exposure_is_shared_with_startup_and_disappears_when_disabled(window):
    from PySide6.QtGui import QPixmap
    from codepulse_transparent_theme.reveal import paint_wallpaper_shade

    def paint_background():
        image = QImage(window.size(), QImage.Format.Format_ARGB32_Premultiplied)
        with QPainter(image) as painter:
            window._paint_background_image(painter)
        return image.pixelColor(100, 100)

    toggle(window, True)
    window._wallpaper_motion._failed()
    picture = QPixmap(80, 60)
    picture.fill(QColor('#90b4dc'))
    window._background_pixmap = picture
    window._background_cache_key = None
    window._background_fade_start = 0
    dimmed = paint_background()
    expected = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
    expected.fill(QColor('#90b4dc'))
    with QPainter(expected) as painter:
        paint_wallpaper_shade(painter, expected.rect())
    assert dimmed == expected.pixelColor(0, 0)
    assert dimmed.lightness() < QColor('#90b4dc').lightness()
    toggle(window, False)
    window._background_pixmap = picture
    window._background_cache_key = None
    window._background_fade_start = 0
    assert paint_background() == QColor('#90b4dc')


def test_animation_header_has_no_extra_dark_band_and_rules_are_blue(window, monkeypatch):
    from codepulse.glass.surface import paint_effects_header, paint_panel_surface
    from codepulse.desktop.theme.desktop_ui import draw_hairline

    window._apply_settings(replace(window.preferences, theme='dark'), changed_fields={'theme'}, announce=False)
    toggle(window, True)
    window._wallpaper_motion._failed()
    monkeypatch.setattr(window, '_paint_background_image',
                        lambda painter, **_kwargs: painter.fillRect(window.rect(), QColor('#506090')))
    header = QImage(window.topbar.size(), QImage.Format.Format_ARGB32_Premultiplied)
    header.fill(Qt.GlobalColor.transparent)
    with QPainter(header) as painter:
        paint_effects_header(window.topbar, painter)
    canvas = QImage(window.main_panel.size(), QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(Qt.GlobalColor.transparent)
    with QPainter(canvas) as painter:
        paint_panel_surface(window.main_panel, painter, 'mainGlass', divider=False)
    assert header.pixelColor(50, 10) == canvas.pixelColor(50, 10) == QColor('#506090')
    workspace = window.file_workspace
    workspace.set_open(True)
    settle(window)
    image = workspace.grab().toImage()
    ratio = image.devicePixelRatio()
    assert image.pixelColor(round(workspace.width() * .6 * ratio), round(8 * ratio)) == QColor('#506090')
    for role in ('divider', 'sidebar_border', 'hairline', 'line', 'line_strong'):
        assert theme.token_color(role).blue() > theme.token_color(role).red() + 30
    rule = QImage(100, 4, QImage.Format.Format_ARGB32_Premultiplied)
    rule.fill(Qt.GlobalColor.transparent)
    with QPainter(rule) as painter:
        draw_hairline(painter, 0, 1, 100)
    assert rule.pixelColor(50, 1) == theme.token_color('sidebar_border')


@pytest.mark.parametrize('mode', ['light', 'dark'])
def test_animation_keeps_empty_greeting_and_composer_position_and_chat_docking(window, mode):
    window._apply_settings(replace(window.preferences, theme=mode), changed_fields={'theme'}, announce=False)
    window._set_chat_mode(False)
    settle(window)
    before = window.compose_group.geometry()
    greeting = window.greeting.text()
    for enabled in (True, False, True):
        toggle(window, enabled)
        if enabled:
            window._wallpaper_motion._failed()
        assert window.welcome.isVisible()
        assert window.greeting.isVisible() and window.greeting.text() == greeting
        assert window.compose_group.geometry() == before
        assert window.welcome.geometry().bottom() < window.compose_group.y()
        assert window.compose_group.geometry().center().y() < window.stage.height() * .65
        window._set_chat_mode(True)
        settle(window)
        assert not window.welcome.isVisible()
        assert window.compose_group.y() > before.y()
        assert window.compose_group.geometry().bottom() < window.stage.height()
        window._set_chat_mode(False)
        settle(window)


def test_navy_navigation_is_independent_of_wallpaper_brightness(window):
    from PySide6.QtGui import QPixmap
    from codepulse.glass.surface import paint_panel_surface

    window._apply_settings(replace(window.preferences, theme='dark'), changed_fields={'theme'}, announce=False)
    toggle(window, True)
    window._wallpaper_motion._failed()
    sidebar = window.navigation_sidebar

    def render(tone):
        picture = QPixmap(80, 60)
        picture.fill(QColor(tone))
        window._background_pixmap = picture
        window._background_cache_key = None
        image = QImage(sidebar.size(), QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            paint_panel_surface(sidebar, painter, 'sidebar', divider=False)
        return image

    dark, bright = render('#000000'), render('#ffffff')
    # This is the column surface, without text or wallpaper noise. Its midpoint
    # is the sampled reference navy, with a restrained upper/lower gradient.
    for y in (30, sidebar.height() // 2, sidebar.height() - 30):
        assert dark.pixelColor(30, y) == bright.pixelColor(30, y)
    assert dark.pixelColor(30, sidebar.height() // 2) == QColor('#070f21')
