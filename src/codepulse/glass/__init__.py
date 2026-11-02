"""液态玻璃控件层。

模块依赖方向：surface（绘制底层）← dialog（对话框）← chrome（窗口框架），
controls 依赖 surface；desktop_glass 聚合本包并保留 SilverDesktopApp。
"""
from .surface import (
    STYLE,
    OutlineLabel,
    acrylic_tint,
    apply_acrylic,
    clip_native_glass,
    label,
    paint_lens,
    paint_panel_surface,
    permission_icon,
)
from .dialog import (
    DIALOG_EDGE,
    GlassDialog,
    belongs_to,
    fit_dialog_to_screen,
    visible_dialog_area,
    _diff_counts,
)
from .controls import (
    GlassAddPopup,
    GlassAddRow,
    GlassChoicePopup,
    GlassChoiceRow,
    GlassPopup,
    GlassSelector,
    GlassSessionPopup,
    LiquidButton,
    LiquidPanel,
    button,
    flat_button,
)
from .chrome import (
    TOP_BAR_HEIGHT,
    PromptEdit,
    SessionList,
    TopBar,
)
from .form import (
    FormCard,
    FormDialog,
    FormField,
    FormRow,
    glyph_label,
    glyph_pixmap,
    small_icon_button,
)
