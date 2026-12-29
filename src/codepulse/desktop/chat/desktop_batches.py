"""In-order, independently expandable batches of public turn activity."""
from __future__ import annotations

from collections import defaultdict
import math
import re

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget

from codepulse.desktop.chat.desktop_activity_items import _row_optical_center_y, _row_optical_metrics
from codepulse.desktop.chat.desktop_activity_records import (
    ActivityDisclosure,
    ActivityThought,
    ToolRecord,
)
from codepulse.desktop.chat.desktop_chat_code import chat_font
from codepulse.desktop.desktop_tools import tool_display, tool_icon
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.turn_presentation import opening
from codepulse.work_updates import WorkUpdates


_FILES = re.compile(r'(?<![\w.-])([\w-]{1,45}\.(?:py|js|jsx|tsx?|vue|go|rs|java|md|css|html|json|ya?ml|txt|csv|sql))\b', re.I)


def intent(prompt):
    """Use specific, public task objects only. Plain conversation needs no preface."""
    names = list(dict.fromkeys(_FILES.findall(prompt)))
    if names:
        target = '、'.join(names[:2])
        if len(names) > 2:
            target += f' 等 {len(names)} 个文件'
        if len(names) > 1 and re.search('相同|一致|区别|对比|比较|差异', prompt):
            return f'我会对比 {target}，核对它们的实现是否一致。'
        if re.search('修复|修正|复现', prompt):
            return f'我会先在 {target} 中定位问题，再核对修复结果。'
        if re.search('读取|查看|检查|分析|看一下', prompt):
            return f'我会先查看 {target}，核对其中的实现。'
    if re.search(r'流式|流传输|项目结构|目录结构|修复|排查|复现|调试|测试|覆盖|评价|评估|评审|审查|项目|代码|仓库|\b(?:review|evaluate|audit|repo)\b', prompt, re.I):
        return opening(prompt)
    return ''


_PENDING = {'requested', 'pending', 'start', 'waiting'}
# Prefer the actual units people work with. Reading two slices of the
# same file is still a single file, but both requests remain inspectable.
_TYPES = {
    'read': ('读取', '个文件', 'search'),
    'edit': ('编辑', '个文件', 'tool_edit'),
    'write': ('写入', '个文件', 'tool_edit'),
    'apply_patch': ('应用', '个补丁', 'tool_edit'),
    'run': ('运行', '条命令', 'terminal'),
    'shell': ('运行', '条命令', 'terminal'),
    'search': ('搜索', '次', 'search'),
    'find': ('查找', '次', 'search'),
    'web_search': ('搜索网页', '次', 'search'),
    'web_fetch': ('浏览', '个网页', 'browser'),
    'read_image': ('查看', '张图像', 'image'),
    'read_document_image': ('查看', '张图像', 'image'),
}


_EXPLORE_TYPES = frozenset({'read', 'find', 'search', 'web_search', 'web_fetch'})


def _is_image(record):
    return record.name in {'read_image', 'read_document_image'}


def _is_explore(record):
    if record._quiet_activity or record._aggregated or record._recovered_failure or record.failed:
        return False
    name = getattr(record, 'activity_name', record.name)
    return name in _EXPLORE_TYPES and record.state in (_PENDING | {'end'})


def _explore_caption(records):
    groups = defaultdict(set)
    for r in records:
        name = getattr(r, 'activity_name', r.name)
        verb, unit, icon = _TYPES.get(name) or (tool_display(name)[0], '次', tool_icon(name))
        target = r.arguments.get('path') or r.arguments.get('file_path')
        prefix = '等待授权' if r.state == 'waiting' else '正在' if r.state in _PENDING else '已'
        key = (verb, unit, icon, prefix)
        groups[key].add(str(target) if target and unit in {'个文件', '张图像'} else r.tool_id)
    parts = []
    for key, targets in groups.items():
        verb, unit, _, prefix = key
        parts.append(f'{prefix}{verb} {len(targets)} {unit}')
    if len(parts) > 4:
        parts = parts[:3] + [f'另有 {len(parts) - 3} 类操作']
    return 'search', '，'.join(parts)


def _caption(records, *, force_running=False):
    completed = running = waiting = problems = 0
    icons = []
    all_images = bool(records) and all(_is_image(r) for r in records)
    image_targets = defaultdict(set)
    for r in records:
        name = getattr(r, 'activity_name', r.name)
        _, _, icon = _TYPES.get(name) or (tool_display(name)[0], '次', tool_icon(name))
        active = r.state in _PENDING

        if not active and (r.failed or r.state != 'end' or not r.result):
            problems += 1
            continue
        if not active and name == 'run' and not r._resolved_retry and r.exit_code:
            problems += 1
            continue
        if r.state == 'waiting':
            waiting += 1
        elif active:
            running += 1
        else:
            completed += 1
        if all_images:
            target = r.arguments.get('path') or r.arguments.get('file_path')
            image_targets['running' if active else 'completed'].add(str(target) if target else r.tool_id)
        icons.append(icon)
    if not icons:
        return tool_icon(records[0].name), f'{problems} 项未确认成功'
    if all_images:
        icon = 'image'
    elif 'tool_edit' in icons:
        icon = 'tool_edit'
    elif any(i in {'terminal', 'command_line'} for i in icons):
        icon = 'command_line'
    else:
        icon = icons[0]
    parts = []
    if completed:
        parts.append(f"已查看 {len(image_targets['completed'])} 张图像" if all_images else f'已完成 {completed} 项操作')
    if running:
        parts.append(f"正在查看 {len(image_targets['running'])} 张图像" if all_images else f'正在执行 {running} 项操作')
    elif force_running and not waiting:
        parts.append('正在准备下一项操作')
    if waiting:
        parts.append(f'{waiting} 项等待授权')
    if problems:
        parts.append(f'{problems} 项未确认成功')
    return icon, '，'.join(parts)


class BatchDisclosure(ActivityDisclosure):
    """Fit the clickable area to the icon, sentence and hover chevron."""

    def __init__(self, parent, *, compact: bool = False):
        super().__init__(parent)
        self._compact = bool(compact)
        self._typography_key = None
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setProperty('batchDisclosure', True)
        self._lock_label_font = True
        self.refresh_typography()

    def refresh_typography(self):
        from codepulse.desktop.chat.desktop_chat import ChatMessage
        owner = self.parentWidget()
        while owner is not None and not isinstance(owner, ChatMessage):
            owner = owner.parentWidget()
        family = owner.font_family if owner is not None else None
        base_size = owner.font_size if owner is not None else typography.ui_px(typography.BODY_SIZE)
        size = max(12, base_size)
        typo_key = (family, size, self._compact)
        if typo_key == self._typography_key:
            return
        self._typography_key = typo_key
        font = chat_font(size, family=family)
        font.setWeight(QFont.Weight.Normal)
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self.label_font = font
        self.setFont(font)
        theme.style_widget(
            self,
            "QPushButton { background:transparent; border:0; padding:0; color:@muted; text-align:left;"
            f" font-family:{typography.font_css(family)}; font-size:{size}px; font-weight:400; }}",
        )
        self.ensurePolished()
        self.label_font = font
        self.setFont(font)
        pad = 4
        line_h = math.ceil(_row_optical_metrics(font)[0])
        target_h = max(24, QFontMetrics(font).height() + pad, line_h + pad)
        if self.height() != target_h:
            self.setFixedHeight(target_h)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        width = QFontMetrics(self.label_font).horizontalAdvance(self.text())
        return QSize(width + self._text_left() + self.CHEVRON_ROOM + 10, self.height())

    @property
    def expanded(self):
        return self.isChecked()


class ExploreSubGroup:
    """Collapsible sub-row folding consecutive read-only search/find/read calls inside a batch."""

    def __init__(self, batch, head_id):
        self.batch = batch
        self.head_id = head_id
        self.records = []
        self.button = BatchDisclosure(batch.panel.process_content, compact=True)
        self.button.leading_symbol = 'search'
        self.button.toggled.connect(self.toggle)
        self.button.hide()
        self.row = self.button

    @property
    def expanded(self):
        return self.button.expanded

    def toggle(self, expanded):
        def change():
            self.sync_visibility()
        self.batch.panel._change_disclosure(self.button, change)

    def sync_visibility(self):
        parent_open = self.batch.button.expanded
        want_visible = bool(parent_open and self.records)
        if self.button.isHidden() == want_visible:
            self.button.setVisible(want_visible)
        icon, text = _explore_caption(self.records) if self.records else ('search', '')
        changed = self.button.leading_symbol != icon or self.button.text() != text
        self.button.leading_symbol = icon
        if self.button.text() != text:
            self.button.setText(text)
            self.button.setToolTip(text)
        if changed:
            self.button.updateGeometry()
            self.button.update()
        # Keep the sub-row calm: never run shimmer animation inside an expanded batch.
        self.button.set_shimmer(False)
        verb = '收起' if self.button.expanded else '展开'
        acc = verb + text
        if self.button.accessibleName() != acc:
            self.button.setAccessibleName(acc)
        reveal_children = parent_open and self.button.expanded
        for record in self.records:
            record.in_sub_group = True
            record.set_grouped(True, revealed=reveal_children)


class OperationBatch:
    """One summary row followed by real, individually inspectable events."""

    def __init__(self, panel, *, suppress_opening_thoughts: bool = False):
        self.panel = panel
        self.records = []
        self.thoughts = []
        self.commentaries = []
        self._commentary_buttons = {}
        self.items = []
        self.explore_groups = {}
        self._record_group = {}
        self.closed = False
        self._thinking_mode = False
        self._suppress_opening_thoughts = bool(suppress_opening_thoughts)
        self.images = None
        self.button = BatchDisclosure(panel.process_content)
        self.button.hide()
        self.button.setChecked(bool(getattr(panel.window(), 'expand_activity_details', False)))
        self.button.toggled.connect(self.toggle)
        panel.tools.addWidget(self.button, 0, Qt.AlignmentFlag.AlignLeft)

    def _visible_records(self):
        visible = [r for r in self.records if not r._quiet_activity]
        non_ask = [r for r in visible if not (r.name == 'ask_user' and not r.failed)]
        return non_ask if non_ask else visible

    def can_show_thinking(self) -> bool:
        if self.closed or not self.panel.running or self.panel._finished:
            return False
        if self.panel._has_queued_tools():
            return False
        visible = self._visible_records()
        return bool(visible) and not any(r.state in _PENDING for r in visible)

    def set_thinking_mode(self, active: bool) -> bool:
        target = bool(active and self.can_show_thinking())
        if target == self._thinking_mode:
            return target
        self._thinking_mode = target
        self.refresh()
        return target

    def add(self, record):
        self.records.append(record)
        self.items.append(record)
        record.in_batch = True
        record.in_sub_group = False
        # Group-hide collapsed children before adding to layout so a new tool
        # row never briefly flashes visible before batch.refresh() settles it.
        record.set_grouped(True, revealed=self.button.expanded)
        record._render_title()
        self.panel.tools.addWidget(record)

    def add_thought(self, thought):
        self.thoughts.append(thought)
        self.items.append(thought)
        thought.set_in_batch(True)
        self.panel.tools.addWidget(thought)
        hide_opening = self._suppress_opening_thoughts and not self._visible_records()
        thought._suppress_initial = hide_opening
        thought.setVisible(self.button.expanded and not hide_opening)
        self.refresh()

    def remove_thought(self, thought):
        if thought in self.thoughts:
            self.thoughts.remove(thought)
        if thought in self.items:
            self.items.remove(thought)
        self.refresh()

    def apply_layout(self):
        self.button.refresh_typography()
        for group in self.explore_groups.values():
            group.button.refresh_typography()

    def _sync_explore_groups(self):
        runs = []
        current = []
        for item in self.items:
            if not isinstance(item, ToolRecord):
                if len(current) >= 2:
                    runs.append(current)
                current = []
                continue
            if _is_explore(item):
                current.append(item)
            else:
                if len(current) >= 2:
                    runs.append(current)
                current = []
        if len(current) >= 2:
            runs.append(current)
        active_heads = set()
        self._record_group.clear()
        for group_records in runs:
            head = group_records[0]
            head_id = head.tool_id
            active_heads.add(head_id)
            group = self.explore_groups.get(head_id)
            if group is None:
                group = ExploreSubGroup(self, head_id)
                self.explore_groups[head_id] = group
            group.records = list(group_records)
            head_index = self.panel.tools.indexOf(head)
            cur_index = self.panel.tools.indexOf(group.row)
            if head_index >= 0 and (cur_index < 0 or cur_index + 1 != head_index):
                if cur_index >= 0:
                    self.panel.tools.removeWidget(group.row)
                    head_index = self.panel.tools.indexOf(head)
                self.panel.tools.insertWidget(head_index, group.row, 0, Qt.AlignmentFlag.AlignLeft)
            for rec in group_records:
                self._record_group[rec.tool_id] = group
        for stale_id in list(self.explore_groups):
            if stale_id not in active_heads:
                stale = self.explore_groups.pop(stale_id)
                stale.records = []
                stale.button.set_shimmer(False)
                stale.row.hide()
                self.panel.tools.removeWidget(stale.row)
                stale.row.deleteLater()
        for rec in self.records:
            if rec.tool_id not in self._record_group and rec.in_sub_group:
                rec.in_sub_group = False
        for group in self.explore_groups.values():
            group.sync_visibility()

    def show_record(self, record):
        if record.name == 'ask_user' and not record.failed and record not in self._visible_records():
            record.in_sub_group = False
            record.set_grouped(True, revealed=False)
            return
        group = self._record_group.get(record.tool_id)
        if group is not None:
            record.in_sub_group = True
            record.set_grouped(True, revealed=self.button.expanded and group.expanded)
            return
        record.in_sub_group = False
        if record._aggregated:
            opened = not self.panel.timeline.archived or self.panel._history_expanded
            record.set_revealed(opened and self.button.expanded)
        record.set_grouped(True, revealed=self.button.expanded)

    def toggle(self, expanded):
        def change():
            for thought in self.thoughts:
                thought.setVisible(expanded)
            if self.images:
                self.images.setVisible(expanded)
            self.refresh()
        self.panel._change_disclosure(self.button, change)

    def refresh(self):
        self._sync_explore_groups()
        for record in self.records:
            self.show_record(record)
        visible = self._visible_records()
        quiet = bool(self.panel.timeline and self.panel.timeline.updates.quiet)
        show_commentary = self.button.expanded or (not visible and not quiet)
        for browser in self.commentaries:
            browser.setVisible(show_commentary)
            btn = self._commentary_buttons.get(browser)
            if btn is not None:
                btn.setVisible(show_commentary and btn.property('expandedRun') is not True)
        # A batch containing only thinking rows (no tools) needs no redundant outer
        # "思考了 N秒 ⌄" wrapper; surface non-opening inline thought rows directly,
        # and keep the very first thinking row before any opening prose/tools hidden.
        thought_only = bool(self.thoughts and not visible)
        if thought_only:
            if self._thinking_mode:
                self._thinking_mode = False
            self.button.hide()
            self.button.set_shimmer(False)
            suppress = self._suppress_opening_thoughts
            for thought in self.thoughts:
                thought._suppress_initial = suppress
                if suppress:
                    if not thought.isHidden():
                        thought.setVisible(False)
                else:
                    if thought.isHidden():
                        thought.setVisible(True)
                    thought._sync_label()
            return
        for thought in self.thoughts:
            if getattr(thought, '_suppress_initial', False):
                thought._suppress_initial = False
            if thought.isHidden() == self.button.expanded:
                thought.setVisible(self.button.expanded)
        queued_active = (not self.closed) and self.panel._has_queued_active_tools()
        is_running = bool(
            visible
            and (any(r.state in _PENDING for r in visible) or queued_active)
            and self.panel.running
            and not self.panel._finished
        )
        has_active_thought = bool(
            not self.closed
            and self.thoughts
            and any(not t.completed for t in self.thoughts)
            and self.panel.running
            and not self.panel._finished
        )
        if self._thinking_mode and not self.can_show_thinking():
            self._thinking_mode = False
        show = bool(visible)
        vis_changed = self.button.isHidden() == show
        if vis_changed:
            self.button.setVisible(show)
        if not show:
            self.button.set_shimmer(False)
            return
        if is_running:
            icon, text = _caption(visible, force_running=queued_active)
            shimmer = not self.closed
        elif self._thinking_mode or has_active_thought:
            icon, text = None, '正在思考'
            shimmer = not self.closed
        else:
            icon, text = _caption(visible, force_running=False)
            shimmer = False
        changed = self.button.leading_symbol != icon or self.button.text() != text
        shimmer_changed = self.button._shimmer != shimmer
        self.button.leading_symbol = icon
        if self.button.text() != text:
            self.button.setText(text)
            self.button.setToolTip(text)
        if changed:
            self.button.updateGeometry()
        self.button.set_shimmer(shimmer)
        verb = '收起' if self.button.expanded else '展开'
        acc_name = verb + text
        if self.button.accessibleName() != acc_name:
            self.button.setAccessibleName(acc_name)
        acc_desc = f'{len(visible)} 项操作，{len(self.thoughts)} 段思考'
        if self.button.accessibleDescription() != acc_desc:
            self.button.setAccessibleDescription(acc_desc)
        if changed or vis_changed or shimmer_changed:
            self.button.update()


class _ResumeNote(QWidget):
    """Quiet, non-interactive timeline divider marking resumption after interruption."""

    TEXT_LEFT = 24

    def __init__(self, text: str, parent=None, *, icon: str = 'refresh'):
        super().__init__(parent)
        self._text = str(text or '')
        self._icon = icon
        self._typography_key = None
        self.label_font = QFont()
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(self._text)
        self.setToolTip(self._text)
        self.refresh_typography()

    def text(self) -> str:
        return self._text

    def refresh_typography(self):
        from codepulse.desktop.chat.desktop_chat import ChatMessage
        owner = self.parentWidget()
        while owner is not None and not isinstance(owner, ChatMessage):
            owner = owner.parentWidget()
        family = owner.font_family if owner is not None else None
        base_size = owner.font_size if owner is not None else typography.ui_px(typography.BODY_SIZE)
        size = max(12, base_size)
        typo_key = (family, size)
        if typo_key == self._typography_key:
            return
        self._typography_key = typo_key
        font = chat_font(size, family=family)
        font.setWeight(QFont.Weight.Normal)
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.)
        self.label_font = font
        self.setFont(font)
        pad = 4
        line_h = math.ceil(_row_optical_metrics(font)[0])
        target_h = max(24, QFontMetrics(font).height() + pad, line_h + pad)
        if self.height() != target_h:
            self.setFixedHeight(target_h)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        width = QFontMetrics(self.label_font).horizontalAdvance(self._text)
        return QSize(width + self.TEXT_LEFT + 6, self.height())

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            color = theme.token_color('faint' if not theme.is_dark() else 'activity_ink')
            center_y = _row_optical_center_y(self.label_font, self.height())
            if self._icon:
                from codepulse.desktop.workspace.desktop_workspace import paint_icon
                paint_icon(painter, self._icon, color.name(), QRectF(1.5, center_y - 7.5, 15, 15))
            painter.setFont(self.label_font)
            painter.setPen(color)
            text_w = QFontMetrics(self.label_font).horizontalAdvance(self._text)
            typography.draw_text_centred(painter, QRectF(self.TEXT_LEFT, 0, text_w + 2, self.height()).toRect(), self._text)


class TurnTimeline:
    """Public commentary divides the turn into independently expandable batches."""

    def __init__(self, panel, prompt, *, archived=False):
        self.panel = panel
        self.archived = archived
        self.updates = WorkUpdates(prompt)
        self.batches = []
        self.by_id = {}
        self.by_thought = {}
        self.compactions = []
        self.resume_markers = []
        self.standalone_thoughts = []
        self.intro = None

    def style_intro(self):
        if self.intro:
            font = self.panel._reasoning_font()
            self.intro.setFont(font)
            theme.style_widget(self.intro, f'color:@ink; background:transparent; font-weight:400; '
                               f'font-family:{typography.font_css(font.families())}; font-size:{font.pixelSize()}px;')

    def apply_layout(self):
        self.style_intro()
        for batch in self.batches:
            batch.apply_layout()
        for button, _detail in self.compactions:
            button.refresh_typography()
        for marker in self.resume_markers:
            marker.refresh_typography()

    def add_resume_marker(self, text: str = '已从中断处继续'):
        if self.batches:
            prev = self.batches[-1]
            prev.closed = True
            prev.refresh()
        marker = _ResumeNote(text, self.panel.process_content)
        self.panel.tools.addWidget(marker, 0, Qt.AlignmentFlag.AlignLeft)
        self.resume_markers.append(marker)
        self.panel._refresh_summary(not self.panel.process_content.isHidden())
        self.panel.changed.emit()
        return marker

    def add_compaction(self, trigger, summary):
        if self.batches:
            prev = self.batches[-1]
            prev.closed = True
            prev.refresh()
        button = BatchDisclosure(self.panel.process_content)
        button.leading_symbol = 'compact_context'
        button.setText(f'上下文已{trigger}压缩')
        button.setAccessibleDescription(summary)
        detail = QLabel(summary, self.panel.process_content)
        detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.setContentsMargins(26, 0, 0, 5)
        detail.setWordWrap(True)
        theme.style_widget(detail, 'color:@muted; background:transparent; font-size:13px;')
        detail.hide()
        button.toggled.connect(lambda checked: self.panel._change_disclosure(
            button, lambda: detail.setVisible(checked)))
        self.panel.tools.addWidget(button, 0, Qt.AlignmentFlag.AlignLeft)
        self.panel.tools.addWidget(detail)
        self.compactions.append((button, detail))
        self.panel._refresh_summary()
        self.panel.changed.emit()

    def _current(self):
        if not self.batches or self.batches[-1].closed:
            self.batches.append(OperationBatch(self.panel))
        return self.batches[-1]

    def update(self, record):
        # Late results update the original row, even across commentary boundaries.
        batch = self.by_id.get(record.tool_id)
        if batch is None:
            batch = self._current()
            if batch.records and _is_image(batch.records[-1]) != _is_image(record):
                batch.closed = True
                batch.refresh()
                batch = self._current()
            self.by_id[record.tool_id] = batch
            batch.add(record)
        batch.refresh()

    def add_images(self, record, sources):
        from codepulse.desktop.chat.desktop_image_strip import ImagePreviewStrip
        batch = self.by_id[record.tool_id]
        if batch.images is None:
            strip = batch.images = ImagePreviewStrip(self.panel.process_content)
            strip.changed.connect(self.panel.changed)
            strip.toggle.hide()
            self.panel.tools.insertWidget(self.panel.tools.indexOf(record) + 1, strip)
        for source in sources:
            batch.images.add_source(source)
        batch.images.setVisible(batch.button.expanded)

    def new_round(self):
        """Start a fresh batch boundary after the previous round's tools settle."""
        if self.batches and self.batches[-1].records and all(r.state not in _PENDING for r in self.batches[-1].records):
            self.batches[-1].closed = True

    def add_thought(self, thought):
        # Keep every thought chronologically inside the active outer batch so the
        # outer row stays compact and opening it streams thoughts + tools in order.
        # Mark the very first batch before any opening prose/tools/compactions so
        # its standalone opening thought stays hidden unless tools later join it.
        is_opening = not self.batches and not self.panel._runs and not self.compactions
        batch = self._current()
        if is_opening:
            batch._suppress_opening_thoughts = True
        thought._suppress_initial = bool(batch._suppress_opening_thoughts and not batch._visible_records())
        self.by_thought[thought] = batch
        batch.add_thought(thought)

    def refresh_thought(self, thought):
        batch = self.by_thought.get(thought)
        if batch is not None:
            batch.refresh()

    def remove_thought(self, thought):
        batch = self.by_thought.pop(thought, None)
        if thought in self.standalone_thoughts:
            self.standalone_thoughts.remove(thought)
        if batch is not None:
            batch.remove_thought(thought)

    def expanded_ids(self):
        keys = []
        for idx, batch in enumerate(self.batches):
            if not batch.button.expanded:
                continue
            if batch.records:
                keys.append(batch.records[0].tool_id)
            elif batch.thoughts:
                keys.append(f'thought-batch:{idx}')
        return tuple(keys)

    def restore_expanded(self, keys):
        for idx, batch in enumerate(self.batches):
            key = batch.records[0].tool_id if batch.records else (f'thought-batch:{idx}' if batch.thoughts else None)
            if key is not None:
                batch.button.setChecked(key in keys)

    def clear_thoughts(self):
        self.standalone_thoughts.clear()
        self.by_thought.clear()
        for batch in self.batches:
            if batch.thoughts:
                batch.items = [item for item in batch.items if not isinstance(item, ActivityThought)]
                batch.thoughts.clear()
                batch.refresh()

    def set_thinking_overlay(self, active: bool) -> bool:
        """Show '正在思考' directly on the trailing idle batch so it stays in place and expandable."""
        handled = False
        tail = self.batches[-1] if self.batches else None
        for batch in self.batches:
            want = bool(active and batch is tail and batch.can_show_thinking())
            if batch.set_thinking_mode(want):
                handled = True
        return handled

    def commentary(self, browser, text, *, at=None, truncated=False, button=None):
        prev = self.batches[-1] if self.batches else None
        # Keep unresolved calls, compaction boundaries and long previews independent,
        # unless the user explicitly asked for the final result only.
        can_fold = (prev is not None and not prev.closed and prev._visible_records()
                    and not any(r.state in _PENDING for r in prev.records)
                    and not truncated and (not self.archived or at is not None))
        force = (not self.updates.quiet) and (truncated or not can_fold)
        if not self.updates.observe(text, at=at, force=force):
            if prev is None or prev.closed:
                # A result-only request can fold the opening as well. Its
                # disclosure must precede the prose it reveals.
                prev = self._current()
                self.panel.tools.insertWidget(self.panel.tools.indexOf(browser), prev.button, 0, Qt.AlignmentFlag.AlignLeft)
            prev.commentaries.append(browser)
            if button is not None:
                prev._commentary_buttons[browser] = button
                button.setVisible(prev.button.expanded and button.property('expandedRun') is not True)
            prev.items.append(browser)
            browser.setVisible(prev.button.expanded)
            return
        if prev is not None:
            prev.closed = True
            prev.refresh()
        elif self.intro:
            self.intro.hide()

    def remove(self, record):
        batch = self.by_id.pop(record.tool_id, None)
        if batch:
            batch.records.remove(record)
            if record in batch.items:
                batch.items.remove(record)
            batch.refresh()

    def has_content(self):
        return bool(
            self.compactions
            or self.resume_markers
            or self.standalone_thoughts
            or (self.intro and not self.intro.isHidden())
            or any(
                not b.button.isHidden()
                or any(not getattr(t, '_suppress_initial', False) for t in b.thoughts)
                for b in self.batches
            )
        )
