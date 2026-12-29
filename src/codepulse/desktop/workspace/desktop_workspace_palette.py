"""项目工作台（FileWorkspace）的 QSS 样式表与配色令牌构建器。"""
from __future__ import annotations

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.font_catalog import UI_FONT_STACK_CSS, WORKSPACE_MONO_FONT_STACK_CSS


def workspace_bg_token() -> str:
    """Return the right workspace background token (matches chat layout canvas)."""
    return "canvas"


def build_workspace_stylesheet(
    *,
    dark: bool,
    animation_palette: bool,
    nav_px: int,
    scaled_r26: int,
    scaled_r22: int | None = None,
) -> tuple[str, str, str, str, str]:
    """根据当前主题与缩放参数生成工作台样式表，返回 `(qss, ink, muted, ui_sans_css, code_mono_css)`。"""
    if scaled_r22 is None:
        scaled_r22 = max(10, ui_px(22) // 2)
    elevated, ink, muted, border, hover = (
        theme.token(key) for key in ("field", "ink", "muted", "border", "hover")
    )
    selection = theme.token("selected")
    # 文字选区单独取色：`selection` 是列表行/页签那层"面上的选中态"，
    # 拿它画文字选区在中性面上读不出来（也盖不住行内代码的灰底）。
    text_selection = theme.token("text_selection")
    text_selection_ink = theme.token("text_selection_ink")
    divider = theme.token("sidebar_border")
    if animation_palette:
        elevated = theme.token("glass_bg")
        hover = "rgba(36,73,94,120)"
        selection = "rgba(36,73,94,140)"
        divider = theme.token("border_strong")
    close_hover = "rgba(255,255,255,20)" if dark else "rgba(0,0,0,15)"
    close_pressed = "rgba(255,255,255,32)" if dark else "rgba(0,0,0,24)"
    ui_sans_css = UI_FONT_STACK_CSS
    code_mono_css = WORKSPACE_MONO_FONT_STACK_CSS
    qss = f"""
            QWidget#fileWorkspace {{ background:transparent; color:{ink}; border:0; font-family:{ui_sans_css}; }}
            #fileWorkspace QWidget {{ color:{ink}; background:transparent; font-family:{ui_sans_css}; font-size:12.5px; font-weight:500; border:0; }}
            #fileWorkspace QPlainTextEdit {{ font-family:{code_mono_css}; font-size:13px; font-weight:400; }}
            #fileWorkspace QTextBrowser {{ background:transparent; color:{ink}; selection-background-color:{text_selection}; selection-color:{text_selection_ink}; padding:0; }}
            #fileWorkspace QTabBar#artifactViewModes::tab {{ border:0; padding:4px 10px 6px 10px; min-width:24px; color:{muted}; background:transparent; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:selected {{ background:{elevated}; color:{ink}; border-radius:6px; }}
            #fileWorkspace QTabBar#artifactViewModes::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceHeader {{ border:0; }}
            #fileWorkspace #workspaceViewerBar {{ border:0; }}
            #fileWorkspace #workspaceExplorer {{ background:transparent; border-right:1px solid {divider}; }}
            #fileWorkspace #workspaceMuted {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceEmpty {{ color:{muted}; padding:24px; font-size:14px; }}
            #fileWorkspace #workspaceProjectMark {{ background:{elevated}; border-radius:7px; color:{muted}; font-size:19px; }}
            #fileWorkspace #workspaceProjectMark:hover {{ background:{hover}; }}
            #fileWorkspace #workspaceExplorerToggle:checked {{ background:{selection}; color:{ink}; }}
            #fileWorkspace #workspaceTitle {{ font-weight:700; padding:0 5px; }}
            #fileWorkspace #workspaceFileTitle {{ font-weight:500; font-size:12px; color:{ink}; }}
            #fileWorkspace #workbenchActions {{ background:transparent; }}
            #fileWorkspace QPushButton#workbenchAction {{ background:transparent; border:0; padding:0; }}
            #fileWorkspace #workspaceBrowserBar, #fileWorkspace #workspaceTerminalBar {{ border:0; }}
            #fileWorkspace #workspaceBrowserUrl {{ background:transparent; border:0; border-radius:0; padding:0; color:{ink}; }}
            #fileWorkspace #workspaceBrowserUrl:focus {{ background:transparent; }}
            #fileWorkspace #workspaceBrowserBody {{ background:transparent; }}
            #fileWorkspace #workspaceTerminalShell {{ font-family:{code_mono_css}; font-size:11px; }}
            #fileWorkspace #workspaceTerminalWhere {{ color:{muted}; font-size:12px; }}
            #fileWorkspace #workspaceTerminalMark {{ color:{muted}; }}
            #fileWorkspace #workspaceTerminalPrompt {{ background:transparent; border-top:1px solid {divider}; }}
            #fileWorkspace #workspaceTerminalInput {{ background:transparent; border:0; border-radius:0; padding:2px 0; }}
            #fileWorkspace QPushButton#workspaceBrowserAction, #fileWorkspace QPushButton#workspaceTerminalAction {{ color:{theme.token('ink_soft')}; padding:4px 12px 6px 12px; border:1px solid {border}; border-radius:7px; background:{elevated}; }}
            #fileWorkspace QPushButton#workspaceBrowserAction:hover, #fileWorkspace QPushButton#workspaceTerminalAction:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton#workbenchEntry {{ text-align:left; color:{ink}; padding:7px 10px; border-bottom:1px solid {theme.token('hairline')}; border-radius:0; }}
            #fileWorkspace #workspaceBreadcrumb {{ color:{muted}; padding:8px 14px; font-size:12px; border-bottom:1px solid {divider}; }}
            #fileWorkspace #workspaceAttach {{ color:{ink}; padding:0; border:0; border-radius:{scaled_r26}px; }}
            #fileWorkspace #workbenchArtifactHeading {{ text-align:left; color:{muted}; padding:0 8px; }}
            #fileWorkspace #workspaceFilesTitle {{ color:{ink}; font-family:{ui_sans_css}; font-size:{nav_px}px; font-weight:500; }}
            #fileWorkspace #workspaceChangesEmptyTitle {{ color:{muted}; font-size:13px; font-weight:400; }}
            #fileWorkspace #workspaceChangeFileTitle {{ color:{ink}; }}
            #fileWorkspace #workspaceChangeFileDir {{ color:{muted}; }}
            #fileWorkspace #workspaceChangeFileStats {{ font-family:{code_mono_css}; }}
            #fileWorkspace QPushButton {{ padding:3px; border-radius:6px; color:{muted}; }}
            #fileWorkspace QPushButton[circleTool="true"] {{ padding:0; border-radius:14px; }}
            #fileWorkspace QPushButton[circleTool="true"][circleSize="22"] {{ border-radius:11px; }}
            #fileWorkspace QPushButton[circleTool="true"][circleSize="22"][circleScaled="true"] {{ border-radius:{scaled_r22}px; }}
            #fileWorkspace QPushButton[circleTool="true"][circleSize="26"] {{ border-radius:13px; }}
            #fileWorkspace QPushButton[circleTool="true"][circleSize="26"][circleScaled="true"] {{ border-radius:{scaled_r26}px; }}
            #fileWorkspace QPushButton:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:disabled {{ color:{theme.token("faint")}; }}
            #fileWorkspace QPushButton:focus {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QPushButton:pressed {{ background:{selection}; }}
            /* 页签关闭按钮：仅在悬停于关闭按钮时铺一枚圆形浅底（border-radius 为尺寸一半），
               其余状态下透明；focus 同样透明，避免键盘回落残留底色。 */
            #fileWorkspace QPushButton[workspaceTabClose="true"] {{ background:transparent; border:0; border-radius:11px; padding:0; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:hover,
            #fileWorkspace QPushButton[workspaceTabClose="true"][tabCloseHover="true"] {{ background:{close_hover}; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:focus {{ background:transparent; }}
            #fileWorkspace QPushButton[workspaceTabClose="true"]:pressed {{ background:{close_pressed}; }}
            #fileWorkspace QLineEdit {{ background:{elevated}; border:1px solid {border}; border-radius:5px; padding:6px; }}
            #fileWorkspace QLineEdit:focus {{ background:{hover}; }}
            #fileWorkspace QTreeView, #fileWorkspace QListWidget {{ background:transparent; outline:0; }}
            #fileWorkspace QTreeView::item {{ border-radius:5px; padding-right:4px; }}
            #fileWorkspace QListWidget::item {{ height:{ui_px(27)}px; border-radius:5px; padding-right:4px; }}
            #fileWorkspace QTreeView::item:hover:!selected, #fileWorkspace QListWidget::item:hover:!selected {{ background:{hover}; }}
            #fileWorkspace QTreeView::item:selected, #fileWorkspace QListWidget::item:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QTreeView::branch {{ image:none; }}
            #fileWorkspace QTreeView::branch:selected {{ background:{selection}; border-radius:0; }}
            #fileWorkspace QTreeView::item:selected {{ border-top-left-radius:0; border-bottom-left-radius:0; }}
            #fileWorkspace QPlainTextEdit {{ background:transparent; color:{ink}; selection-background-color:{text_selection}; selection-color:{text_selection_ink}; padding:12px; }}
            #fileWorkspace QTabBar {{ border:0; background:transparent; }}
            #fileWorkspace QTabBar::tab {{ background:transparent; color:{muted}; padding:6px 9px; border-radius:6px; max-width:180px; }}
            #fileWorkspace QTabBar::tab:selected {{ background:{selection}; color:{ink}; }}
            #fileWorkspace QTabBar::tab:hover {{ background:{hover}; }}
            #fileWorkspace QTabBar#workspaceChangeSource {{ border-bottom:1px solid {divider}; }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab {{
                padding:10px 12px; margin-right:4px; min-width:40px; max-width:120px;
                border:0; border-bottom:2px solid transparent; border-radius:0;
                font-size:13px; color:{muted}; background:transparent;
            }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:selected {{
                color:{ink}; border-bottom-color:{ink}; background:transparent;
            }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:hover:!selected {{ background:{hover}; }}
            #fileWorkspace QTabBar#workspaceChangeSource::tab:disabled {{ color:{theme.token('faint')}; }}
            #fileWorkspace #workspaceChanges > QLabel#workspaceMuted {{ padding:9px 0 10px; font-size:12px; color:{muted}; }}
            #fileWorkspace #workspaceEmptyTitle {{ color:{muted}; font-size:13px; font-weight:400; }}
            #fileWorkspace #workspaceChangedFiles {{ border:0; background:transparent; padding:3px 0 4px 0; }}
            #fileWorkspace #workspaceChangedFiles::item,
            #fileWorkspace #workspaceChangedFiles::item:hover:!selected,
            #fileWorkspace #workspaceChangedFiles::item:selected {{ background:transparent; border:0; padding:0; margin:0; }}
            #fileWorkspace #workbenchArtifacts {{ border:0; background:transparent; }}
            #fileWorkspace #workbenchArtifacts::item,
            #fileWorkspace #workbenchArtifacts::item:hover:!selected,
            #fileWorkspace #workbenchArtifacts::item:selected {{ background:transparent; border:0; padding:0; margin:0; }}
            #fileWorkspace QAbstractScrollArea::corner {{ background:transparent; border:0; }}
            #fileWorkspace QTabBar#workbenchTabs::tab {{ padding:0 12px; border-radius:14px; color:{ink}; }}
            #fileWorkspace QTabBar#workbenchTabs::tab:selected {{ background:{selection if animation_palette else '#29292e' if dark else selection}; font-weight:500; }}
            #fileWorkspace #workspaceBrowserTitle {{ font-size:13px; font-weight:400; color:{muted}; }}
            #fileWorkspace #workspaceBrowserHint {{ font-size:12.5px; color:{muted}; }}
            #fileWorkspace #workspaceBrowserProgress {{ border:0; background:transparent; }}
            #fileWorkspace #workspaceBrowserProgress::chunk {{ background:{muted}; }}
            #fileWorkspace QTreeView#workspaceFileTree,
            #fileWorkspace QTreeView#workspaceFileTree::item,
            #fileWorkspace QTreeView#workspaceFullTree,
            #fileWorkspace QTreeView#workspaceFullTree::item {{ font-family:{ui_sans_css}; font-size:{nav_px}px; font-weight:500; }}
            #fileWorkspace #workspaceFullTree::item {{ padding-left:2px; background:transparent; border:0; }}
            #fileWorkspace #workspaceFullTree::item:hover:!selected,
            #fileWorkspace #workspaceFullTree::item:selected,
            #fileWorkspace #workspaceFullTree::branch,
            #fileWorkspace #workspaceFullTree::branch:selected {{ background:transparent; border:0; }}
            #fileWorkspace #workspaceFindBar {{ background:transparent; border:0; }}
            #fileWorkspace #workspaceFindQuery {{ background:{elevated}; border:1px solid {border}; border-radius:8px; padding:4px 10px; font-size:12.5px; }}
            #fileWorkspace #workspaceFindQuery:focus {{ border-color:{theme.token('border_strong')}; background:{theme.token('sheet')}; }}
            #fileWorkspace QPushButton#workspaceFindNext {{ background:{elevated}; border:1px solid {border}; border-radius:7px; padding:4px 10px 6px 10px; font-size:12px; color:{ink}; }}
            #fileWorkspace QPushButton#workspaceFindNext:hover {{ background:{hover}; }}
            #fileWorkspace QPushButton#workspaceFindClose {{ background:transparent; border:0; border-radius:13px; padding:0; color:{muted}; }}
            #fileWorkspace QPushButton#workspaceFindClose:hover {{ background:{hover}; color:{ink}; }}
            #fileWorkspace QLineEdit[filterCapsuleInput="true"] {{ background:transparent; border:0; border-radius:0; padding:0; }}
            #fileWorkspace #workspaceChangeFilterEmpty {{ color:{muted}; font-size:12.5px; font-weight:400; padding:24px 12px; }}
            #fileWorkspace #workspaceChangeSidebar {{ border:0; background:transparent; }}
            #fileWorkspace #workspaceChangeDivider {{ background:{divider}; }}
            #fileWorkspace #workspaceChangeFilesPill {{ color:{muted}; background:transparent; border:0; padding:0; font-size:12px; font-weight:500; }}
            #fileWorkspace QPushButton#workspaceChangeFilterBtn:checked {{ background:{selection}; color:{ink}; }}
            #fileWorkspace #workspaceCommitBtn {{ background:transparent; border:0; padding:0; }}
            #fileWorkspace #workspaceChangeTotals {{ color:{ink}; font-family:{code_mono_css}; font-size:12px; font-weight:500; padding:0; }}
            #fileWorkspace #workspaceChangePrompt {{ color:{theme.token('muted')}; font-size:13px; padding:24px; }}
            #fileWorkspace #workspaceChangeToolbar {{ padding:0; }}
            #fileWorkspace QPlainTextEdit#workspaceDiff {{ border:0; border-radius:0; padding:0; }}
            #fileWorkspace #workspaceTerminalOutput {{ font-family:{code_mono_css}; padding:0; background:transparent; }}
        """
    return qss, ink, muted, ui_sans_css, code_mono_css
