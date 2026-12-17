"""Blue-glass light/dark palette overlay for the transparent-theme plugin."""
from __future__ import annotations

from codepulse.desktop.plugins.contracts import ThemePaletteOverlay
from codepulse.desktop.theme import desktop_theme as theme

TRANSPARENT_LIGHT_TOKENS: dict[str, str] = {
    'user_bg': '#cadff5', 'page': '#e5edf7', 'page_veil': '#e5edf7',
    'canvas': '#e8f0fa', 'canvas_veil': '#e8f0fa', 'canvas_shell': '#e5edf7',
    'canvas_border': '#9ab6d3', 'sidebar': '#e0e9f5',
    'sidebar_veil': '#e0e9f5', 'topbar': '#e4edf8', 'window_bar': '#dce7f5',
    'sheet': '#e6effb', 'sheet_alt': '#dbe8f7', 'field': '#d5e4f5',
    'wash': '#dce8f7', 'hover': '#cddff1', 'selected': '#bad8ed',
    'session_selected': '#b5d4e9', 'session_selected_border': '#4c8aa9', 'sidebar_selected': '#b5d4e9',
    'sidebar_hover': '#cddff1', 'account_card': '#cddff1',
    'border': '#b3c9e0', 'border_strong': '#9ab6d3', 'divider': '#9ab6d3',
    'sidebar_border': '#9ab6d3', 'hairline': '#9ab6d3',
    'line': '#9ab6d3', 'line_strong': '#9ab6d3',
    'artifact_bg': '#dce8f7', 'artifact_hover': '#cddff1', 'artifact_pressed': '#bad8ed',
    'artifact_border': '#b3c9e0', 'artifact_border_hover': '#9ab6d3',
    'artifact_pill_bg': '#e6effb', 'artifact_pill_hover': '#cddff1',
    'shell_bg': '#dce8f7', 'shell_border': '#b3c9e0', 'shell_ink': '#35516d',
    'shell_scrollbar': '#9ab6d3', 'scrollbar': '#758ca3', 'scrollbar_hover': '#586f87',
    'code_bg': '#deebf9', 'code_border': '#a7c0db',
    'table_bg': '#e1edfa', 'table_header': '#ccdff3',
    'window_hover': '#cddff1', 'window_menu_hover': '#cddff1',
    'window_menu_pressed': '#bad8ed', 'accent': '#236e98', 'accent_strong': '#195578',
    'accent_soft': '#c5e4f3', 'focus': '#4c8aa9',
    'ink': '#14283f', 'ink_soft': '#3c566f', 'muted': '#586f87',
    'activity_ink': '#586f87', 'activity_hover': '#14283f', 'faint': '#758ca3',
    'session_title': '#223b54', 'session_meta': '#607991',
    'checked': '#236e98', 'checked_ink': '#ffffff',
    'text_selection': theme.DESIGN_TOKENS[theme.LIGHT]['text_selection'],
    'text_selection_ink': theme.DESIGN_TOKENS[theme.LIGHT]['text_selection_ink'],
    'code_ink': '#1c344f', 'inline_code': '#304b69', 'inline_code_accent': '#236e98',
}

TRANSPARENT_DARK_TOKENS: dict[str, str] = {
    'user_bg': '#294366', 'page': '#080f20', 'page_veil': '#080f20',
    'canvas': '#0b1428', 'canvas_veil': '#0b1428', 'canvas_shell': '#080f20',
    'canvas_border': '#476283', 'sidebar': '#0b1223',
    'sidebar_veil': '#0b1223', 'topbar': '#0e192d', 'window_bar': '#0b1425',
    'sheet': '#14223a', 'sheet_alt': '#192d49', 'field': '#1b304c',
    'wash': '#14243c', 'hover': '#223b58', 'selected': '#24495e',
    'session_selected': '#24495e', 'session_selected_border': '#67afc9', 'sidebar_selected': '#24495e',
    'sidebar_hover': '#1a3049', 'account_card': '#223b58',
    'border': '#476283', 'border_strong': '#476283', 'divider': '#526b8e',
    'sidebar_border': '#526b8e', 'hairline': '#526b8e',
    'line': '#526b8e', 'line_strong': '#526b8e',
    'artifact_bg': '#14243c', 'artifact_hover': '#223b58', 'artifact_pressed': '#294a66',
    'artifact_border': '#476283', 'artifact_border_hover': '#526b8e',
    'artifact_pill_bg': '#1b304c', 'artifact_pill_hover': '#223b58',
    'shell_bg': '#101e34', 'shell_border': '#304964', 'shell_ink': '#bbd0e8',
    'shell_scrollbar': '#476283', 'scrollbar': '#7c94b2', 'scrollbar_hover': '#a1b5cf',
    'code_bg': '#0d1931', 'code_border': '#385372',
    'table_bg': '#101e35', 'table_header': '#1c3352',
    'window_hover': '#223b58', 'window_menu_hover': '#1a3049',
    'window_menu_pressed': '#24495e', 'accent': '#67c5df', 'accent_strong': '#409dbd',
    'accent_soft': '#1d4057', 'accent_ink': '#07131f', 'focus': '#67afc9',
    'ink': '#e7effa', 'ink_soft': '#c2d3e9', 'muted': '#a1b5cf',
    'activity_ink': '#a1b5cf', 'activity_hover': '#e7effa', 'faint': '#7c94b2',
    'session_title': '#deebfa', 'session_meta': '#8fa9c6',
    'checked': '#67c5df', 'checked_ink': '#07131f',
    'text_selection': theme.DESIGN_TOKENS[theme.DARK]['text_selection'],
    'text_selection_ink': theme.DESIGN_TOKENS[theme.DARK]['text_selection_ink'],
    'code_ink': '#e0eafa', 'inline_code': '#c9dcf0', 'inline_code_accent': '#8dd9ee',
}

# Interaction washes reveal the wallpaper, just like the glass panels.
WASH_ALPHA: dict[str, int] = {
    'hover': 90, 'composer_hover': 90, 'selected': 120, 'sheet_alt': 95, 'field': 100, 'wash': 90,
    'accent_soft': 100, 'account_card': 95,
    'artifact_hover': 90, 'artifact_pressed': 120,
    'window_hover': 90, 'window_menu_hover': 90, 'window_menu_pressed': 120,
}

# Header tint is drawn over the table body; low alpha avoids double stacking.
TOKEN_ALPHA: dict[str, int] = {
    'user_bg': 100,
    'table_bg': 100,
    'table_header': 55,
    'code_bg': 100,
}

TRANSPARENT_OVERLAY = ThemePaletteOverlay(
    light=TRANSPARENT_LIGHT_TOKENS,
    dark=TRANSPARENT_DARK_TOKENS,
    wash_alpha=WASH_ALPHA,
    token_alpha=TOKEN_ALPHA,
    glass_bg_light='rgba(225,237,250,100)',
    glass_bg_dark='rgba(16,30,53,100)',
)
