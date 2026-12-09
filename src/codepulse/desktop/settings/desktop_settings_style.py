"""Settings palettes and native styles, following the resolved app theme."""
from __future__ import annotations

import re
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor, QFont, QPalette, QPainter
from PySide6.QtWidgets import (QAbstractButton, QApplication, QComboBox, QFrame, QLabel,
                               QLineEdit, QPlainTextEdit, QPushButton, QWidget)
from shiboken6 import isValid

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_tooltip import (
    TOOLTIP_FONT_SIZE, TOOLTIP_PADDING_BOTTOM, TOOLTIP_PADDING_TOP, TOOLTIP_PADDING_X, TOOLTIP_RADIUS,
)
from codepulse.desktop.theme.desktop_typography import LIGHT_INK, LIGHT_MUTED

ROOT_PROPERTY = "_codepulseSettingsRoot"
# Settings and model forms share the workbench semantic palettes (defined in desktop_theme).
_settings_palette = theme._settings_palette
LIGHT_PALETTE = theme.LIGHT_PALETTE
DARK_PALETTE = theme.DARK_PALETTE
_DEFAULT_PALETTE = theme.settings_palette
palette = _DEFAULT_PALETTE

_PALETTE_EPOCH = 0
_FAST_PALETTE_KEY = None
_FAST_PALETTE_VALUE = None


def _fast_palette() -> dict[str, str]:
    """Return a cached settings palette dict for hot paint paths."""
    if palette is not _DEFAULT_PALETTE:
        return palette()
    global _FAST_PALETTE_KEY, _FAST_PALETTE_VALUE
    key = (theme.is_dark(), theme.animation_enabled(), theme.current(), _PALETTE_EPOCH)
    if key != _FAST_PALETTE_KEY or _FAST_PALETTE_VALUE is None:
        _FAST_PALETTE_KEY = key
        _FAST_PALETTE_VALUE = palette()
    return _FAST_PALETTE_VALUE


# Compatibility names for shared controls/tests; these are the light palette.
SURFACE = LIGHT_PALETTE["page"]
NAVIGATION = LIGHT_PALETTE["nav"]
SELECTED = LIGHT_PALETTE["selected"]
HOVER = LIGHT_PALETTE["hover"]
ACCENT = LIGHT_PALETTE["accent"]


def stylesheet(p):
    sheet = """
    QWidget { background: transparent; color: @text;
        font-family: __UI_FONT_STACK_CSS__; font-size:14px; font-weight:500; }
    QWidget#settingsPage, QWidget#settingsScrollCanvas { background: transparent; }
    QWidget[settingsTypography="true"] {
        font-family: __UI_FONT_STACK_CSS__;
        font-size: 14px; font-weight: 500;
    }
    /* 浮窗由 GlassDialog 统一绘制圆角底色和细边框，内部页面沿用原布局。
       标题栏与左侧分类条是「黑框」：两者都填 @nav（深色档 = canvas #141414），
       右侧内容仍露窗底 @sheet。上沿圆角跟窗框半径（12）减掉 window_layout
       的 1px 内距，取 11，四角才不会在窗框底色上留出白边。 */
    QFrame#settingsTitleBar {
        background:@nav; border:none;
        border-top-left-radius:11px; border-top-right-radius:11px;
    }
    QFrame#settingsShell { background: transparent; border: none; border-radius: 0; }
    QFrame#settingsWorkspaceHeader { background: transparent; border-bottom: 1px solid @soft; }
    QFrame#settingsFormGroup {
        background: transparent; border: none;
        border-radius: 0;
    }
    /* 行分隔线不由样式表画：分节里最后一行后面紧跟着下一节的顶线，两条线会
       并成一组「双线」。线现在由 SettingRow.paintEvent 画，末尾行自动省略。 */
    QFrame#settingRow { border: none; border-radius: 0; }
    QLabel#settingDescription { color: @muted; font-size:12px; font-weight:400; }
    QFrame#settingsModelItem { background: transparent; border:none; border-bottom:1px solid @border; border-radius:0; }
    /* 提供商是一条独立卡片：圆角边框 + 卡片底色，列表之间靠间距分开。
       边框用中性灰 @line_strong（≈#d6d6da）：@line 压在白底上几乎看不见，
       参考稿那条线是能数出来的 1px 浅灰。 */
    QFrame#providerCard { background:transparent; border:1px solid transparent; border-radius:14px; }
    QLabel#providerCardTitle { color:@text; font-size:17px; font-weight:500; }
    QLabel#providerCardCount { color:@muted; font-size:13px; }
    /* 状态点：一条已经配好的连接。10px 的圆靠半径 5px 画出来。 */
    QWidget#providerCardDot { background:@live; border-radius:5px; }
    QLabel#providerCardModels { color:@muted; font-size:12px; }
    QPushButton#providerEdit {
        background:transparent; border:1px solid transparent; border-radius:9px;
        color:@text; padding:0 14px; font-size:14px;
    }
    QPushButton#providerDelete {
        background:transparent; border:1px solid transparent; border-radius:8px;
        color:@danger_ink; padding:0 8px; font-size:14px;
    }
    QPushButton#providerDelete:disabled { color:@disabled; }
    /* 「＋ 添加模型提供商」：空槽，视觉上是一条还没填的卡片。 */
    QPushButton#providerAddRow {
        background:transparent; border:1px solid transparent; border-radius:14px;
        color:@text; padding:0 12px; font-size:16px;
    }
    /* 页面内联的编辑面板（参考稿的灰色圆角块）。 */
    QFrame#providerInlineHost { background:transparent; border:1px solid transparent; border-radius:16px; }
    QFrame#providerInlineHost QFrame#providerEditor { background:transparent; border:none; border-radius:0; }
    /* 分组之间的细线：靠留白 + 一条线分节，比一路堆间距干净。 */
    QFrame#providerDivider { background:@line; border:none; }
    QLabel#providerModeHint { color:@muted; font-size:13px; }
    QPushButton#providerSectionToggle {
        background:transparent; border:1px solid transparent; border-radius:8px; color:@sub; padding:4px 10px;
        font-size:13px; text-align:left;
    }
    QPushButton#providerSectionToggle:hover { color:@text; }
    /* 面板是浅灰底，输入框要浮起来（白底）才看得出"这里能填"。这条必须写在
       下面那条 `QFrame#providerEditor QLineEdit` 之后：两条选择器权重相同，
       后写的赢。 */
    /* 文字按钮（「获取可用模型」）：比说明文字深一档，否则读起来像禁用态。 */
    QPushButton#providerLink { background:transparent; border:1px solid transparent; border-radius:8px; color:@sub; padding:3px 10px 5px 10px; font-size:14px; }
    QPushButton#providerLink:hover { color:@text; }
    QPushButton#providerLink:disabled { color:@faint; }
    /* Token 档位按钮走紧凑尺寸：多档位并排时取消 Fusion 默认 80px 最小宽度，别把输入框挤没。 */
    QPushButton#providerTokenPreset { min-width:0px; padding:2px 8px 4px 8px; font-size:12px; border-radius:8px; }
    QFrame#providerEditor { background:transparent; border:1px solid transparent; border-radius:14px; }
    /* 弹窗里的表单铺满滚动区：不要卡片底色，免得窗里再套一层框。 */
    QFrame#providerEditor[providerForm="dialog"] { background:transparent; border:none; border-radius:0; }
    /* 表单里的两级标题：字段标题 Medium、小节标题再大一档。
       全局 `QWidget` 规则把 font-weight:400 压给所有子控件，所以字重必须写在
       这里，光靠 setFont 是压不过样式表的。 */
    QLabel#settingsFieldLabel { color:@ink_soft; font-size:14px; font-weight:500; }
    QLabel#settingsSectionLabel { color:@ink; font-size:15px; font-weight:500; }
    QWidget#providerModeTabs { background:transparent; border:1px solid transparent; border-radius:10px; }
    QPushButton#providerMode {
        background:transparent; border:1px solid transparent; border-radius:8px;
        color:@muted; padding:5px 16px; font-size:13px;
    }
    QPushButton#providerMode:checked { color:@text; }
    QPushButton#providerMode:hover:!checked { color:@text; }
    QFrame#providerEditor QLineEdit, QFrame#providerEditor QComboBox {
        background:transparent; color:@text; border:1px solid transparent;
        border-radius:10px; padding:8px 14px; min-height:24px; font-size:13px;
    }
    QFrame#providerEditor QComboBox QLineEdit,
    QFrame#providerEditor QComboBox QLineEdit:focus,
    QFrame#providerEditor QComboBox QLineEdit:hover {
        background:transparent; border:none; padding:0;
    }
    /* 内联面板是浅灰底：输入框改成白底浮起来，不然和面板糊成一片。 */
    QFrame#providerInlineHost QLineEdit, QFrame#providerInlineHost QComboBox {
        background:transparent; border-color:transparent;
    }
    QFrame#providerInlineHost QComboBox QLineEdit,
    QFrame#providerInlineHost QComboBox QLineEdit:focus {
        background:transparent; border:none;
    }
    QFrame#providerModelRow {
        background:transparent; border:1px solid transparent; border-radius:12px;
    }
    QFrame#providerModelRow QLineEdit {
        background:transparent; border:1px solid transparent; border-radius:8px;
        padding:6px 10px; min-height:22px; font-size:13px;
    }
    QPushButton#providerModelMore, QPushButton#providerModelRemove {
        background:transparent; border:1px solid transparent; border-radius:6px; padding:0;
    }
    /* 展开区：上下文窗口 / 输出上限两行 + 内置能力说明。输入框沿用
       `QFrame#providerModelRow QLineEdit`，这里只压一下档位按钮的尺寸，
       六个档位（含 512K）并排也不会把输入框挤窄或撑破模型行。 */
    QWidget#providerModelDetail QPushButton#providerTokenPreset {
        min-width:0px; padding:2px 7px; font-size:12px; border-radius:7px; min-height:24px;
    }
    /* 空目录：一块占位说明模型选择器此刻的行为。边框同样是实线（理由见
       providerAddRow），只是比卡片浅一档。 */
    QLabel#providerCatalogEmpty {
        background:transparent; border:1px solid transparent; border-radius:10px;
        color:@muted; padding:14px 16px; font-size:13px;
    }
    QPushButton#providerAddModel {
        background:transparent; border:1px solid transparent; border-radius:10px;
        color:@text; padding:0 16px; font-size:13px;
    }
    /* 「选择要添加的模型」清单：勾选框走与设置页一致的方框样式。 */
    QListWidget#modelPickerList::indicator {
        width:15px; height:15px; border:1px solid @preview_border;
        border-radius:3px; background:@panel;
    }
    QListWidget#modelPickerList::indicator:checked {
        background:@checked; border-color:@checked; image:url(__CHECK__);
    }
    QPushButton#providerAction, QPushButton#providerRevealKey {
        background:transparent; color:@text; border:1px solid transparent;
        border-radius:10px; padding:7px 14px 9px 14px; font-size:13px;
    }
    /* 主按钮走实心墨色（深色档自动反成浅色）：表单面板本身是灰底，
       渐变在深色档里和面板糊成一块，反而看不出这是主操作。 */
    QPushButton#providerPrimary {
        background:transparent; color:@shell; border:1px solid transparent;
        border-radius:10px; padding:8px 18px 10px 18px; font-size:13px;
    }
    QPushButton#providerPrimary:pressed { padding:8px 18px 10px 18px; }
    QPushButton#providerPrimary:disabled { color:@shell; }
    QPushButton#providerAction:disabled { color:@disabled; }
    QPushButton#providerDisclosure {
        background:transparent; border:1px solid transparent; border-radius:8px; color:@muted; padding:5px 10px; text-align:left;
    }
    QPushButton#providerDisclosure:hover { color:@text; }
    QLabel#providerCatalogState { color:@muted; font-size:13px; }
    QFrame#settingsPreviewPanel { background: transparent; border: none; }
    QFrame#settingsPreviewCard {
        background: @preview; border: 1px solid @preview_border; border-radius: 9px;
    }
    QFrame#settingsTip { background: @panel_end; border: 1px solid @border; border-radius: 8px; }
    QLabel#settingsModelMark {
        background: @selected; color: @text; border-radius: 8px;
        font-size:20px; font-weight: 400;
    }
    QFrame#settingsFooter {
        background: @shell; border-top: 1px solid @border;
        border-bottom-right-radius: 12px; border-bottom-left-radius: 12px;
    }
    QLabel#settingsNavTitle { font-size:21px; font-weight: 700; color: @text; }
    QLabel#settingsHeaderContext { color: @muted; font-size:12px; }
    QLabel#settingsEyebrow {
        font-size:10px; letter-spacing: 1px; color: @muted; font-weight: 400;
    }
    QLabel#settingsPageTitle { font-size:25px; font-weight: 700; color: @text; }
    QLabel#settingsSectionTitle, QLabel#settingsPreviewTitle {
        font-size:14px; font-weight: 400; color: @muted;
    }
    QLabel#settingsNavCaption { color: @muted; font-size:12px; }
    QLineEdit#settingsSearch {
        background: transparent; color: @text; border: 1px solid transparent;
        border-radius: 8px; padding: 7px 10px; font-size:13px;
    }
    /* 左侧分类条是「黑框」的竖边：填 @nav，右下角跟窗框圆角走。
       右缘不画分隔线——黑底上那条 1px 灰线几乎不可见，两侧靠面色差分层
       （参考图就是这样切开的）。 */
    QWidget#settingsTabStrip {
        background: @nav;
        border: none; border-bottom-left-radius: 11px;
    }
    /* 窄窗形态：分类条折到标题栏下面成为一条通栏。左下的圆角必须收回——
       它此刻悬在窗板上方，留着会在左边掏出一道缺口。 */
    QWidget#settingsTabStrip[settingsNavCompact="true"] {
        background: @nav; border: none; border-radius: 0;
    }
    QListWidget#settingsCategories { border: none; background: transparent; outline: none; padding: 0; }
    /* 横排标签：行紧贴文字、左右各留一点内边距，四个分类在 320px 宽里也排得下。 */
    QListWidget#settingsCategories[settingsNavCompact="true"]::item {
        padding: 4px 12px; margin: 0 2px; border-radius: 8px;
    }
    /* 横排标签排不下时的横向滚动条：跟竖条同一套语言（细把手、无箭头）。
       默认的 Fusion 横向滚动条带左右两个方块箭头，压在 32px 的标签行里很扎眼。 */
    QListWidget#settingsCategories QScrollBar:horizontal { background: transparent; height: 8px; margin: 0; }
    QListWidget#settingsCategories QScrollBar::handle:horizontal {
        background: @border; border-radius: 3px; min-width: 24px; margin: 2px 0;
    }
    QListWidget#settingsCategories QScrollBar::handle:horizontal:hover { background: @muted; }
    QListWidget#settingsCategories QScrollBar::add-line:horizontal,
    QListWidget#settingsCategories QScrollBar::sub-line:horizontal { width: 0; border: none; }
    QListWidget#settingsCategories QScrollBar::add-page:horizontal,
    QListWidget#settingsCategories QScrollBar::sub-page:horizontal { background: transparent; }
    QListWidget#settingsCategories::item {
        padding: 4px 10px; margin: 1px 0; border: 1px solid transparent;
        border-radius: 6px; color: @muted;
    }
    QListWidget#settingsCategories::item:selected {
        background: __NAV_SEL_BG__; color: @text; border: 1px solid __NAV_SEL_BORDER__;
    }
    QListWidget#settingsCategories::item:hover:!selected { background: __NAV_HOVER_BG__; color: @sub; }
    QListWidget#settingsCategories::item:focus:!selected { background: __NAV_HOVER_BG__; }
    QTabBar#appearanceTabs::tab {
        background: transparent; color: @muted; padding: 7px 12px;
        border: 1px solid @border;
    }
    QTabBar#appearanceTabs::tab:selected { background: @selected; color: @text; }
    QPushButton {
        background: @field; border: 1px solid @line_strong; border-radius: 8px;
        padding: 6px 12px; color: @text;
    }
    QPushButton:hover { background: @hover; border-color: @preview_border; color: @text; }
    QPushButton:pressed { background: @selected; }
    QPushButton:focus { background: @hover; }
    QPushButton:disabled { color: @disabled; border-color: @line; background: @soft; }
    QPushButton#settingsClose {
        background: transparent; border: none; border-radius:7px; padding: 0;
        font-size:20px; color: @muted;
    }
    QPushButton#settingsClose:hover { background: @hover; color: @text; }
    QPushButton#settingsClose:pressed { background: @selected; }
    QPushButton#settingsReset {
        background: @panel; border: 1px solid @line_strong; border-radius:8px; color: @accent;
        padding: 5px 10px; font-size:12px;
    }
    QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
        background: @panel; color: @text; border: 1px solid @line;
        border-radius: 8px; padding: 5px 9px; min-height: 22px;
    }
    QComboBox:hover, QSpinBox:hover { border-color: @line_strong; }
    /* 内容列里的下拉框跟卡片/输入框用同一套语言：白底 + 1px 浅灰边。
       原来的灰底无边框下拉在白页面上是一块"没画完"的灰条。 */
    QWidget#settingsContentColumn QComboBox {
        background:transparent; border:1px solid transparent; border-radius:10px;
        padding:5px 12px; min-height:26px;
    }
    QComboBox:focus, QSpinBox:focus { background: @field; }
    QCheckBox { color:@text; font-weight:400; spacing:7px; }
    QCheckBox::indicator { width:15px; height:15px; border:1px solid @preview_border; border-radius:3px; background:@panel; }
    QCheckBox::indicator:checked { background:@checked; border-color:@checked; image:url(__CHECK__); }
    QComboBox::drop-down { width:24px; border:none; background:transparent; }
    QComboBox::down-arrow { image:url(__ARROW_DOWN__); width:8px; height:6px; }
    QSpinBox::up-button, QSpinBox::down-button { width:20px; border:0; border-left:1px solid @border; background:transparent; }
    QSpinBox::up-arrow { image:url(__ARROW_UP__); width:8px; height:6px; }
    QSpinBox::down-arrow { image:url(__ARROW_DOWN__); width:8px; height:6px; }
    QScrollArea, QStackedWidget { background: transparent; border: none; }
    /* 设置窗口滚动条 2026-11-03 用户反馈太细（把手只有槽宽减左右边距的 3px）：
       槽加宽到 10px、左右各留 2px，把手 6px，圆角跟着把手半径走。 */
    QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
    QScrollBar::handle:vertical { background: @border; border-radius: 3px; min-height: 30px; margin: 0 2px; }
    QScrollBar::handle:vertical:hover { background: @muted; }
    QScrollBar::handle:vertical:disabled { background: transparent; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
    QScrollArea#modelFormScroll QScrollBar:vertical { width: 12px; }
    QScrollArea#modelFormScroll QScrollBar::handle:vertical { background: @muted; }
    QScrollArea#modelFormScroll { background: transparent; border: none; }
    QScrollArea#modelFormScroll > QWidget > QWidget { background: transparent; }
    QWidget#preferencesHeader, QFrame#preferencesFooter { background: @shell; border:0; border-bottom:1px solid @border; }
    QFrame#preferencesFooter { border-top:1px solid @border; border-bottom:0; }
    QLabel#settingsFeedback { font-size:12px; color:@muted; }
    QLabel#settingsFeedback[feedbackState="ok"] { color:@positive; }
    QLabel#settingsFeedback[feedbackState="fail"] { color:@danger_ink; }
    QPushButton#settingsClearSearch {
        background:transparent; border:1px solid transparent; border-radius:8px;
        color:@text; padding:6px 14px; font-size:13px;
    }
    QListWidget#settingsCategories::item { border:1px solid transparent; border-radius:9px; margin:1px 0; padding:5px 10px; }
    QListWidget#settingsCategories::item:selected { background:@selected; border:1px solid @line; color:@text; }
    QPushButton#settingsPrimary { background:@accent; color:@primary_ink; border:1px solid @accent; padding:5px 18px 7px 18px; }
    QPushButton#settingsPrimary:hover { background:@accent_end; }
    QFrame#preferenceSection { border:0; border-top:1px solid @soft; }
    /* 通用设置与工具页的分区各自成卡片，沿用媒体引擎卡片的圆角细边。 */
    QFrame#preferenceSection[settingsSectionCard="true"] {
        background:transparent; border:1px solid transparent; border-radius:14px;
    }
    QLabel[settingsSectionHeading="true"] { color:@text; font-weight:500; }
    QFrame#typographySpecimen { background:@card; border:1px solid @border; border-radius:14px; }
    QToolTip {
        background: @text; color: @shell; border: none; border-radius: __TIP_RADIUS__px;
        padding: __TIP_PAD_TOP__px __TIP_PAD_X__px __TIP_PAD_BOTTOM__px __TIP_PAD_X__px; font-size:__TIP_SIZE__px;
    }
    /* ── 多模态生成引擎：状态卡片 + 内联抽屉 ──────────────────────────
       两张引擎卡片沿用提供商卡片的语言（白底、@line_strong 1px 边、圆角 14），
       收起时只有一行摘要；展开的抽屉用 @wash 淡灰，把白底字段衬出来。 */
    QFrame#comfyuiImageSettings, QFrame#comfyuiVideoSettings {
        background:transparent; border:1px solid transparent; border-radius:14px;
    }
    QFrame#mediaEngineDrawer {
        background:@wash; border:none; border-top:1px solid @line;
        border-bottom-left-radius:13px; border-bottom-right-radius:13px;
    }
    QFrame#settingsDoctorReport {
        background:transparent; border:1px solid transparent; border-radius:10px;
    }
    QLabel#settingsDoctorText { color:@muted; font-size:12px; }
    QPlainTextEdit#settingsCustomInstructions, QPlainTextEdit#settingsProjectRulesEdit {
        background:@panel; color:@text; border:1px solid @line; border-radius:10px;
        padding:8px 10px; font-size:13px;
    }
    QPlainTextEdit#settingsCustomInstructions:focus, QPlainTextEdit#settingsProjectRulesEdit:focus {
        border-color:@border_strong; background:@field;
    }
    QFrame#permRuleItem, QFrame#memoryItemRow, QFrame#trustedDirItem {
        background:@wash; border:none; border-radius:9px;
    }
    QFrame#permRuleItem:hover, QFrame#memoryItemRow:hover, QFrame#trustedDirItem:hover {
        background:@hover;
    }
    QLabel#settingsKeycap {
        background:@wash; color:@ink_soft; border:1px solid @line;
        border-radius:6px; padding:2px 8px; font-size:12px;
    }
    QPushButton[quietDangerAction="true"] {
        background:transparent; border:none; border-radius:8px;
        color:@muted; padding:4px 10px; font-size:12px;
    }
    QPushButton[quietDangerAction="true"]:hover { color:@danger_ink; }
    QLabel#permEffectAllow {
        color:@positive; background:@success_bg; border-radius:6px; padding:2px 8px; font-size:11px;
    }
    QLabel#permEffectDeny {
        color:@danger_ink; background:@danger_bg; border-radius:6px; padding:2px 8px; font-size:11px;
    }
    QLabel#memoryScopePill {
        color:@muted; background:@panel; border-radius:6px; padding:2px 8px; font-size:11px;
    }
    QLabel#mediaEngineSectionTitle { color:@muted; font-size:13px; font-weight:500; }
    QLabel#mediaEngineTitle { color:@text; font-size:15px; font-weight:500; }
    /* 方式徽标 / 复用徽标：胶囊底 + 1px 边，压在白卡片上是一层很淡的灰。 */
    QLabel#mediaEngineBadge {
        background:transparent; color:@sub; border:1px solid transparent; border-radius:7px;
        padding:0px 8px 2px 8px; font-size:12px;
    }
    QLabel#mediaEngineShare {
        background:@accent_soft; color:@accent; border:1px solid @accent_soft;
        border-radius:7px; padding:0px 8px 2px 8px; font-size:12px;
    }
    QLabel#mediaEngineState { color:@muted; font-size:12px; }
    QLabel#mediaEngineState[mediaTone="ok"] { color:@positive; }
    QLabel#mediaEngineState[mediaTone="warn"] { color:@warning; }
    QLabel#mediaEngineState[mediaTone="fail"] { color:@danger_ink; }
    QLabel#mediaEngineSeparator { color:@disabled; font-size:12px; }
    /* 摘要行里的地址：字号退一档、颜色退一档，但字族跟设置页其余文字一致——
       设置页只允许一套正文字族（test_settings_theme_consistency 守着）。 */
    QLabel#mediaEngineAddress { color:@muted; font-size:12px; }
    QLabel#mediaEngineLatency { color:@muted; font-size:12px; }
    /* 卡片操作沿用提供商「编辑」的细描边按钮；「导入工作流」是自动推断失败时的
       出口，跟「测速」同一档视觉重量，不能抢过主按钮。 */
    QPushButton#mediaEnginePing, QPushButton#mediaEngineImport {
        background:transparent; border:1px solid transparent; border-radius:8px;
        color:@muted; padding:0 10px 2px 10px; font-size:13px;
    }
    QPushButton#mediaEnginePing:hover, QPushButton#mediaEngineImport:hover {
        color:@text;
    }
    QPushButton#mediaEnginePing:disabled { color:@disabled; }
    QPushButton#mediaEngineToggle {
        background:transparent; border:1px solid transparent; border-radius:9px;
        color:@text; padding:0 26px 0 14px; font-size:13px;
    }
    /* 地址输入组：输入框与「连接并保存」是一整块。按钮贴在右端、只圆右边两角，
       收起态看上去就是"地址 + 保存"一个控件。 */
    QFrame#mediaEngineEndpoint {
        background:transparent; border:1px solid transparent; border-radius:10px;
    }
    QFrame#mediaEngineEndpoint QLineEdit {
        background:transparent; border:none; border-radius:0;
        padding:0 12px; min-height:34px; font-size:13px; color:@text;
    }
    QFrame#mediaEngineEndpoint QLineEdit:disabled { color:@muted; }
    QPushButton#mediaEngineConnect {
        background:@text; color:@shell; border:none; padding:0 16px;
        border-top-right-radius:9px; border-bottom-right-radius:9px;
        font-size:13px; min-height:36px;
    }
    QPushButton#mediaEngineConnect:hover { background:@sub; }
    QPushButton#mediaEngineConnect:pressed { background:@muted; }
    QPushButton#mediaEngineConnect:disabled { background:@disabled; color:@shell; }
    /* 抽屉里的下拉与输入组同一高度，并排时底边才对得上。 */
    QWidget#mediaEngineDrawer QComboBox { min-height:34px; padding:0 12px; }
    QCheckBox#mediaEngineSync { color:@sub; font-size:13px; spacing:7px; }
    /* ── MCP 服务详情、筛选胶囊、协议徽标与添加表单 ── */
    QWidget#mcpFilterTabs { background:transparent; border:1px solid transparent; border-radius:10px; }
    QPushButton#mcpFilterTab {
        background:transparent; border:1px solid transparent; border-radius:8px;
        color:@muted; padding:4px 12px; font-size:12px;
    }
    QPushButton#mcpFilterTab:checked { color:@text; }
    QPushButton#mcpFilterTab:hover:!checked { color:@text; }
    QLabel#mcpProtoBadge {
        background:transparent; color:@muted; border:1px solid transparent; border-radius:6px;
        padding:0px 6px 1px 6px; font-size:11px;
    }
    QPushButton#mcpExpandMore {
        background:transparent; border:none; color:@muted; padding:8px 0 4px 0;
        font-size:12px; text-align:center;
    }
    QPushButton#mcpExpandMore:hover { color:@text; }
    QFrame[mcpDetailCard="true"], QFrame#mcpAddForm {
        background:transparent; border:1px solid transparent; border-radius:10px;
    }
    QFrame[mcpDetailDivider="true"] { background:@line; border:none; }
    QLabel[mcpMetaKey="true"] { color:@muted; font-size:12px; }
    QLabel[mcpMetaValue="true"] { color:@sub; font-size:12px; }
    QLabel[mcpFieldLabel="true"] { color:@sub; font-size:13px; }
    QFrame#mcpAddForm QLineEdit, QFrame#mcpAddForm QComboBox, QFrame#mcpAddForm QPlainTextEdit {
        background:transparent; color:@text; border:1px solid transparent;
        border-radius:9px; padding:7px 11px; font-size:13px;
    }
    QLabel#mcpAddError {
        background:@danger_bg; color:@danger; border-radius:8px;
        padding:6px 10px; font-size:12px;
    }
    QPushButton#mcpAddSave {
        background:transparent; color:@shell; border:1px solid transparent;
        border-radius:9px; padding:7px 16px; font-size:13px;
    }
    """
    from codepulse.font_catalog import UI_FONT_STACK_CSS
    from codepulse.desktop import ASSETS
    assets = ASSETS
    sheet = sheet.replace("__ARROW_DOWN__", (assets / "scroll-down.svg").as_posix())
    sheet = sheet.replace("__ARROW_UP__", (assets / "scroll-up.svg").as_posix())
    sheet = sheet.replace("__UI_FONT_STACK_CSS__", UI_FONT_STACK_CSS)
    sheet = sheet.replace('__CHECK__', (assets / 'field-check.svg').as_posix())
    sheet = sheet.replace("__TIP_RADIUS__", str(TOOLTIP_RADIUS))
    sheet = sheet.replace("__TIP_PAD_TOP__", str(TOOLTIP_PADDING_TOP))
    sheet = sheet.replace("__TIP_PAD_BOTTOM__", str(TOOLTIP_PADDING_BOTTOM))
    sheet = sheet.replace("__TIP_PAD_X__", str(TOOLTIP_PADDING_X))
    sheet = sheet.replace("__TIP_SIZE__", str(TOOLTIP_FONT_SIZE))
    is_dark_sheet = QColor(p["page"]).lightness() < 128
    sheet = sheet.replace("__NAV_SEL_BG__", "#303030" if is_dark_sheet else "#e8e8e8")
    sheet = sheet.replace("__NAV_SEL_BORDER__", "#3e3e3e" if is_dark_sheet else "#d6d6d6")
    sheet = sheet.replace("__NAV_HOVER_BG__", "#1e1e1e" if is_dark_sheet else "#f4f4f4")
    for key in sorted(p, key=len, reverse=True):
        sheet = sheet.replace("@" + key, p[key])
    return sheet


STYLE = stylesheet(LIGHT_PALETTE)


def _is_chat_preview(widget):
    while widget is not None:
        if widget.objectName() == "appearancePreview":
            return True
        widget = widget.parentWidget()
    return False


_TOKEN_ROLES = {
    "ink": "text", "ink_soft": "sub", "muted": "muted", "faint": "mono",
    "border": "border", "border_strong": "preview_border", "hairline": "soft",
    "line": "line", "line_strong": "line_strong", "live": "live",
    "danger_ink": "danger_ink", "wash": "wash",
    "accent": "accent", "accent_strong": "accent_end", "accent_soft": "accent_soft",
    "sheet": "panel", "sheet_alt": "panel_end", "field": "field",
    "hover": "hover", "selected": "selected", "focus": "focus",
    "canvas": "panel", "positive": "success", "positive_soft": "success_bg",
    "warning": "warning", "warning_soft": "warning_soft",
    "danger": "danger", "danger_soft": "danger_bg", "white": "panel",
    "page": "page", "topbar": "shell", "sidebar": "nav",
}


def adapt_sheet(template, p, *, heading=False):
    """Translate existing local field/label styles without altering chat colors."""
    text_colors = {LIGHT_INK, "#202124", "#263b33", "#414a56", "#17364f", "#28425f", "#1d4a22", "#344152"}
    muted_colors = {LIGHT_MUTED, "#626970", "#9aa3ae", "#67717e", "#515b68", "#6b7871"}
    borders = {"#d3dae2", "#c3cbd6", "#e1e5ea", "#e4e7ea", "#dadfd8", "#cdd5ca", "#dce4ed", "#e0e4ea", "#d7dde5"}
    accents = {"#356c60", "#334d6e", "#253b55", "#2f74e0", "#3b82f6", "#79afe5", "#85add4",
               "#617790", "#70849d", "#7fa8d8", "#a9bcd4", "#a9bcd4", "#8db7e1"}
    def replace(match):
        value = match.group().lower()
        if value in text_colors:
            return p["text"]
        if value in muted_colors:
            return p["muted"]
        if value in borders:
            return p["border"]
        if value in accents:
            return p["accent"]
        if value in {"#e2edfb", "#e4e8ee", "#e8efe8"}:
            return p["selected"]
        if value in {"#f1f6fc", "#eceff3", "#f2f5ef"}:
            return p["hover"]
        if value in {"#17364f", "#253b55", "#285749"}:
            return p["text"]
        if value in {"#edf2ee", "#edf1e9"}:
            return p["success_bg"]
        if value == "#42624c":
            return p["success"]
        color = QColor(value)
        if color.isValid() and color.lightness() > 210:
            return p["field"]
        return value
    translated = re.sub(r"#[0-9a-fA-F]{6}\b", replace, template)
    if not heading:
        translated = re.sub(r'font-weight\s*:\s*(?:\d+|bold|normal)', 'font-weight:400', translated)
    return re.sub(r"@([a-z_]+)",
                  lambda match: p.get(_TOKEN_ROLES.get(match.group(1), ""), theme.token(match.group(1), match.group(0))),
                  translated)


def style_combo_popups(root):
    """把 root 子树里所有下拉框的**弹出列表**也贴成当前档配色。

    闭合态由 `_combo_style()` 管，弹层不行：Qt 把弹层做成独立的顶层窗口
    （``QComboBoxPrivateContainer``），它自带一套浅色 palette，父控件的样式表
    选择器（``QComboBox QFrame`` / ``> QFrame`` 都试过）打不中它，只有直接贴在
    它自己身上的样式才生效。所以这里单独贴一次；列表项配色仍由
    ``QComboBox QAbstractItemView`` 那条规则负责（那条是能命中的）。
    """
    from PySide6.QtWidgets import QComboBox

    p = palette()
    sheet = (
        f"background: {p['field']}; border: 1px solid {p['border']}; border-radius: 14px;"
    )
    for combo in root.findChildren(QComboBox):
        combo.view().window().setStyleSheet(sheet)


def refresh_surface(root):
    """Called after app theme refresh, including system appearance changes."""
    global _PALETTE_EPOCH, _FAST_PALETTE_KEY, _FAST_PALETTE_VALUE
    _PALETTE_EPOCH += 1
    _FAST_PALETTE_KEY = None
    _FAST_PALETTE_VALUE = None
    p = palette()
    if root.property(ROOT_PROPERTY):
        root.setStyleSheet(stylesheet(p))
    for widget in (root, *root.findChildren(QWidget)):
        widget.setProperty(theme.LIGHT_ISLAND_PROPERTY, False)
        widget.setProperty("lightIsland", False)
        widget.setProperty("_codepulseLightSurface", False)
        if _is_chat_preview(widget):
            continue
        template = widget.property(theme.STYLE_TEMPLATE_PROPERTY)
        if template and not widget.property(ROOT_PROPERTY):
            widget.setStyleSheet(adapt_sheet(template, p, heading=bool(
                widget.property('settingsPageHeading') or widget.property('settingsWeight'))))
        elif widget is not root and widget.property(ROOT_PROPERTY):
            # 嵌套的设置面（模型表单弹窗自己也带 ROOT_PROPERTY）不会走到上面那
            # 条分支——它的模板被 finish_surface 清空了。漏掉这一步，切主题后
            # 弹窗内部控件翻档了、窗框/边框还停在旧档（实测仍含旧 shell 色）。
            widget.setStyleSheet(stylesheet(p))
        widget.update()
    qp = root.palette()
    for role, key in ((QPalette.ColorRole.Text, "text"), (QPalette.ColorRole.WindowText, "text"),
                      (QPalette.ColorRole.Base, "field"), (QPalette.ColorRole.Window, "shell"),
                      (QPalette.ColorRole.PlaceholderText, "muted"),
                      (QPalette.ColorRole.Highlight, "text_selection"),
                      (QPalette.ColorRole.HighlightedText, "text_selection_ink")):
        qp.setColor(role, QColor(p[key]))
    root.setPalette(qp)
    preview = getattr(root, "_settings_palette_changed", None)
    if callable(preview):
        preview()
    style_combo_popups(root)
    root.update()


_TRACKED_ANCESTORS = (
    "providerInlineHost",
    "providerModelDetail",
    "mediaEngineEndpoint",
    "providerModelRow",
    "providerEditor",
    "mcpAddForm",
    "settingsContentColumn",
)


def _cached_ancestors(widget: QWidget) -> frozenset[str]:
    parent = widget.parentWidget()
    parent_id = id(parent) if parent is not None else 0
    cached = widget.property("_crispAncestors")
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == parent_id:
        return cached[1]
    found: set[str] = set()
    targets = set(_TRACKED_ANCESTORS)
    cur = parent
    while cur is not None and targets:
        cur_name = cur.objectName()
        if cur_name in targets:
            found.add(cur_name)
            targets.discard(cur_name)
        cur = cur.parentWidget()
    frozen = frozenset(found)
    widget.setProperty("_crispAncestors", (parent_id, frozen))
    return frozen


def _has_ancestor(widget: QWidget, object_name: str) -> bool:
    if object_name in _TRACKED_ANCESTORS:
        return object_name in _cached_ancestors(widget)
    parent = widget.parentWidget()
    while parent is not None:
        if parent.objectName() == object_name:
            return True
        parent = parent.parentWidget()
    return False


def _crisp_surface_spec(widget: QWidget, p: dict[str, str]):
    """返回需要用 `theme.paint_surface` 替代 QSS 1px 描边的控件规格 `(radius, fill, border)`。

    Qt QSS 的 `border: 1px solid` 在 150% 缩放下会画成 1.5 物理像素，导致上/左偏细、
    下/右发虚且圆角毛糙；改用设备像素对齐的 `OddEvenFill` 1px 环后四边均匀锐利。
    """
    name = widget.objectName()
    if isinstance(widget, QFrame):
        if name == "preferenceSection" and widget.property("settingsSectionCard"):
            return 14, p["card"], p["line"]
        if name == "providerCard":
            return 14, p["card"], p["faint"] if widget.underMouse() else p["line_strong"]
        if name in {"comfyuiImageSettings", "comfyuiVideoSettings"}:
            return 14, p["card"], p["line_strong"]
        if name == "profileAccountCard":
            fill = p["wash"] if widget.property("profileSignedIn") else p["sheet"]
            return 16, fill, p["border_strong"]
        if name == "providerInlineHost":
            return 16, p["wash"], p["line_strong"]
        if name == "providerEditor":
            if widget.property("providerForm") != "dialog" and not _has_ancestor(widget, "providerInlineHost"):
                return 14, p["card"], p["border"]
            return None
        if name == "providerModelRow":
            return 12, None, p["line"]
        if name == "mediaEngineEndpoint":
            fill = p["wash"] if widget.property("inherited") else p["panel"]
            border = p["focus"] if widget.property("focused") else p["line"]
            return 10, fill, border
        if widget.property("mcpDetailCard") or name == "mcpAddForm" or name == "settingsDoctorReport":
            return 10, p["preview"], p["line"]
        return None

    if isinstance(widget, QLabel):
        if name == "mediaEngineBadge":
            return 7, p["wash"], p["line"]
        if name == "mcpProtoBadge":
            return 6, p["wash"], p["line"]
        if name == "providerCatalogEmpty":
            return 10, None, p["preview_border"]
        return None

    hovered = widget.underMouse()
    pressed = isinstance(widget, QAbstractButton) and widget.isDown()
    checked = isinstance(widget, QAbstractButton) and widget.isChecked()
    disabled = not widget.isEnabled()
    focused = widget.hasFocus()

    if isinstance(widget, QPushButton):
        if name in {"settingsClose", "mediaEngineConnect"}:
            return None
        if widget.property("quietDangerAction"):
            return (8, p["danger_bg"], None) if hovered else None
        if widget.property("dangerAction"):
            return 9, p["danger_bg"] if hovered else p["wash"], p["danger"] if hovered else p["line"]
        if name == "providerEdit":
            return 9, p["hover"] if hovered else p["panel"], p["faint"] if hovered else p["border_strong"]
        if name == "providerDelete":
            border = p["border"] if disabled else (p["faint"] if hovered else p["border_strong"])
            fill = p["danger_bg"] if (not disabled and hovered) else p["panel"]
            return 8, fill, border
        if name == "providerAddRow":
            return 14, p["hover"] if hovered else None, p["faint"] if hovered else p["border_strong"]
        if name in {"mediaEnginePing", "mediaEngineImport"}:
            border = p["border"] if disabled else p["border_strong"]
            return 8, p["hover"] if (not disabled and hovered) else p["panel"], border
        if name == "mediaEngineToggle":
            return 9, p["hover"] if hovered else p["panel"], p["faint"] if hovered else p["border_strong"]
        if name in {"profileEditButton", "profileSignInButton"}:
            fill = p["selected"] if pressed else (p["hover"] if hovered else p["sheet"])
            border = p["focus"] if focused else (p["line_strong"] if hovered else p["border_strong"])
            return 8, fill, border
        if widget.property("settingsActionButton"):
            if disabled:
                return 9, p["wash"], p["line"]
            return 9, p["hover"] if hovered else p["wash"], p["line_strong"] if hovered else p["line"]
        if name in {
                "providerAction", "providerRevealKey", "settingsOpenThemeConfig",
                "settingsProjectPermissionPolicy", "settingsProjectConfigTrust",
                "settingsProjectMcpTrust", "mcpTestAll",
                "settingsOpenShortcuts", "settingsToolsResetDefaults",
                "settingsProjectRulesSave", "settingsPermRuleAdd", "settingsTrustedDirAdd"}:
            if disabled:
                return 10, p["wash"], p["line"]
            return 10, p["hover"] if hovered else p["panel"], p["border_strong"]
        if name == "mcpFilterTab":
            if checked:
                return 8, p["panel"], p["border_strong"]
            if hovered:
                return 8, p["hover"], None
            return None
        if name == "settingsSegmentOption":
            if checked:
                active_fill = p["selected"] if theme.is_dark() else p["panel"]
                active_border = p["border_strong"] if theme.is_dark() else p["line_strong"]
                return 7, active_fill, active_border
            if hovered:
                return 7, p["hover"], None
            return None
        if name == "providerPrimary":
            color = p["disabled"] if disabled else (p["muted"] if pressed else (p["sub"] if hovered else p["text"]))
            return 10, color, color
        if name == "mcpAddSave":
            color = p["disabled"] if disabled else (p["muted"] if pressed else (p["sub"] if hovered else p["text"]))
            return 9, color, color
        if name in {"providerDisclosure", "providerSectionToggle", "providerLink"}:
            border = p["border"] if disabled else p["border_strong"]
            return 8, p["hover"] if (not disabled and hovered) else p["panel"], border
        if name == "providerTokenPreset":
            radius = 7 if _has_ancestor(widget, "providerModelDetail") else 8
            fill = p["selected"] if checked else (p["hover"] if hovered else p["panel"])
            return radius, fill, p["border_strong"]
        if name == "providerMode":
            if checked:
                return 8, p["panel"], p["border_strong"]
            if hovered:
                return 8, p["hover"], None
            return None
        if name == "providerModelMore":
            return 6, p["hover"] if hovered else p["panel"], p["border_strong"]
        if name == "providerModelRemove":
            return 6, p["danger_bg"] if hovered else p["panel"], p["danger"] if hovered else p["border_strong"]
        if name == "providerAddModel":
            return 10, p["hover"] if hovered else p["panel"], p["preview_border"] if hovered else p["border"]
        if name == "settingsClearSearch":
            return 8, p["hover"] if hovered else p["panel"], p["faint"] if hovered else p["border_strong"]
        return None

    if name in {"providerModeTabs", "mcpFilterTabs"}:
        return 10, p["selected"], p["line"]

    if isinstance(widget, QLineEdit):
        if isinstance(widget.parentWidget(), QComboBox) or _has_ancestor(widget, "mediaEngineEndpoint"):
            return None
        if name == "settingsSearch":
            return 8, p["panel"] if focused else p["card"], p["focus"] if focused else p["border"]
        if _has_ancestor(widget, "providerModelRow"):
            return 8, p["panel"], p["focus"] if focused else (p["line_strong"] if hovered else p["line"])
        if _has_ancestor(widget, "providerEditor"):
            return 10, p["panel"], p["focus"] if focused else (p["line_strong"] if hovered else p["line"])
        if _has_ancestor(widget, "mcpAddForm"):
            return 9, p["panel"], p["focus"] if focused else (p["line_strong"] if hovered else p["line"])
        return None

    if isinstance(widget, QComboBox):
        if type(widget).__name__ in {"UnitChoice", "FontSizeChoice", "GlassOpacityChoice", "ScrollbarWidthChoice"}:
            return None
        if _has_ancestor(widget, "providerEditor"):
            return 10, p["panel"], p["focus"] if focused else (p["line_strong"] if hovered else p["line"])
        if _has_ancestor(widget, "mcpAddForm"):
            return 9, p["panel"], p["focus"] if focused else (p["line_strong"] if hovered else p["line"])
        if _has_ancestor(widget, "settingsContentColumn"):
            return 10, p["panel"], p["focus"] if focused else (p["line_strong"] if hovered else p["line"])
        return None

    if isinstance(widget, QPlainTextEdit) and _has_ancestor(widget, "mcpAddForm"):
        return 9, p["panel"], p["focus"] if focused else (p["line_strong"] if hovered else p["line"])

    return None


class _CrispSurfaceFilter(QObject):
    """在 QSS 透明边框下绘制设备像素对齐的圆角底色与 1px 同心环描边。"""

    def eventFilter(self, watched, event):
        if event.type() != QEvent.Type.Paint:
            return False
        if isinstance(watched, QWidget):
            spec = _crisp_surface_spec(watched, _fast_palette())
            if spec is not None:
                radius, fill, border = spec
                with QPainter(watched) as painter:
                    theme.paint_surface(painter, watched.rect(), radius, fill=fill, border=border)
        return False


_CRISP_SURFACE_FILTER: _CrispSurfaceFilter | None = None


def _crisp_filter() -> _CrispSurfaceFilter:
    global _CRISP_SURFACE_FILTER
    if _CRISP_SURFACE_FILTER is None or not isValid(_CRISP_SURFACE_FILTER):
        _CRISP_SURFACE_FILTER = _CrispSurfaceFilter(QApplication.instance())
    return _CRISP_SURFACE_FILTER


def bind_crisp_surfaces(root: QWidget) -> None:
    """为指定子树中匹配规则的圆角控件挂载 1px 设备像素对齐描边。"""
    p = _fast_palette()
    surface_filter = _crisp_filter()
    for widget in (root, *root.findChildren(QWidget)):
        if _is_chat_preview(widget) or widget.property("_crispSurfaceBound"):
            continue
        if _crisp_surface_spec(widget, p) is not None or widget.objectName() in {"providerEditor", "providerMode", "mcpFilterTab"}:
            _cached_ancestors(widget)
            widget.setProperty("_crispSurfaceBound", True)
            widget.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
            widget.installEventFilter(surface_filter)


def finish_surface(root: QWidget, *, sheet=False):
    if sheet or root.objectName() == "settingsPage":
        root.setProperty(ROOT_PROPERTY, True)
        root.setProperty(theme.STYLE_TEMPLATE_PROPERTY, None)
    bind_crisp_surfaces(root)
    for widget in (root, *root.findChildren(QWidget)):
        if _is_chat_preview(widget):
            continue
        if widget.property("settingsFontSample"):
            widget.setProperty("settingsTypography", False)
            continue
        previous = widget.font()
        # Technical editors keep their explicit monospace family.
        if previous.fixedPitch():
            widget.setProperty("settingsTypography", False)
            continue
        widget.setProperty("settingsTypography", True)
        # Controls use native Medium; headings use the bundled Bold face.
        from codepulse.font_catalog import UI_FONT_STACK
        from codepulse.desktop.theme.desktop_typography import load_bundled_fonts
        load_bundled_fonts()
        font = QFont(UI_FONT_STACK[0])
        font.setFamilies(list(UI_FONT_STACK))
        from codepulse.desktop.theme.desktop_typography import apply_font_weight
        declared = widget.property('settingsWeight')
        if declared:
            weight = int(declared)
        else:
            weight = 700 if widget.property('settingsPageHeading') else 500
        apply_font_weight(font, weight)
        if previous.pixelSize() > 0:
            font.setPixelSize(previous.pixelSize())
        else:
            font.setPointSizeF(previous.pointSizeF())
        font.setStyleStrategy(QFont.StyleStrategy.PreferOutline | QFont.StyleStrategy.PreferAntialias)
        widget.setFont(font)
        if isinstance(widget, QPushButton):
            widget.setProperty("settingsControl", True)
            if widget.maximumHeight() >= 30:
                widget.setMinimumHeight(max(30, widget.minimumHeight()))
    refresh_surface(root)


theme.register_surface_refresher(ROOT_PROPERTY, refresh_surface)
