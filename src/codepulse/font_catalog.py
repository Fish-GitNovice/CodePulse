"""Separate interface, reading and monospace families.

The bundled default retains its SIL OFL license in assets/fonts.
System fallback fonts are resolved locally; no font download is required.
"""

LATIN_FONT_FAMILY = "Inter"
CODE_FONT_FAMILY = "Google Sans Code"
BUNDLED_FAMILY = "Resource Han Rounded CN"
FONT_FAMILY = BUNDLED_FAMILY
LEGACY_FONT_FAMILY = "Noto Sans SC"
# Native UI styles use 400/500/700. Intermediate weights must go through
# desktop_typography.apply_font_weight; Windows can misrender inferred VF faces.
# Inter leads the interface and general fallback stack. Chat explicitly
# requests its reading family so the default face can supply its own digits.
FONT_STACK = (
    LATIN_FONT_FAMILY,
    FONT_FAMILY,
    LEGACY_FONT_FAMILY,
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Segoe UI",
)
# Controls and navigation keep Inter first and use the rounded face for CJK.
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
TERMINAL_FONT_STACK = tuple(dict.fromkeys((CODE_FONT_FAMILY, 'Cascadia Mono', 'Cascadia Code', 'Consolas', *FONT_STACK)))
TERMINAL_FONT_STACK_CSS = ', '.join(f"'{name}'" for name in TERMINAL_FONT_STACK)

# Right-panel code preview, terminal, and Markdown code.
WORKSPACE_MONO_FONT_STACK = tuple(dict.fromkeys((
    CODE_FONT_FAMILY, 'Cascadia Mono', 'Consolas', 'DejaVu Sans Mono', 'Cascadia Code', *FONT_STACK,
)))
WORKSPACE_MONO_FONT_STACK_CSS = ', '.join(f"'{name}'" for name in WORKSPACE_MONO_FONT_STACK)

DIFF_FONT_STACK = WORKSPACE_MONO_FONT_STACK
DIFF_FONT_STACK_CSS = WORKSPACE_MONO_FONT_STACK_CSS


def font_weight(family=None, *, mono=False):
    """Regular system text; the optional rounded face has a native Medium face."""
    return 500 if not mono and (family or FONT_FAMILY) == BUNDLED_FAMILY else 400


def font_families(family=None, *, mono=False):
    if mono:
        return list(dict.fromkeys((CODE_FONT_FAMILY, "Consolas", *FONT_STACK)))
    # Keep the rounded face's Latin, digits and CJK on the same metrics.
    # Reusing an already resolved chat stack must preserve its leading face.
    if not family:
        return list(FONT_STACK)
    choices = family if isinstance(family, (list, tuple)) else (family,)
    primary = BUNDLED_FAMILY if choices[0] == BUNDLED_FAMILY else LATIN_FONT_FAMILY
    return list(dict.fromkeys((primary, *choices, *FONT_STACK)))


def font_css(family=None, *, mono=False):
    return ", ".join(f"'{name}'" for name in font_families(family, mono=mono))
