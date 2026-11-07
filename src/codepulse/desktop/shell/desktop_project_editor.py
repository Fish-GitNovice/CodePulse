"""「重命名项目」弹窗：改名、源文件夹、移除项目，一屏之内说完。

参考稿（2026-11-02）把这件事拆成三行：名称一行、文件夹列表一行一个、动作条一行。
旧实现只有一个 560×145 的多行文本框——问一个项目名，却先给一块几乎全空的文本域，
弹窗高度是需要的两倍。

这里的"源文件夹"不是装饰：卡片里除项目根之外的行来自本机权限配置
`.codepulse/permissions.local.yaml` 的 `additionalDirectories`，也就是沙箱额外允许
agent 访问的根目录。加一行就是把目录真正挂进沙箱（并记一条目录级授权），删一行就是
把它摘掉，下一次 `reload_rules()` 后 agent 就读不到了。界面永远只展示这份真实状态。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QFileDialog

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.workspace.desktop_file_icons import FOLDER_BODY
from codepulse.glass.form import FormCard, FormDialog, FormField, FormRow, small_icon_button
from codepulse.glass.surface import label

# 文件夹 + 加号：和菜单里同一枚文件夹轮廓，中间补一笔"添加"。
# 注意 `FOLDER_BODY` 本身不带 `<g>` 包装（描边组由 `desktop_file_icons._outline`
# 现加），所以这里直接拼接；写成 `replace('</g>', ...)` 会匹配不到、静默变成
# 一枚普通文件夹图标。
FOLDER_PLUS = FOLDER_BODY + '<path stroke-width="2" d="M12 11.1v7M8.5 14.6h7"/>'
CROSS = '<path d="m6.6 6.6 10.8 10.8M17.4 6.6 6.6 17.4"/>'


def source_folders(project) -> list[Path]:
    """项目根之外、本机权限配置里已登记的源文件夹。"""
    from codepulse.permission.persist import local_directories
    return [path for path in local_directories(project) if path != Path(project).resolve()]


def apply_folder_changes(window, project, added, removed) -> None:
    """把弹窗里改动的目录落盘，并让正在运行的权限引擎立刻生效。"""
    from codepulse.permission.persist import forget_local_directory, persist_local_directory
    engine = getattr(window, "live_permission", None)
    rules = getattr(engine, "rules", None)
    for folder in added:
        persist_local_directory(project, folder)
        if rules is not None:
            # 目录级授权：新增的根目录不必再弹一次"确认项目权限配置"。
            rules.approve_local_directory(Path(folder))
    for folder in removed:
        forget_local_directory(project, folder)
    if engine is not None:
        engine.reload_rules()
    elif rules is not None:
        rules.reload()


class ProjectEditorDialog(FormDialog):
    """项目的单一入口：改名、源文件夹、移除。"""

    def __init__(self, parent, project, *, initial_name="", extra_folders=(), dpr=0.0):
        super().__init__(parent, "重命名项目", width=452)
        self.project = Path(project).resolve()
        self._dpr = dpr
        self.initial_name = initial_name or self.project.name
        self.removed = False
        self._original = [self.project, *[Path(item).resolve() for item in extra_folders]]
        self.folders = list(self._original)

        self.name_field = FormField(icon=FOLDER_BODY, placeholder="项目名称",
                                    initial=self.initial_name, dpr=dpr)
        self.name_field.editor.returnPressed.connect(self.accept)
        self.add_body(self.name_field)
        self.body.addSpacing(2)

        self.section_label = label("源文件夹", "formSectionLabel")
        theme.style_widget(self.section_label,
            "color:@ink_soft; font-size:14px; font-weight:700; background:transparent;")
        self.add_body(self.section_label)
        self.card = FormCard()
        self.add_body(self.card)
        self._fill_card()

        self.remove_button = self.add_action("移除本地项目", self._remove_project, "danger")
        self.footer.addWidget(self.remove_button)
        self.footer.addStretch(1)
        self.add_footer("取消", self.reject, "ghost")
        self.accept_button = self.add_footer("保存", self.accept, "primary")

    # ── 卡片内容 ──────────────────────────────────────────────────
    def _fill_card(self):
        self.card.clear()
        for index, folder in enumerate(self.folders):
            trailing = None
            if index:
                # 项目根不能单独摘掉——那是「移除本地项目」的事。
                trailing = small_icon_button(
                    CROSS, lambda _checked=False, path=folder: self._drop_folder(path),
                    tooltip="不再访问这个文件夹", dpr=self._dpr)
            row = FormRow(icon=FOLDER_BODY, text=folder.name, trailing=trailing, dpr=self._dpr)
            row.text_label.setToolTip(str(folder))
            self.card.add_row(row)
        self.card.add_row(FormRow(icon=FOLDER_PLUS, text="添加文件夹", muted=True,
                                  on_click=self._choose_folder, dpr=self._dpr))

    def _choose_folder(self):
        selected = QFileDialog.getExistingDirectory(self, "添加源文件夹", str(self.project.parent))
        if not selected:
            return
        folder = Path(selected).resolve()
        if folder in self.folders:
            return
        self.folders.append(folder)
        self._fill_card()

    def _drop_folder(self, folder):
        self.folders = [item for item in self.folders if item != Path(folder).resolve()]
        self._fill_card()

    def _remove_project(self):
        self.removed = True
        self.accept()

    # ── 给调用方的结果 ────────────────────────────────────────────
    def result_name(self):
        return " ".join(self.name_field.text().split())[:80]

    def folder_diff(self):
        added = [item for item in self.folders if item not in self._original]
        removed = [item for item in self._original if item not in self.folders]
        return added, removed

    def accept(self):
        if not self.removed and not self.result_name():
            self.name_field.set_focus()
            return
        super().accept()
