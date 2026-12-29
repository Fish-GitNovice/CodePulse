"""The Shell card's surface and typography shared by inline tool results."""
from PySide6.QtWidgets import QFrame, QLabel, QPlainTextEdit, QToolButton

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.font_catalog import TERMINAL_FONT_STACK, TERMINAL_FONT_STACK_CSS


DETAIL_FONT_SIZE = typography.BODY_SIZE - 2


def apply_tool_detail_style(card):
    card.setProperty('_toolDetailBgToken', 'glass_bg')
    theme.style_widget(card, f'QFrame#{card.objectName()} {{ background:@glass_bg; '
                       'border:1px solid @glass_edge; border-radius:10px; }')
    if card.layout() is not None:
        if card.objectName() == 'fileEditPreview':
            card.layout().setContentsMargins(6, 3, 4, 4)
        else:
            card.layout().setContentsMargins(8, 6, 4, 8)
    # Editing keeps its semantic diff colors, inside the same quiet surface.
    header = card.findChild(QFrame, 'editPreviewHeader')
    if header is not None:
        theme.style_widget(header, 'QFrame#editPreviewHeader { background:transparent; border:0; }')
    for widget in card.findChildren(QLabel) + card.findChildren(QPlainTextEdit) + card.findChildren(QToolButton):
        terminal = isinstance(widget, QPlainTextEdit) or card.objectName() == 'fileReadPreview'
        font = typography.text_font(DETAIL_FONT_SIZE, mono=terminal)
        family = typography.font_css()
        if terminal:
            font.setFamilies(TERMINAL_FONT_STACK)
            typography.remember_font(font, DETAIL_FONT_SIZE)
            family = TERMINAL_FONT_STACK_CSS
        widget.setProperty('_typographyBaseSize', DETAIL_FONT_SIZE)
        widget.setFont(font)
        selector = ('QPlainTextEdit' if isinstance(widget, QPlainTextEdit) else
                    'QToolButton' if isinstance(widget, QToolButton) else 'QLabel')
        base = widget.property('_toolDetailBaseStyle')
        if base is None:
            base = widget.property(theme.STYLE_TEMPLATE_PROPERTY) or ''
            if base and '{' not in base:
                base = f'{selector} {{ {base} }}'
            widget.setProperty('_toolDetailBaseStyle', base)
        theme.style_widget(widget, base + f'{selector} {{ background:transparent; border:0; '
                           f'color:@shell_ink; font-family:{family}; '
                           f'font-size:{DETAIL_FONT_SIZE}px; font-weight:400; }}')
        widget.ensurePolished()
        if isinstance(widget, QPlainTextEdit):
            widget.setProperty('_toolDetailBgToken', 'glass_bg')
            widget.document().setDefaultFont(widget.font())
            sync = getattr(widget, 'sync_height', None)
            if callable(sync):
                sync()
    refresh = getattr(card, 'refresh_typography', None)
    if callable(refresh):
        refresh()
