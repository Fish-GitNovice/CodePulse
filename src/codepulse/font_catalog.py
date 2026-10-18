"""Font families shared by preferences and the Qt rendering layer."""

FONT_FAMILY = "Resource Han Rounded CN"
FONT_STACK = (
    FONT_FAMILY,
    "PingFang SC Medium",
    "PingFang SC",
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "Noto Sans SC",
    "Segoe UI",
)
CHAT_FONT_CHOICES = (
    FONT_FAMILY,
    "PingFang SC Medium",
    "PingFang SC",
    "Microsoft YaHei UI",
    "Noto Sans SC",
    "Segoe UI",
)
FONT_STACK_CSS = ", ".join(f"'{name}'" for name in FONT_STACK)
BODY_SIZE = 15
UI_SIZE = 14


def font_weight(family=None, *, mono=False):
    """Use the bundled Medium face for the rounded family, regular for code."""
    return 500 if not mono and (family or FONT_FAMILY) == FONT_FAMILY else 400


def font_families(family=None, *, mono=False):
    return (["Consolas"] if mono else [family] if family else []) + list(FONT_STACK)


def font_css(family=None, *, mono=False):
    return ", ".join(f"'{name}'" for name in font_families(family, mono=mono))
