"""Separate interface, reading and monospace families.

The bundled default retains its SIL OFL license in assets/fonts.
System fallback fonts are resolved locally; no font download is required.
"""

LATIN_FONT_FAMILY = "Google Sans Code"
BUNDLED_FAMILY = "Resource Han Rounded CN"
FONT_FAMILY = BUNDLED_FAMILY
LEGACY_FONT_FAMILY = "Noto Sans SC"
# Native UI styles use 400/500/700. Intermediate weights must go through
# desktop_typography.apply_font_weight; Windows can misrender inferred VF faces.
# Google Sans Code covers Latin/ASCII/digits only, so placing it first renders
# all English text in Google Sans Code while CJK falls back cleanly.
FONT_STACK = (
    LATIN_FONT_FAMILY,
    FONT_FAMILY,
    LEGACY_FONT_FAMILY,
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Segoe UI",
)
# Interface controls and navigation share the bundled native Medium face.
# Reading and controls have separate entry points but now share one default.
UI_FONT_FAMILY = BUNDLED_FAMILY
UI_FONT_STACK = tuple(dict.fromkeys((
    LATIN_FONT_FAMILY, BUNDLED_FAMILY, "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", *FONT_STACK,
)))
UI_FONT_STACK_CSS = ", ".join(f"'{name}'" for name in UI_FONT_STACK)
NAVIGATION_FONT_STACK = UI_FONT_STACK
CHAT_FONT_CHOICES = (
    FONT_FAMILY,
    LEGACY_FONT_FAMILY,
    "Microsoft YaHei UI",
    "PingFang SC Medium",
    "PingFang SC",
    "Segoe UI",
)
FONT_STACK_CSS = ", ".join(f"'{name}'" for name in FONT_STACK)
BODY_SIZE = 14
UI_SIZE = 14
CHAT_FONT_BOUNDS = (13, 18)

# Terminal transcripts use a quieter face than the file/code editor.
TERMINAL_FONT_STACK = tuple(dict.fromkeys((LATIN_FONT_FAMILY, 'Cascadia Mono', 'Cascadia Code', 'Consolas', *FONT_STACK)))
TERMINAL_FONT_STACK_CSS = ', '.join(f"'{name}'" for name in TERMINAL_FONT_STACK)

# Right-panel code preview, terminal, and Markdown code.
WORKSPACE_MONO_FONT_STACK = tuple(dict.fromkeys((
    LATIN_FONT_FAMILY, 'Cascadia Mono', 'Consolas', 'DejaVu Sans Mono', 'Cascadia Code', *FONT_STACK,
)))
WORKSPACE_MONO_FONT_STACK_CSS = ', '.join(f"'{name}'" for name in WORKSPACE_MONO_FONT_STACK)

DIFF_FONT_STACK = tuple(dict.fromkeys((
    LATIN_FONT_FAMILY, 'SimSun', 'Songti SC', 'Noto Serif CJK SC', *WORKSPACE_MONO_FONT_STACK,
)))
DIFF_FONT_STACK_CSS = ', '.join(f"'{name}'" for name in DIFF_FONT_STACK)


def font_weight(family=None, *, mono=False):
    """Regular system text; the optional rounded face has a native Medium face."""
    return 500 if not mono and (family or FONT_FAMILY) == BUNDLED_FAMILY else 400


def font_families(family=None, *, mono=False):
    if mono:
        return list(dict.fromkeys((LATIN_FONT_FAMILY, "Consolas", *FONT_STACK)))
    if isinstance(family, (list, tuple)):
        return list(dict.fromkeys((LATIN_FONT_FAMILY, *family, *FONT_STACK)))
    if family:
        return list(dict.fromkeys((LATIN_FONT_FAMILY, family, *FONT_STACK)))
    return list(FONT_STACK)


def font_css(family=None, *, mono=False):
    return ", ".join(f"'{name}'" for name in font_families(family, mono=mono))
