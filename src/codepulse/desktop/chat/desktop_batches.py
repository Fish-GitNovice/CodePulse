"""In-order, independently expandable batches of public turn activity."""
from __future__ import annotations

from collections import defaultdict
import re

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import QLabel, QSizePolicy

from codepulse.desktop.chat.desktop_activity_records import ActivityDisclosure
from codepulse.desktop.desktop_tools import tool_display, tool_icon
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.turn_presentation import opening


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
    pending = set()
    for r in records:
        name = getattr(r, 'activity_name', r.name)
        verb, unit, icon = _TYPES.get(name) or (tool_display(name)[0], '次', tool_icon(name))
        target = r.arguments.get('path') or r.arguments.get('file_path')
        key = (verb, unit, icon)
        if r.state in _PENDING:
            pending.add(key)
        groups[key].add(str(target) if target and unit in {'个文件', '张图像'} else r.tool_id)
    parts = []
    for key, targets in groups.items():
        verb, unit, _ = key
        prefix = '正在' if key in pending else '已'
        parts.append(f'{prefix}{verb} {len(targets)} {unit}')
    if len(parts) > 4:
        parts = parts[:3] + [f'另有 {len(parts) - 3} 类操作']
    return 'search', '，'.join(parts)


def _caption(records, *, force_running=False):
    ok_or_pending = 0
    problems = 0
    any_pending = bool(force_running)
    icons = []
    all_images = bool(records) and all(_is_image(r) for r in records)
    image_targets = set()
    for r in records:
        name = getattr(r, 'activity_name', r.name)
        _, _, icon = _TYPES.get(name) or (tool_display(name)[0], '次', tool_icon(name))
        active = r.state in _PENDING

        if not active and (r.failed or r.state != 'end' or not r.result):
            problems += 1
            continue
        if name == 'run' and not r._resolved_retry and r.exit_code:
            problems += 1
            continue
        if active:
            any_pending = True
        ok_or_pending += 1
        if all_images:
            target = r.arguments.get('path') or r.arguments.get('file_path')
            image_targets.add(str(target) if target else r.tool_id)
        icons.append(icon)
    if not ok_or_pending:
        return tool_icon(records[0].name), f'{problems} 项未确认成功'
    if all_images:
        count = len(image_targets) or ok_or_pending
        text = f'正在查看 {count} 张图像' if any_pending else f'已查看 {count} 张图像'
        if problems:
            text += f'，{problems} 项未确认成功'
        return 'image', text
    if 'tool_edit' in icons:
        icon = 'tool_edit'
    elif any(i in {'terminal', 'command_line'} for i in icons):
        icon = 'command_line'
    else:
        icon = icons[0]
    text = f'正在执行 {ok_or_pending} 项操作' if any_pending else f'已完成 {ok_or_pending} 项操作'
    if problems:
        text += f'，{problems} 项未确认成功'
    return icon, text


class BatchDisclosure(ActivityDisclosure):
    """Fit the clickable area to the icon, sentence and hover chevron."""
    def __init__(self, parent):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(32)
        self.setProperty('batchDisclosure', True)
        self.label_font.setWeight(QFont.Weight.Normal)
        self.label_font.setPixelSize(14)
        self._lock_label_font = True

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
        self.button = BatchDisclosure(batch.panel.process_content)
        self.button.setFixedHeight(28)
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

    def __init__(self, panel):
        self.panel = panel
        self.records = []
        self.thoughts = []
        self.explore_groups = {}
        self._record_group = {}
        self.closed = False
        self._thinking_mode = False
        self.images = None
        self.button = BatchDisclosure(panel.process_content)
        self.button.setChecked(bool(getattr(panel.window(), 'expand_activity_details', False)))
        self.button.toggled.connect(self.toggle)
        panel.tools.addWidget(self.button, 0, Qt.AlignmentFlag.AlignLeft)

    def can_show_thinking(self) -> bool:
        if self.closed or not self.panel.running or self.panel._finished:
            return False
        if self.panel._has_queued_tools():
            return False
        visible = [r for r in self.records if not r._quiet_activity]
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
        record.in_batch = True
        record.in_sub_group = False
        # Group-hide collapsed children before adding to layout so a new tool
        # row never briefly flashes visible before batch.refresh() settles it.
        record.set_grouped(True, revealed=self.button.expanded)
        record._render_title()
        self.panel.tools.addWidget(record)

    def _sync_explore_groups(self):
        runs = []
        current = []
        for r in self.records:
            if _is_explore(r):
                current.append(r)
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
        visible = [r for r in self.records if not r._quiet_activity]
        queued_active = (not self.closed) and self.panel._has_queued_active_tools()
        is_running = bool(
            visible
            and (any(r.state in _PENDING for r in visible) or queued_active)
            and self.panel.running
            and not self.panel._finished
        )
        if self._thinking_mode and not self.can_show_thinking():
            self._thinking_mode = False
        show = bool(visible or self.thoughts)
        vis_changed = self.button.isHidden() == show
        if vis_changed:
            self.button.setVisible(show)
        if not show:
            self.button.set_shimmer(False)
            return
        if self._thinking_mode:
            icon, text = None, '正在思考'
            shimmer = True
        else:
            icon, text = _caption(visible, force_running=queued_active) if visible else ('brain', '思考摘要')
            shimmer = is_running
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
        acc_desc = f'{len(visible)} 项操作，{len(self.thoughts)} 条公开摘要'
        if self.button.accessibleDescription() != acc_desc:
            self.button.setAccessibleDescription(acc_desc)
        if changed or vis_changed or shimmer_changed:
            self.button.update()


class TurnTimeline:
    """Public commentary divides the turn into independently expandable batches."""

    def __init__(self, panel, prompt, *, archived=False):
        self.panel = panel
        self.archived = archived
        self.batches = []
        self.by_id = {}
        self.compactions = []
        self.standalone_thoughts = []
        self.intro = None

    def style_intro(self):
        if self.intro:
            font = self.panel._reasoning_font()
            self.intro.setFont(font)
            theme.style_widget(self.intro, f'color:@ink; background:transparent; font-weight:400; '
                               f'font-family:{typography.font_css(font.families())}; font-size:{font.pixelSize()}px;')

    def add_compaction(self, trigger, summary):
        if self.batches:
            self.batches[-1].closed = True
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
        current = self.batches[-1] if self.batches and not self.batches[-1].closed else None
        # Keep mid-batch summaries inside the active batch while tools are running;
        # place round-level thinking directly on the timeline in chronological order.
        if current is not None and any(r.state in _PENDING for r in current.records):
            current.thoughts.append(thought)
            thought.in_batch = True
            thought.toggle.leading_symbol = 'brain'
            thought.layout().setContentsMargins(0, 3, 0, 3)
            self.panel.tools.addWidget(thought)
            thought.setVisible(current.button.expanded)
            current.refresh()
            return
        # Suppress the very first thinking block before any opening prose or tool
        # batch so the timeline opens directly with the model's real opening text.
        if current is None and not self.batches and not self.panel._runs:
            thought._suppress_initial = True
            thought.in_batch = False
            thought.hide()
            return
        if current is not None and current.records:
            current.closed = True
        thought._suppress_initial = False
        thought.in_batch = False
        self.standalone_thoughts.append(thought)
        self.panel.tools.addWidget(thought)
        thought.setVisible(True)

    def expanded_ids(self):
        return tuple(batch.records[0].tool_id for batch in self.batches
                     if batch.records and batch.button.expanded)

    def restore_expanded(self, keys):
        for batch in self.batches:
            if batch.records:
                batch.button.setChecked(batch.records[0].tool_id in keys)

    def clear_thoughts(self):
        self.standalone_thoughts.clear()
        for batch in self.batches:
            if batch.thoughts:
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

    def commentary(self):
        if self.batches:
            self.batches[-1].closed = True
            self.batches[-1].set_thinking_mode(False)
        elif self.intro:
            self.intro.hide()

    def remove(self, record):
        batch = self.by_id.pop(record.tool_id, None)
        if batch:
            batch.records.remove(record)
            batch.refresh()

    def has_content(self):
        return bool(self.compactions or self.standalone_thoughts or (self.intro and not self.intro.isHidden())
                    or any(not b.button.isHidden() for b in self.batches))
