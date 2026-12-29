"""A reviewable, revision-bound approval for repository permission files.

2026-11-02 用户截图反馈「整体太大了」，这里按**紧凑弹窗**的口径重做：

* 宽度 620 → 470，高度不再写死 430，而是由内容算出来（`totalHeightForWidth`）；
* 字号整体下移一档（标题 15 / 正文 13 / 元信息 11 / 规则 12），字重按信息层级
  分开（标题 600、正文 400、元信息与动作 500），并补上正字距；
* 规则框高度跟着规则条数走（2~6 行），不再是一块 180px 的空面板；
* 底部三个动作换成 `LiquidButton` 的 formPrimary / formGhost / formDanger 三档，
  和项目里其它紧凑弹窗（重命名、编辑项目）共用同一套按钮语义。

字排一律走样式表而不是 `QFont`：`GlassDialog` 给整个子树压了一条
`QWidget { font-family; font-size; font-weight }`（见 `glass/surface.py` 的 STYLE），
子控件用 `setFont()` 设的字族和字重会被这条规则盖掉——只设字号时字族会退回
界面正文那族，等宽内容就不是等宽了。字距（`letter-spacing`）只有样式表这一条
可靠通路，`QFont.setLetterSpacing` 同样会被父级规则冲掉。

尺寸统一走 `ui_px`，跟随用户界面字号缩放；颜色一律取语义 token，浅深两档都成立。
"""
from __future__ import annotations

import html

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetricsF, QTextBlockFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QSizePolicy, QTextEdit, QVBoxLayout,
)

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_ui import MONO_STACK, font_css, ui_font
from codepulse.glass.controls import LiquidButton
from codepulse.glass.dialog import GlassDialog, ModalScrim, responsive_dialog_width

POLICY_NOTE = ("未信任时只有拒绝规则生效。信任后，下列允许规则和额外目录才会生效；"
               "规则允许的命令使用当前系统账号执行，不是系统级隔离。配置改动后需重新确认。")
EMPTY_SUMMARY = "当前配置没有扩权规则。"

DIALOG_WIDTH = 470
MARGIN_X = 20
MARGIN_TOP = 16
MARGIN_BOTTOM = 14

TITLE_SIZE = 15
BODY_SIZE = 13
LABEL_SIZE = 12
CODE_SIZE = 12
ACTION_SIZE = 13

TITLE_TO_BODY = 8
BODY_TO_LABEL = 14
LABEL_TO_PATH = 4
PATH_TO_CODE = 8
CODE_TO_ACTIONS = 16

PATH_HEIGHT = 18
CLOSE_SIZE = 24
ACTION_HEIGHT = 32
ACTION_PADDING = 14

CODE_PADDING = 10
CODE_RADIUS = 8
# 代码面板的行距：Qt 的 `setLineHeight` 量的是"行盒 × 倍数"，1.5 落在 12px 等宽字
# 上约 21px 一行，读 yaml 正好；正文同理，折算方式见 :func:`_leading_percent`。
CODE_LEADING = 1.5
BODY_LEADING = 1.55
CODE_MIN_LINES = 2
CODE_MAX_LINES = 6


def _font_qss(size, *, weight=400, color="ink", tracking=0.0, mono=False) -> str:
    """一条完整的字体声明。

    字族/字号/字重必须**一起**写在样式表里：少写哪个，`GlassDialog` 压下来的
    `QWidget` 规则就接手哪个，等宽内容会悄悄变回正文那族。
    """
    family = font_css(MONO_STACK) if mono else font_css()
    spacing = f" letter-spacing:{tracking}px;" if tracking else ""
    return (f"color:@{color}; font-family:{family}; font-size:{size}px;"
            f" font-weight:{weight};{spacing} background:transparent;")


def _leading_percent(font, leading: float) -> int:
    """CSS 语义的行距倍数 → Qt 富文本 `line-height` 百分比。

    两者量的不是同一根尺子：CSS 的 `line-height:1.55` 是**字号**的倍数，Qt 的
    `line-height:155%` 却是**行盒**（CJK 字体里约 1.3 × 字号）的倍数。照搬 155%
    会得到接近 2 倍字号的稀疏排版，所以这里按实测行盒折算回去。
    """
    spacing = QFontMetricsF(font).lineSpacing()
    size = font.pixelSize()
    if spacing <= 0 or size <= 0:
        return 100
    return round(leading * size * 100 / spacing)


class _PathLabel(QLabel):
    """单行路径：中段省略，保住盘符开头与文件名结尾，悬停看全路径。"""

    def __init__(self, path, parent=None):
        super().__init__(parent)
        self._full = str(path)
        self.setTextFormat(Qt.TextFormat.PlainText)
        # 水平方向不参与尺寸协商：路径再长也不许把弹窗撑宽，交给 resizeEvent 省略。
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(max(ui_px(PATH_HEIGHT), self.fontMetrics().height()))
        self.setText(self._full)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        metrics = QFontMetricsF(self.font())
        elided = metrics.elidedText(
            self._full, Qt.TextElideMode.ElideMiddle, max(40, self.width()))
        self.setText(elided)
        self.setToolTip(self._full if elided != self._full else "")


class PermissionConfigDialog(GlassDialog):
    corner_radius = 14

    def __init__(self, parent, rules, policy):
        super().__init__(parent)
        self.setWindowTitle("项目权限配置")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._scrim = None
        # 不用 setModal：调用方走 `open()`，Qt 自己会把模态设成 WindowModal。
        self.rules, self.policy = rules, policy

        layout = QVBoxLayout(self)
        layout.setContentsMargins(ui_px(MARGIN_X), ui_px(MARGIN_TOP),
                                  ui_px(MARGIN_X), ui_px(MARGIN_BOTTOM))
        # 间距全部由 addSpacing 明写：标题/说明/元信息/规则/动作条各有各的呼吸，
        # 一个统一的 spacing 会让"说明 → 路径"和"路径 → 规则框"看起来一样近。
        layout.setSpacing(0)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(ui_px(8))
        title = QLabel("确认项目权限配置")
        # 字重必须落在字族真实拥有的那档上：Noto Sans SC 只有 Regular/Medium/Bold，
        # 600 会被匹配回 Regular（截图里标题和正文一样轻）。700 才是原生 Bold 面。
        theme.style_widget(title, _font_qss(TITLE_SIZE, weight=700))
        header.addWidget(title)
        header.addStretch(1)
        self.close_button = QPushButton("×", self)
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_button.setFixedSize(ui_px(CLOSE_SIZE), ui_px(CLOSE_SIZE))
        self.close_button.setToolTip("关闭")
        theme.style_widget(self.close_button,
            "QPushButton { background:transparent; border:0; border-radius:6px;"
            " color:@muted; font-size:13px; padding:0; }"
            "QPushButton:hover { background:@hover; color:@ink; }")
        self.close_button.clicked.connect(self.reject)
        header.addWidget(self.close_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header)

        description = QLabel()
        description.setTextFormat(Qt.TextFormat.RichText)
        description.setWordWrap(True)
        # 行距按**字号**写：Qt 的 line-height 百分比量的是行盒，先折算一次。
        description.setText(
            f'<div style="line-height:{self._body_leading()}%">{html.escape(POLICY_NOTE)}</div>')
        theme.style_widget(description, _font_qss(BODY_SIZE, color="ink_soft"))
        layout.addSpacing(ui_px(TITLE_TO_BODY))
        layout.addWidget(description)

        # 路径是"这条配置在哪"，属于元信息：给它一行小标签，别让一串反斜杠
        # 直接顶在正文下面，读成第三段说明。
        label = QLabel("权限文件")
        theme.style_widget(label, _font_qss(LABEL_SIZE, weight=500, color="muted"))
        layout.addSpacing(ui_px(BODY_TO_LABEL))
        layout.addWidget(label)

        self.path_label = _PathLabel(policy.path)
        theme.style_widget(self.path_label,
            _font_qss(LABEL_SIZE, weight=500, color="ink_soft"))
        layout.addSpacing(ui_px(LABEL_TO_PATH))
        layout.addWidget(self.path_label)

        self.details = QTextEdit()
        self.details.setReadOnly(True)
        # 内容永远是纯文本：摘要来自 yaml，不能让一个 `<b>` 变成标签。
        self.details.setAcceptRichText(False)
        self.details.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.details.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.details.setPlainText(policy.summary or EMPTY_SUMMARY)
        # 文档自带 4px margin，会和样式表的 padding 叠成双层留白，并且让按 0 margin
        # 量出来的行高多出 8px——刚好把面板撑出一条滚动条。
        self.details.document().setDocumentMargin(0)
        self._apply_code_leading(self.details.document())
        code_pad = ui_px(CODE_PADDING)
        theme.style_widget(self.details,
            "QTextEdit { background:@field; color:@ink; border:1px solid @border;"
            f" border-radius:{CODE_RADIUS}px; padding:{code_pad}px;"
            f" font-family:{font_css(MONO_STACK)}; font-size:{CODE_SIZE}px;"
            " font-weight:500; }")
        layout.addSpacing(ui_px(PATH_TO_CODE))
        layout.addWidget(self.details)

        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        theme.style_widget(self.error, _font_qss(12, color="danger"))
        self.error.hide()
        layout.addWidget(self.error)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(ui_px(8))
        approved = policy.scope in rules.trust.approvals()
        self.revoke_button = self._action("撤销此配置授权", "danger", self._revoke)
        self.revoke_button.setEnabled(approved)
        self.revoke_button.setVisible(approved)
        actions.addWidget(self.revoke_button)
        actions.addStretch(1)
        self.cancel_button = self._action("取消", "ghost", self.reject)
        actions.addWidget(self.cancel_button)
        self.trust_button = self._action("信任上述配置", "primary", self._trust)
        self.trust_button.setEnabled(policy.pending)
        actions.addWidget(self.trust_button)
        layout.addSpacing(ui_px(CODE_TO_ACTIONS))
        layout.addLayout(actions)

        self.refresh_typography()

    # ── 排版 ──────────────────────────────────────────────────────
    @staticmethod
    def _body_leading() -> int:
        # 造一枚同规格的字体只用来量行盒：正文渲染出来的字族/字号与它一致。
        return _leading_percent(ui_font(BODY_SIZE, 400), BODY_LEADING)

    def _action(self, text, kind, callback) -> LiquidButton:
        """底部动作：`primary` 墨色实心 / `ghost` 裸文字 / `danger` 淡红底红字。

        三档语义由 `glass/controls.py` 的 `formPrimary|formGhost|formDanger`
        分支绘制，和紧凑表单窗共用同一套口径，这里只负责尺寸与字。
        """
        button = LiquidButton(text, self)
        button.setObjectName(
            {"primary": "formPrimary", "danger": "formDanger"}.get(kind, "formGhost"))
        theme.style_widget(button, f"QPushButton {{ {_font_qss(ACTION_SIZE, weight=500)} }}")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        # QDialog 里 QPushButton 默认 autoDefault：回车会落到布局里**第一枚**按钮，
        # 也就是「撤销此配置授权」。这里一律关掉，回车不再替用户做决定。
        button.setAutoDefault(False)
        button.setFixedHeight(ui_px(ACTION_HEIGHT))
        button.setMinimumWidth(self._action_width(text))
        button.clicked.connect(callback)
        return button

    @staticmethod
    def _action_width(text) -> int:
        metrics = QFontMetricsF(ui_font(ACTION_SIZE, 500))
        return round(metrics.horizontalAdvance(text)) + 2 * ui_px(ACTION_PADDING)

    @staticmethod
    def _apply_code_leading(document):
        cursor = QTextCursor(document)
        cursor.select(QTextCursor.SelectionType.Document)
        block = QTextBlockFormat()
        block.setLineHeight(CODE_LEADING * 100,
                            QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        cursor.mergeBlockFormat(block)

    def _code_line_height(self, font) -> float:
        """一行规则在面板里的实际占高（含 150% 行距）。

        不能用 `fontMetrics().lineSpacing() * 1.5` 顶替：带行距的块高由
        QTextDocument 自己算（12px 等宽字下是 21px），和字体行盒不是一回事。
        差一两个像素，封顶高度就不再是整数行，面板底部会露出下一行的一条缝。
        """
        document = QTextDocument()
        document.setDocumentMargin(0)
        document.setDefaultFont(font)
        document.setTextWidth(10_000)

        def height_of(text):
            document.setPlainText(text)
            self._apply_code_leading(document)
            return document.size().height()

        return height_of("x\nx") - height_of("x")

    def _code_lines(self, width) -> int:
        """规则框要占几行：按真实排版量出视觉行数（含自动换行），夹在 2~6 行。"""
        font = self.details.font()
        document = QTextDocument()
        document.setDocumentMargin(0)
        document.setDefaultFont(font)
        document.setPlainText(self.details.toPlainText())
        self._apply_code_leading(document)
        document.setTextWidth(max(1, width))
        measured = document.size().height()
        line = self._code_line_height(font)
        if line > 0:
            measured /= line
        return min(max(round(measured) or 1, CODE_MIN_LINES), CODE_MAX_LINES)

    def _fit_code_box(self, lines: int):
        """把规则框的高度压到「整数行 + 面板内衬」。

        内衬 = 上下 padding + 1px 边框（`desktop_scaling` 只改写 font-size，QSS 的
        padding 不跟字号缩放）。高度必须是行高的整数倍：差 1px，面板底部就会露出
        下一行的一条缝，看着像排版漏了半行。
        """
        code_pad = ui_px(CODE_PADDING)
        line = self._code_line_height(self.details.font())
        self.details.setFixedHeight(round(line * lines) + 2 * (code_pad + 1))

    def _dialog_width(self) -> int:
        return responsive_dialog_width(self, ui_px(DIALOG_WIDTH), min_floor=ui_px(260))

    def _apply_responsive_geometry(self, *, center: bool = False):
        self.refresh_typography()
        super()._apply_responsive_geometry(center=center)

    def _content_height(self, width) -> int:
        return self.layout().totalHeightForWidth(width)

    def refresh_typography(self):
        width = self._dialog_width()
        self.setFixedWidth(width)
        self.close_button.setFixedSize(ui_px(CLOSE_SIZE), ui_px(CLOSE_SIZE))
        code_pad = ui_px(CODE_PADDING)
        theme.style_widget(self.details,
            "QTextEdit { background:@field; color:@ink; border:1px solid @border;"
            f" border-radius:{CODE_RADIUS}px; padding:{code_pad}px;"
            f" font-family:{font_css(MONO_STACK)}; font-size:{CODE_SIZE}px;"
            " font-weight:500; }")
        # 单行路径的高度至少容得下自己的字形：某些等宽字在 11px 档比 15px 的行高更高。
        self.path_label.setFixedHeight(
            max(ui_px(PATH_HEIGHT), self.path_label.fontMetrics().height()))
        for button in (self.revoke_button, self.cancel_button, self.trust_button):
            button.setFixedHeight(ui_px(ACTION_HEIGHT))
        self._fit_code_box(self._code_lines(width - 2 * ui_px(MARGIN_X)))
        self.layout().invalidate()
        self.layout().activate()
        self.resize(width, self._content_height(width))

    def _release_scrim(self):
        if self._scrim is not None:
            self._scrim.release()
            self._scrim = None

    def showEvent(self, event):
        if self._scrim is None:
            host = self.parentWidget().window() if self.parentWidget() is not None else None
            self._scrim = ModalScrim.attach(host)
        super().showEvent(event)
        # 焦点落在「取消」：这是一个会改权限的确认框，误触回车不该等于信任。
        self.cancel_button.setFocus(Qt.FocusReason.PopupFocusReason)

    def hideEvent(self, event):
        self._release_scrim()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._release_scrim()
        super().closeEvent(event)

    def done(self, result):
        self._release_scrim()
        super().done(result)

    # ── 动作 ──────────────────────────────────────────────────────
    def _show_error(self, text):
        self.error.setText(text)
        self.error.show()
        self.resize(self.width(), self._content_height(self.width()))

    def _trust(self):
        try:
            self.rules.trust_config(self.policy.scope, self.policy.fingerprint)
        except (OSError, ValueError) as exc:
            self._show_error(str(exc))
            self.trust_button.setEnabled(False)
            return
        self._refresh_runtime()
        self.accept()

    def _revoke(self):
        try:
            self.rules.revoke_config(self.policy.scope)
        except (OSError, ValueError) as exc:
            self._show_error(str(exc))
            return
        self._refresh_runtime()
        self.accept()

    def _refresh_runtime(self):
        host = self.parentWidget()
        live = getattr(host, "live_permission", None)
        if live is not None and live.cwd == self.rules.cwd:
            live.reload_rules()
        runs = getattr(host, "session_runs", None)
        run = runs.current() if runs is not None and hasattr(runs, "current") else None
        if run is not None and getattr(run, "running", False):
            runner = getattr(run, "runner", None)
            run_perm = getattr(runner, "live_permission", None) if runner is not None else None
            if run_perm is not None and run_perm is not live and run_perm.cwd == self.rules.cwd:
                loop = getattr(runner, "loop", None)
                if loop is not None and loop.is_running() and not loop.is_closed():
                    loop.call_soon_threadsafe(run_perm.reload_rules)
                else:
                    run_perm.reload_rules()
