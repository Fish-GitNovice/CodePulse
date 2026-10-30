"""Shared fonts: clear Noto Sans SC for reading, bundled rounded face optional.

System fonts are resolved locally; no font download is required. The optional
bundled family retains its SIL OFL license in assets/fonts.
"""

BUNDLED_FAMILY = "Resource Han Rounded CN"
FONT_FAMILY = "Noto Sans SC"
# Native UI styles use 400/500/700. Intermediate weights must go through
# desktop_typography.apply_font_weight; Windows can misrender inferred VF faces.
FONT_STACK = (
    FONT_FAMILY,
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Segoe UI",
)
CHAT_FONT_CHOICES = (
    FONT_FAMILY,
    BUNDLED_FAMILY,
    "Microsoft YaHei UI",
    "PingFang SC Medium",
    "PingFang SC",
    "Segoe UI",
)
FONT_STACK_CSS = ", ".join(f"'{name}'" for name in FONT_STACK)
BODY_SIZE = 14
UI_SIZE = 14

# Terminal transcripts use a quieter face than the file/code editor.
TERMINAL_FONT_STACK = ('Cascadia Mono', 'Cascadia Code', 'Consolas', *FONT_STACK)
TERMINAL_FONT_STACK_CSS = ', '.join(f"'{name}'" for name in TERMINAL_FONT_STACK)


def font_weight(family=None, *, mono=False):
    """Regular system text; the optional rounded face has a native Medium face."""
    return 500 if not mono and (family or FONT_FAMILY) == BUNDLED_FAMILY else 400


def font_families(family=None, *, mono=False):
    return (["Consolas"] if mono else [family] if family else []) + list(FONT_STACK)


def font_css(family=None, *, mono=False):
    return ", ".join(f"'{name}'" for name in font_families(family, mono=mono))
