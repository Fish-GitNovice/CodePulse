"""Global Search & Command Palette (Ctrl+K) floating glass sheet for CodePulse desktop."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, QThreadPool, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QKeySequence, QPainter, QPalette, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from codepulse.desktop.settings.desktop_settings_backdrop import present_backdrop
from codepulse.desktop.shell.desktop_shortcuts import SHADOW_MARGIN, SHEET_RADIUS, shortcut_map
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_popup import paint_popup_shadow, popup_card_border
from codepulse.desktop.theme.desktop_scaling import hold_typography
from codepulse.desktop.theme.desktop_scrollbars import RevealScrollBar, install_reveal_scrollbars
from codepulse.desktop.theme.desktop_typography import (
    apply_font_weight, control_font, draw_text_centred, set_ui_height, ui_px, visual_centre_shift,
)
from codepulse.desktop.theme.desktop_ui import MONO_STACK, navigation_font
from codepulse.desktop.workspace.desktop_workspace_data import WorkspaceJob
from codepulse.glass.dialog import GlassDialog, fit_dialog_to_screen, visible_dialog_area
from codepulse.mutations import win_long_path
from codepulse.sessions import CLIENT_DESKTOP, sessions_dir, time_ago
from codepulse.sessions_codec import _ArchiveReplay

_WHITESPACE_RE = re.compile(r"\s+")
_ITEM_ROLE = int(Qt.ItemDataRole.UserRole) + 1
_HEADER_ROLE = int(Qt.ItemDataRole.UserRole) + 2

PALETTE_SCOPES: tuple[tuple[str, str], ...] = (
    ("all", "全部"),
    ("messages", "消息正文"),
    ("sessions", "会话"),
    ("commands", "命令"),
)

_SETTINGS_SECTIONS: tuple[tuple[str, str, str, str], ...] = (
    ("general", "设置 · 通用", "语言、默认工作区与通用行为", "general 通用 设置 preferences"),
    ("appearance", "设置 · 外观与主题", "浅色/深色主题、字号与界面缩放", "appearance 外观 主题 字体 字号 theme font dark light"),
    ("shortcuts", "设置 · 快捷键", "查看与自定义键盘快捷键", "shortcuts 快捷键 keybind hotkeys"),
    ("memory", "设置 · 记忆", "查看与管理分层项目记忆和长期偏好", "memory 记忆 codepulse.md 偏好"),
    ("models", "设置 · 模型与提供商", "配置模型连接、API 密钥与默认模型", "models providers 模型 提供商 api key deepseek openai claude"),
    ("tools", "设置 · 内置工具", "管理文件、搜索、终端与联网等内置工具", "tools 工具 浏览器 ocr"),
    ("mcp", "设置 · MCP 连接器", "管理本地 stdio 与远程 HTTP MCP 服务", "mcp 连接器 server connector"),
    ("permissions", "设置 · 权限与安全", "权限档位、allow/deny 规则与信任目录", "permissions security 权限 安全 授权"),
    ("system", "设置 · 系统", "配置导入导出、诊断日志与存储位置", "system 系统 导入 导出 日志"),
    ("account", "设置 · 账号与额度", "账号资料、登录状态与提供商额度", "account quota 账号 资料 额度 余额 登录"),
)


@dataclass(frozen=True)
class PaletteItem:
    """Single actionable row inside the Command Palette."""

    kind: str  # 'action' | 'setting' | 'skill' | 'space' | 'session' | 'message'
    title: str
    subtitle: str = ""
    badge: str = ""
    icon: str = "search"
    keywords: str = ""
    project: Path | None = None
    session_id: str | None = None
    action_id: str = ""
    payload: Any = None
    match_query: str = ""
    updated_at: float = 0.0


def _tokenize_query(query: str) -> tuple[str, ...]:
    cleaned = _WHITESPACE_RE.sub(" ", str(query or "")).strip().casefold()
    if not cleaned:
        return ()
    return tuple(tok for tok in cleaned.split(" ") if tok)


def _matches_tokens(haystack: str, tokens: Sequence[str]) -> bool:
    if not tokens:
        return True
    folded = haystack.casefold()
    return all(tok in folded for tok in tokens)


def extract_message_text(record: Mapping[str, Any]) -> tuple[str, str] | None:
    """Extract ``(role_label, plain_text)`` from a serialized session message dict."""
    role = str(record.get("role") or "").strip().lower()
    if role not in {"user", "assistant"}:
        return None
    content = record.get("content")
    parts: list[str] = []
    if isinstance(content, str):
        if content.strip():
            parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, str) and block.strip():
                parts.append(block)
            elif isinstance(block, Mapping):
                btype = str(block.get("type") or "").lower()
                if btype in {"image", "image_url", "document", "thinking", "redacted_thinking"}:
                    continue
                txt = block.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt)
    if not parts:
        return None
    merged = _WHITESPACE_RE.sub(" ", " ".join(parts)).strip()
    if not merged:
        return None
    return ("你" if role == "user" else "助手"), merged


def build_snippet(text: str, query: str, *, radius: int = 44) -> str:
    """Build a compact single-line excerpt centered around the first matching token."""
    clean = _WHITESPACE_RE.sub(" ", str(text or "")).strip()
    if not clean:
        return ""
    tokens = _tokenize_query(query)
    lower = clean.casefold()
    pos = -1
    hit_len = 0
    if tokens:
        # Prefer full phrase match when present; otherwise first token match.
        phrase = " ".join(tokens)
        idx = lower.find(phrase)
        if idx >= 0:
            pos = idx
            hit_len = len(phrase)
        else:
            for tok in tokens:
                idx = lower.find(tok)
                if idx >= 0 and (pos < 0 or idx < pos):
                    pos = idx
                    hit_len = len(tok)
    if pos < 0:
        max_len = radius * 2
        return clean if len(clean) <= max_len else clean[: max_len - 1].rstrip() + "…"
    start = max(0, pos - radius)
    end = min(len(clean), pos + max(hit_len, 1) + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return f"{prefix}{clean[start:end].strip()}{suffix}"


class MessageHits(list):
    """Partial searches must not look like definitive negative results."""
    partial = False


def _record_start(handle, tail: int) -> int:
    """Expand a soft tail budget to the enclosing JSONL record, never half a snapshot."""
    pos = tail
    floor = max(0, pos - 32 * 1024 * 1024)
    while pos > floor:
        start = max(floor, pos - 65536)
        handle.seek(start)
        boundary = handle.read(pos - start).rfind(b"\n")
        if boundary >= 0:
            return start + boundary + 1
        pos = start
    if floor:
        # Exceptionally large record. Skip its suffix without allocating it.
        handle.seek(tail)
        while chunk := handle.readline(65536):
            if chunk.endswith(b"\n"):
                break
        return handle.tell()
    return 0


def _extract_archive_messages(archive: Path, *, max_tail_bytes: int = 4 * 1024 * 1024,
                              hits=None, cancel_check=None) -> tuple[str, list[tuple[str, str]]]:
    """Use the same replacement, tool-chain and title semantics as opening a chat."""
    replay = _ArchiveReplay()
    partial = False
    try:
        with win_long_path(archive).open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            start = _record_start(handle, max(0, size - max_tail_bytes))
            handle.seek(start)
            partial = start > 0
            for raw in handle:
                if cancel_check and cancel_check():
                    return "", []
                if replay.feed(raw):
                    partial = False  # A full replacement supersedes any omitted prefix.
        meta = replay.meta(archive, archive.parent.name)
    except (OSError, ValueError, RecursionError):
        if hits is not None:
            hits.partial = True
        return "", []
    if hits is not None and (partial or replay.stopped):
        hits.partial = True
    extracted = []
    for message in replay.messages:
        pair = extract_message_text({"role": message.role, "content": message.content})
        if pair is not None:
            extracted.append(pair)
    return meta.title, extracted


def search_desktop_messages(
    projects: Sequence[tuple[Path, str]],
    query: str,
    *,
    live_session: tuple[Path, str, str, Sequence[tuple[str, str]]] | None = None,
    limit: int = 24,
    max_sessions: int = 160,
    max_file_bytes: int = 4 * 1024 * 1024,
    cancel_check: Callable[[], bool] | None = None,
) -> list[PaletteItem]:
    """Full-text search across desktop conversation histories in all given project spaces."""
    tokens = _tokenize_query(query)
    if not tokens:
        return []

    results = MessageHits()
    seen_keys: set[tuple[str, str]] = set()

    # 1. Check live in-memory conversation first (covers unsaved or active turns).
    if live_session is not None:
        live_proj, live_sid, live_title, live_messages = live_session
        proj_key = os.path.normcase(str(live_proj))
        space_name = next(
            (name for p, name in projects if os.path.normcase(str(p)) == proj_key),
            live_proj.name or "当前空间",
        )
        matched_pairs = [
            (role_label, text)
            for role_label, text in live_messages
            if _matches_tokens(text, tokens)
        ]
        if matched_pairs:
            role_label, text = matched_pairs[-1]
            snippet = build_snippet(text, query)
            count = len(matched_pairs)
            badge = f"{space_name} · 匹配 {count} 处" if count > 1 else space_name
            results.append(
                PaletteItem(
                    kind="message",
                    title=live_title or "当前会话",
                    subtitle=f"{role_label}：{snippet}",
                    badge=badge,
                    icon="rail_chat",
                    project=live_proj,
                    session_id=live_sid or None,
                    match_query=query,
                    updated_at=time.time(),
                )
            )
        if live_sid:
            seen_keys.add((proj_key, live_sid))

    # 2. Gather candidate desktop archives across all spaces, sorted newest-first.
    candidates: list[tuple[float, Path, str, str, Path]] = []
    visited_roots: set[str] = set()
    for proj_path, space_name in projects:
        if cancel_check is not None and cancel_check():
            return results
        root = sessions_dir(proj_path, CLIENT_DESKTOP)
        root_key = os.path.normcase(str(root))
        if root_key in visited_roots:
            continue
        visited_roots.add(root_key)
        io_root = win_long_path(root)
        try:
            if not io_root.is_dir():
                continue
            with os.scandir(io_root) as it:
                for entry in it:
                    if cancel_check is not None and cancel_check():
                        return results
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    sid = entry.name
                    if (os.path.normcase(str(proj_path)), sid) in seen_keys:
                        continue
                    archive = root / sid / "conversation.jsonl"
                    io_archive = win_long_path(archive)
                    try:
                        st = io_archive.stat()
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    candidates.append((st.st_mtime, proj_path, space_name, sid, archive))
        except OSError:
            continue

    candidates.sort(key=lambda item: item[0], reverse=True)

    # 3. Scan newest sessions up to cap.
    results.partial = len(candidates) > max_sessions
    for mtime, proj_path, space_name, sid, archive in candidates[:max_sessions]:
        if cancel_check is not None and cancel_check():
            return results
        if len(results) >= limit:
            results.partial = True
            break
        title, messages = _extract_archive_messages(
            archive, max_tail_bytes=max_file_bytes, hits=results, cancel_check=cancel_check)
        if not messages:
            continue
        matched_pairs = [
            (role_label, text)
            for role_label, text in messages
            if _matches_tokens(text, tokens)
        ]
        if not matched_pairs:
            continue
        role_label, text = matched_pairs[-1]
        snippet = build_snippet(text, query)
        count = len(matched_pairs)
        stamp = time_ago(mtime).replace(" ", "")
        badge = f"{space_name} · {count} 处" if count > 1 else f"{space_name} · {stamp}"
        results.append(
            PaletteItem(
                kind="message",
                title=title,
                subtitle=f"{role_label}：{snippet}",
                badge=badge,
                icon="rail_chat",
                project=proj_path,
                session_id=sid,
                match_query=query,
                updated_at=mtime,
            )
        )

    return results


# Background full-text search uses CodePulse's shared WorkspaceJob + QThreadPool.


class _ScopePillButton(QPushButton):
    """Compact pill tab for filtering Command Palette result scopes."""

    def __init__(self, key: str, label: str, parent: QWidget | None = None) -> None:
        super().__init__(label, parent)
        self.scope_key = key
        self._hovered = False
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        set_ui_height(self, 26)
        self.setFont(navigation_font(12, 500))
        self.setStyleSheet("QPushButton { background:transparent; border:none; padding:0; }")

    def sizeHint(self) -> QSize:
        fm = QFontMetricsF(self.font())
        return QSize(round(fm.horizontalAdvance(self.text())) + ui_px(24), ui_px(26))

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        self._hovered = False
        super().leaveEvent(event)
        self.update()

    def apply_style(self) -> None:
        self.setFont(navigation_font(12, 500))
        self.updateGeometry()
        self.update()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            radius = rect.height() / 2.0
            checked = self.isChecked()
            if checked:
                theme.paint_surface(
                    painter,
                    rect,
                    radius,
                    fill=theme.token_color("session_selected"),
                    border="border",
                )
                text_color = theme.token_color("ink")
            elif self._hovered or self.underMouse():
                theme.paint_surface(
                    painter,
                    rect,
                    radius,
                    fill=theme.token_color("sidebar_hover"),
                    border=None,
                )
                text_color = theme.token_color("ink")
            else:
                text_color = theme.token_color("muted")
            painter.setFont(self.font())
            painter.setPen(text_color)
            draw_text_centred(painter, rect, self.text(), Qt.AlignmentFlag.AlignCenter)


class _PaletteItemDelegate(QStyledItemDelegate):
    """Crisp 2-line result row + compact section heading renderer."""

    HEADER_HEIGHT = 26
    ROW_HEIGHT_COMPACT = 42
    ROW_HEIGHT_DOUBLE = 54

    def __init__(self, parent: QListWidget | None = None) -> None:
        super().__init__(parent)

    def sizeHint(self, option, index) -> QSize:
        if index.data(_HEADER_ROLE):
            return QSize(200, ui_px(self.HEADER_HEIGHT))
        item: PaletteItem | None = index.data(_ITEM_ROLE)
        if item is not None and item.subtitle:
            return QSize(200, ui_px(self.ROW_HEIGHT_DOUBLE))
        return QSize(200, ui_px(self.ROW_HEIGHT_COMPACT))

    @staticmethod
    def _draw_highlighted_text(
        painter: QPainter,
        rect: QRectF,
        text: str,
        font: QFont,
        base_color: QColor,
        highlight_color: QColor,
        query: str,
    ) -> None:
        fm = QFontMetricsF(font)
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(1.0, rect.width()))
        tokens = _tokenize_query(query)
        if not tokens or not elided:
            painter.setFont(font)
            painter.setPen(base_color)
            draw_text_centred(painter, rect, elided, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            return

        # Find non-overlapping match spans in the elided string.
        folded = elided.casefold()
        spans: list[tuple[int, int]] = []
        for tok in sorted(tokens, key=len, reverse=True):
            start = 0
            while True:
                idx = folded.find(tok, start)
                if idx < 0:
                    break
                end = idx + len(tok)
                if not any(not (end <= s or idx >= e) for s, e in spans):
                    spans.append((idx, end))
                start = end
        if not spans:
            painter.setFont(font)
            painter.setPen(base_color)
            draw_text_centred(painter, rect, elided, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            return

        spans.sort()
        bold_font = QFont(font)
        apply_font_weight(bold_font, QFont.Weight.Bold)
        bold_fm = QFontMetricsF(bold_font)

        # Keep every highlighted and plain segment on one optically centred baseline.
        painter.save()
        painter.translate(0.0, -visual_centre_shift(font))
        x = rect.left()
        cursor = 0
        max_right = rect.right()
        for s, e in spans:
            if s > cursor and x < max_right:
                seg = elided[cursor:s]
                seg_w = fm.horizontalAdvance(seg)
                painter.setFont(font)
                painter.setPen(base_color)
                painter.drawText(
                    QRectF(x, rect.top(), max(0.0, max_right - x), rect.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    seg,
                )
                x += seg_w
            if x < max_right:
                seg = elided[s:e]
                seg_w = bold_fm.horizontalAdvance(seg)
                painter.setFont(bold_font)
                painter.setPen(highlight_color)
                painter.drawText(
                    QRectF(x, rect.top(), max(0.0, max_right - x), rect.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    seg,
                )
                x += seg_w
            cursor = e
        if cursor < len(elided) and x < max_right:
            seg = elided[cursor:]
            painter.setFont(font)
            painter.setPen(base_color)
            painter.drawText(
                QRectF(x, rect.top(), max(0.0, max_right - x), rect.height()),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                seg,
            )
        painter.restore()

    def paint(self, painter: QPainter, option, index) -> None:
        from codepulse.desktop.shell.desktop_aether import glyph
        from codepulse.desktop.shell.desktop_activity_rail import ensure_rail_icons

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        header_text = index.data(_HEADER_ROLE)
        if header_text:
            h_font = navigation_font(11, 500)
            painter.setFont(h_font)
            painter.setPen(theme.token_color("muted"))
            h_rect = QRectF(option.rect).adjusted(ui_px(10), ui_px(4), -ui_px(10), 0)
            draw_text_centred(painter, h_rect, str(header_text), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            painter.restore()
            return

        item: PaletteItem | None = index.data(_ITEM_ROLE)
        if item is None:
            painter.restore()
            return

        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        card = QRectF(option.rect).adjusted(ui_px(2), ui_px(1.5), -ui_px(2), -ui_px(1.5))

        if selected or hovered:
            fill = theme.token_color("session_selected" if selected else "sidebar_hover")
            theme.paint_surface(painter, card, 9.0, fill=fill, border=None)

        ensure_rail_icons()
        icon_size = ui_px(16)
        icon_x = round(card.left() + ui_px(10))
        icon_y = round(card.center().y() - icon_size / 2.0)
        icon_tone = "ink" if selected else "muted"
        dpr = option.widget.devicePixelRatioF() if option.widget is not None else 1.0
        try:
            glyph(item.icon, theme.token(icon_tone), dpr, size=icon_size).paint(
                painter, icon_x, icon_y, icon_size, icon_size,
            )
        except Exception:
            glyph("search", theme.token(icon_tone), dpr, size=icon_size).paint(
                painter, icon_x, icon_y, icon_size, icon_size,
            )

        text_left = card.left() + ui_px(36)
        text_right = card.right() - ui_px(10)

        # Right-aligned pill badge or shortcut cap.
        if item.badge:
            is_shortcut = item.kind == "action" and ("Ctrl" in item.badge or "Esc" in item.badge or "Alt" in item.badge)
            badge_font = QFont(MONO_STACK[0] if is_shortcut else control_font(11).family(), 10)
            badge_font.setPixelSize(ui_px(11))
            badge_fm = QFontMetricsF(badge_font)
            badge_txt = badge_fm.elidedText(item.badge, Qt.TextElideMode.ElideRight, ui_px(150))
            pad_x = ui_px(7)
            bw = badge_fm.horizontalAdvance(badge_txt) + pad_x * 2
            bh = ui_px(20)
            bx = text_right - bw
            by = card.top() + (ui_px(8) if item.subtitle else (card.height() - bh) / 2.0)
            badge_rect = QRectF(bx, by, bw, bh)
            if is_shortcut:
                theme.paint_surface(
                    painter,
                    badge_rect,
                    5.5,
                    fill=theme.token_color("selected"),
                    border="border",
                )
            else:
                pill_fill = QColor(theme.token_color("sidebar_hover"))
                pill_fill.setAlpha(190 if selected else 145)
                theme.paint_surface(painter, badge_rect, 6.0, fill=pill_fill, border=None)
            painter.setFont(badge_font)
            painter.setPen(theme.token_color("ink_soft" if is_shortcut else "muted"))
            draw_text_centred(painter, badge_rect, badge_txt, Qt.AlignmentFlag.AlignCenter)
            text_right = bx - ui_px(8)

        avail_w = max(20.0, text_right - text_left)
        title_font = navigation_font(13, 500)
        title_color = theme.token_color("ink")
        accent_color = theme.token_color("accent")

        if item.subtitle:
            title_rect = QRectF(text_left, card.top() + ui_px(6), avail_w, ui_px(20))
            sub_rect = QRectF(text_left, card.top() + ui_px(27), card.right() - ui_px(10) - text_left, ui_px(19))
            self._draw_highlighted_text(
                painter, title_rect, item.title, title_font, title_color, accent_color, item.match_query,
            )
            sub_font = control_font(12)
            self._draw_highlighted_text(
                painter,
                sub_rect,
                item.subtitle,
                sub_font,
                theme.token_color("muted"),
                accent_color,
                item.match_query,
            )
        else:
            title_rect = QRectF(text_left, card.top(), avail_w, card.height())
            self._draw_highlighted_text(
                painter, title_rect, item.title, title_font, title_color, accent_color, item.match_query,
            )

        painter.restore()


class CommandPaletteDialog(GlassDialog):
    """Spotlight-style global search & command palette dialog (Ctrl+K)."""

    CARD_WIDTH = 620
    CARD_HEIGHT = 472

    def __init__(self, host_window) -> None:
        super().__init__(host_window)
        self.host = host_window
        self.setObjectName("commandPaletteDialog")
        self.setWindowTitle("搜索与命令")
        # 采用非模态窗 + 宿主压暗背板（SettingsBackdrop），既视觉分层压暗底层页面、
        # 阻断底层交互，又支持点击窗口任意空白处直接关闭面板。
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self._keep_centered = False
        self._backdrop = None

        self._scope = "all"
        self._generation = 0
        self._jobs: dict[int, WorkspaceJob] = {}
        self._message_hits: list[PaletteItem] = []
        self._search_partial = False
        self._searching_messages = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(110)
        self._search_timer.timeout.connect(self._launch_message_search)

        self.shadow = ui_px(SHADOW_MARGIN)
        self.sheet_radius = ui_px(SHEET_RADIUS)
        self.corner_radius = self.shadow + self.sheet_radius
        inset = self.shadow

        with hold_typography(self):
            root = QVBoxLayout(self)
            root.setContentsMargins(
                inset + ui_px(14),
                inset + ui_px(12),
                inset + ui_px(14),
                inset + ui_px(10),
            )
            root.setSpacing(ui_px(8))

            root.addLayout(self._build_search_row())
            root.addLayout(self._build_scope_row())

            self._top_rule = QFrame(self)
            self._top_rule.setFixedHeight(1)
            root.addWidget(self._top_rule)

            self.results_list = QListWidget(self)
            self.results_list.setObjectName("commandPaletteList")
            self.results_list.setFrameShape(QFrame.Shape.NoFrame)
            self.results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.results_list.setMouseTracking(True)
            self.results_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.results_list.setItemDelegate(_PaletteItemDelegate(self.results_list))
            install_reveal_scrollbars(self.results_list, width=RevealScrollBar.HANDLE_WIDTH + 2)
            self.results_list.itemClicked.connect(self._activate_list_item)
            self.results_list.itemActivated.connect(self._activate_list_item)
            root.addWidget(self.results_list, 1)

            self._empty_label = QLabel("没有找到匹配的历史消息、会话或命令", self)
            self._empty_label.setObjectName("commandPaletteEmpty")
            self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._empty_label.hide()
            root.addWidget(self._empty_label, 1)

            self._bottom_rule = QFrame(self)
            self._bottom_rule.setFixedHeight(1)
            root.addWidget(self._bottom_rule)

            root.addLayout(self._build_footer_row())

            self.set_responsive_size(
                ui_px(self.CARD_WIDTH) + 2 * inset,
                ui_px(self.CARD_HEIGHT) + 2 * inset,
                scale_ui_px=False,
                min_floor_w=ui_px(360) + 2 * inset,
                min_floor_h=ui_px(280) + 2 * inset,
            )

        self._toggle_shortcut = QShortcut(QKeySequence("Ctrl+K"), self, activated=self.reject)
        self.apply_theme()

    def _build_search_row(self) -> QHBoxLayout:
        from codepulse.desktop.shell.desktop_aether import glyph

        row = QHBoxLayout()
        row.setContentsMargins(ui_px(4), 0, ui_px(4), 0)
        row.setSpacing(ui_px(6))

        self.search_input = QLineEdit(self)
        self.search_input.setObjectName("commandPaletteInput")
        self.search_input.setPlaceholderText("搜索历史消息正文、会话、空间、技能或命令…")
        self.search_input.setAccessibleName("全局搜索与命令")
        self._search_icon_action = self.search_input.addAction(
            glyph("search", theme.token("muted"), self.devicePixelRatioF(), 16),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        set_ui_height(self.search_input, 36)
        self.search_input.textChanged.connect(self._on_query_changed)
        self.search_input.installEventFilter(self)
        row.addWidget(self.search_input, 1)

        self.clear_button = QPushButton("×", self)
        self.clear_button.setObjectName("commandPaletteClear")
        self.clear_button.setAccessibleName("清空搜索")
        self.clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clear_button.setFixedSize(ui_px(24), ui_px(24))
        self.clear_button.clicked.connect(self.search_input.clear)
        self.clear_button.hide()
        row.addWidget(self.clear_button, 0, Qt.AlignmentFlag.AlignVCenter)
        return row

    def _build_scope_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(ui_px(4), 0, ui_px(4), 0)
        row.setSpacing(ui_px(4))
        self._scope_buttons: dict[str, _ScopePillButton] = {}
        for key, label in PALETTE_SCOPES:
            btn = _ScopePillButton(key, label, self)
            btn.setChecked(key == self._scope)
            btn.clicked.connect(lambda _c=False, k=key: self.set_scope(k))
            self._scope_buttons[key] = btn
            row.addWidget(btn)
        row.addStretch(1)
        self._status_label = QLabel("", self)
        self._status_label.setObjectName("commandPaletteStatus")
        self._status_label.setFont(control_font(11))
        row.addWidget(self._status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        return row

    def _build_footer_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(ui_px(6), ui_px(2), ui_px(6), 0)
        row.setSpacing(ui_px(8))
        self._hint_left = QLabel("↑↓ 选择  ·  Enter 打开  ·  Tab 切换范围", self)
        self._hint_left.setObjectName("commandPaletteHint")
        self._hint_left.setFont(control_font(11))
        row.addWidget(self._hint_left)
        row.addStretch(1)
        self._hint_right = QLabel("Esc 关闭", self)
        self._hint_right.setObjectName("commandPaletteHint")
        self._hint_right.setFont(control_font(11))
        row.addWidget(self._hint_right)
        return row

    def apply_theme(self) -> None:
        from codepulse.desktop.shell.desktop_aether import glyph

        self._search_icon_action.setIcon(glyph("search", theme.token("muted"), self.devicePixelRatioF(), 16))
        theme.style_widget(
            self.search_input,
            "QLineEdit { background:transparent; border:none; color:@ink;"
            " padding:0 6px; font-size:14px; font-weight:400; }",
        )
        pal = self.search_input.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, theme.token_color("faint"))
        self.search_input.setPalette(pal)
        theme.style_widget(
            self.clear_button,
            "QPushButton { background:transparent; border:none; border-radius:6px;"
            " color:@muted; font-size:16px; padding:0; }"
            "QPushButton:hover { background:@sidebar_hover; color:@ink; }",
        )
        for btn in self._scope_buttons.values():
            btn.apply_style()
        rule_qss = "QFrame { background:@divider; border:none; }"
        theme.style_widget(self._top_rule, rule_qss)
        theme.style_widget(self._bottom_rule, rule_qss)
        theme.style_widget(
            self.results_list,
            "QListWidget { background:transparent; border:none; outline:none; padding:2px 0; }"
            "QListWidget::item { border:none; padding:0; margin:0; }",
        )
        theme.style_widget(
            self._empty_label,
            "QLabel { background:transparent; border:none; color:@muted; font-size:13px; }",
        )
        theme.style_widget(
            self._status_label,
            "QLabel { background:transparent; border:none; color:@muted; font-size:11px; }",
        )
        for lbl in (self._hint_left, self._hint_right):
            theme.style_widget(
                lbl,
                "QLabel { background:transparent; border:none; color:@faint; font-size:11px; }",
            )
        self.results_list.viewport().update()
        self.update()

    def set_toggle_shortcut(self, sequence: str) -> None:
        seq = str(sequence or "").strip()
        if seq and isValid(self._toggle_shortcut):
            self._toggle_shortcut.setKey(QKeySequence(seq))

    def set_scope(self, scope: str) -> None:
        if scope not in self._scope_buttons:
            return
        self._scope = scope
        for key, btn in self._scope_buttons.items():
            btn.setChecked(key == scope)
        self._rebuild_list()
        if self._scope in {"all", "messages"} and self.search_input.text().strip():
            self._schedule_message_search()

    def _cycle_scope(self, step: int = 1) -> None:
        keys = [k for k, _ in PALETTE_SCOPES]
        idx = keys.index(self._scope) if self._scope in keys else 0
        self.set_scope(keys[(idx + step) % len(keys)])

    def open_palette(self, initial_query: str = "") -> None:
        self.apply_theme()
        self._scope = "all"
        for key, btn in self._scope_buttons.items():
            btn.setChecked(key == self._scope)
        self._message_hits = []
        self._search_partial = False
        self._searching_messages = False
        self.search_input.setText(initial_query)
        self._rebuild_list()
        if initial_query.strip():
            self._schedule_message_search()
        self._position_in_host()
        self.show()
        self.raise_()
        self.activateWindow()
        self.search_input.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search_input.selectAll()
        self._sync_rail()

    def _apply_responsive_geometry(self, *, center: bool = False):
        super()._apply_responsive_geometry(center=False)
        if self.isVisible():
            self._position_in_host()

    def _position_in_host(self) -> None:
        host = self.host
        if host is None or not isValid(host):
            return
        area = visible_dialog_area(self) or host.frameGeometry()
        x = area.center().x() - self.width() // 2
        y = area.top() + max(ui_px(48), int(area.height() * 0.14)) - self.shadow
        x = max(area.left(), min(x, area.right() + 1 - self.width()))
        y = max(area.top(), min(y, area.bottom() + 1 - self.height()))
        self.move(x, y)

    def _dismiss_backdrop(self) -> None:
        backdrop = self._backdrop
        self._backdrop = None
        if backdrop is not None and isValid(backdrop):
            backdrop.dismiss(id(self))

    def showEvent(self, event) -> None:
        host = self.host
        if self._host_watched is None and host is not None and isValid(host):
            self._host_watched = host
            host.installEventFilter(self)
        super().showEvent(event)
        self._position_in_host()
        fit_dialog_to_screen(self, position=self.pos())
        if host is not None and isValid(host) and host.isVisible():
            self._backdrop = present_backdrop(self, host, reveal=True)
        self._sync_rail()

    def _sync_rail(self) -> None:
        rail = getattr(self.host, "left_rail", None)
        if rail is not None and isValid(rail):
            rail.sync_state()

    def _stop_worker(self) -> None:
        self._search_timer.stop()
        for job in list(self._jobs.values()):
            job.cancelled.set()
        self._jobs.clear()
        self._searching_messages = False

    def done(self, result: int) -> None:
        self._dismiss_backdrop()
        self._stop_worker()
        super().done(result)
        self._sync_rail()

    def hideEvent(self, event) -> None:
        self._dismiss_backdrop()
        self._stop_worker()
        super().hideEvent(event)
        self._sync_rail()

    def closeEvent(self, event) -> None:
        self._dismiss_backdrop()
        self._stop_worker()
        super().closeEvent(event)
        self._sync_rail()

    def mousePressEvent(self, event) -> None:
        # Clicking the outer shadow margin dismisses the palette cleanly.
        card = QRectF(self.rect()).adjusted(self.shadow, self.shadow, -self.shadow, -self.shadow)
        if not card.contains(event.position()):
            self.reject()
            event.accept()
            return
        super().mousePressEvent(event)

    def eventFilter(self, watched, event) -> bool:
        if watched is self._host_watched and event.type() == QEvent.Type.Move and self.isVisible():
            self._position_in_host()
            return False
        search_input = getattr(self, "search_input", None)
        if search_input is not None and watched is search_input and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Down:
                self._move_selection(1)
                return True
            if key == Qt.Key.Key_Up:
                self._move_selection(-1)
                return True
            if key == Qt.Key.Key_PageDown:
                self._move_selection(5)
                return True
            if key == Qt.Key.Key_PageUp:
                self._move_selection(-5)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._activate_current()
                return True
            if key == Qt.Key.Key_Tab:
                self._cycle_scope(1)
                return True
            if key == Qt.Key.Key_Backtab:
                self._cycle_scope(-1)
                return True
            if key == Qt.Key.Key_Escape:
                self.reject()
                return True
        return super().eventFilter(watched, event)

    def _on_query_changed(self, text: str) -> None:
        has_text = bool(text.strip())
        self.clear_button.setVisible(has_text)
        self._generation += 1
        self._message_hits = []
        self._search_partial = False
        self._searching_messages = False
        self._rebuild_list()
        if has_text and self._scope in {"all", "messages"}:
            self._schedule_message_search()
        else:
            self._stop_worker()

    def _schedule_message_search(self) -> None:
        self._search_timer.stop()
        self._searching_messages = True
        self._update_status_label()
        self._search_timer.start()

    def _collect_projects(self) -> list[tuple[Path, str]]:
        from codepulse.desktop.shell.desktop_usage import collect_usage_projects

        raw = collect_usage_projects(self.host)
        seen: set[str] = set()
        unique: list[tuple[Path, str]] = []
        for path, name in raw:
            key = os.path.normcase(str(path))
            if key not in seen:
                seen.add(key)
                unique.append((Path(path), name))
        return unique

    def _live_session_snapshot(self) -> tuple[Path, str, str, tuple[tuple[str, str], ...]] | None:
        host = self.host
        conv = getattr(host, "conversation", None)
        proj = getattr(host, "project", None)
        if conv is None or proj is None:
            return None
        raw_msgs = getattr(conv, "messages", None)
        msgs = raw_msgs() if callable(raw_msgs) else (raw_msgs or ())
        if not msgs:
            return None
        pairs: list[tuple[str, str]] = []
        for msg in msgs:
            role = getattr(msg, "role", "")
            if role not in {"user", "assistant"}:
                continue
            content = getattr(msg, "content", "")
            text = _WHITESPACE_RE.sub(" ", str(content or "")).strip()
            if text:
                pairs.append(("你" if role == "user" else "助手", text))
        if not pairs:
            return None
        sid = str(getattr(host, "session_id", "") or "")
        title = ""
        chat_title = getattr(host, "chat_title", None)
        if chat_title is not None and hasattr(chat_title, "text"):
            title = str(chat_title.text() or "").strip()
        return Path(proj), sid, title or "当前会话", tuple(pairs)

    def _launch_message_search(self) -> None:
        query = self.search_input.text().strip()
        if not query or self._scope not in {"all", "messages"}:
            self._searching_messages = False
            self._update_status_label()
            return
        self._stop_worker()
        self._searching_messages = True
        self._update_status_label()
        gen = self._generation
        projects = tuple(self._collect_projects())
        live = self._live_session_snapshot()

        def _work(cancelled: threading.Event) -> list[PaletteItem]:
            return search_desktop_messages(
                projects,
                query,
                live_session=live,
                cancel_check=cancelled.is_set,
            )

        job = WorkspaceJob("palette_search", gen, _work)
        self._jobs[gen] = job
        job.signals.completed.connect(self._on_message_job_completed)
        QThreadPool.globalInstance().start(job)

    def _on_message_job_completed(self, payload: object) -> None:
        if not isinstance(payload, tuple) or len(payload) != 4:
            return
        _kind, generation, result, _error = payload
        self._jobs.pop(generation, None)
        if generation != self._generation or not isValid(self):
            return
        self._searching_messages = False
        self._search_partial = bool(_error or getattr(result, "partial", False))
        self._message_hits = list(result) if isinstance(result, list) else []
        self._rebuild_list(preserve_selection=True)

    def _build_actions(self, query: str) -> list[PaletteItem]:
        keys = shortcut_map(getattr(self.host, "_settings", None))
        dark_now = theme.is_dark()
        raw_actions: list[PaletteItem] = [
            PaletteItem(
                "action", "新建任务", "在当前空间开启一段新对话",
                keys.get("newChat", "Ctrl+N"), "new_task",
                "new chat task 新建 对话 任务", action_id="new_chat", match_query=query,
            ),
            PaletteItem(
                "action", "回到对话", "切回当前主对话界面",
                "", "rail_chat", "chat home 对话 聊天 主页 返回",
                action_id="open_home", match_query=query,
            ),
            PaletteItem(
                "action", "通知中心", "查看待授权、异常与已完成的跨会话通知",
                "", "rail_bell", "inbox notifications 收件箱 通知 授权 待处理",
                action_id="open_inbox", match_query=query,
            ),
            PaletteItem(
                "action", "任务中心", "查看 AI 会话、后台进程与预览服务",
                "", "rail_pulse", "tasks runtime 运行 进程 任务中心",
                action_id="open_runtime", match_query=query,
            ),
            PaletteItem(
                "action", "系统诊断", "查看模型请求、异常、日志与环境体检",
                "", "rail_pulse", "runtime diagnostics doctor 运行与诊断 体检 日志",
                action_id="open_diagnostics", match_query=query,
            ),
            PaletteItem(
                "action", "定时任务", "管理单次与周期后台自动化任务",
                "", "clock", "schedules automation cron 定时 自动化 计划任务",
                action_id="open_automation", match_query=query,
            ),
            PaletteItem(
                "action", "插件市场与扩展", "管理内置插件、市场源与已安装扩展",
                "", "rail_puzzle", "plugins marketplace 扩展 插件 市场 透明主题 额度",
                action_id="open_plugins", match_query=query,
            ),
            PaletteItem(
                "action", "用量统计", "查看 Token 消耗、费用趋势与模型健康度",
                "", "rail_usage", "usage stats tokens cost 用量 统计 费用 额度",
                action_id="open_usage", match_query=query,
            ),
            PaletteItem(
                "action", "打开偏好设置", "模型、外观、记忆、MCP 与安全权限配置",
                keys.get("openPrefs", "Ctrl+,"), "settings",
                "settings preferences 设置 偏好", action_id="open_settings", match_query=query,
            ),
            PaletteItem(
                "action",
                "切换为浅色主题" if dark_now else "切换为深色主题",
                "即时切换明暗配色模式",
                "", "settings_appearance",
                "theme dark light 主题 浅色 深色 暗色 切换 外观",
                action_id="toggle_theme", match_query=query,
            ),
            PaletteItem(
                "action", "显示 / 收起项目栏", "折叠或展开左侧空间与会话列表",
                keys.get("toggleLeftSide", "Ctrl+\\"), "settings_workspace",
                "sidebar toggle 侧栏 项目栏 折叠 展开", action_id="toggle_sidebar", match_query=query,
            ),
            PaletteItem(
                "action", "显示 / 收起右侧栏", "打开或关闭右侧代码预览、文件与终端工作台",
                keys.get("toggleSide", "Ctrl+B"), "settings_workspace",
                "workspace files diff terminal 右侧栏 工作台 文件 终端",
                action_id="toggle_workspace", match_query=query,
            ),
            PaletteItem(
                "action", "键盘快捷键", "查看全部可用快捷键速查表",
                keys.get("openShortcuts", "Ctrl+/"), "settings_shortcuts",
                "shortcuts help 快捷键 帮助", action_id="open_shortcuts", match_query=query,
            ),
        ]
        tokens = _tokenize_query(query)
        if not tokens:
            return raw_actions[:8]
        return [
            item for item in raw_actions
            if _matches_tokens(f"{item.title} {item.subtitle} {item.keywords} {item.badge}", tokens)
        ]

    def _build_setting_items(self, query: str) -> list[PaletteItem]:
        tokens = _tokenize_query(query)
        if not tokens:
            return []
        out: list[PaletteItem] = []
        for cat_id, title, subtitle, keywords in _SETTINGS_SECTIONS:
            if _matches_tokens(f"{title} {subtitle} {keywords}", tokens):
                out.append(
                    PaletteItem(
                        kind="setting",
                        title=title,
                        subtitle=subtitle,
                        badge="设置",
                        icon=f"settings_{cat_id}" if cat_id in {"appearance", "memory", "models", "tools", "mcp", "permissions", "shortcuts"} else "settings",
                        keywords=keywords,
                        action_id="open_setting_section",
                        payload=cat_id,
                        match_query=query,
                    )
                )
        return out

    def _build_skill_items(self, query: str) -> list[PaletteItem]:
        tokens = _tokenize_query(query)
        if not tokens:
            return []
        menus = getattr(self.host, "_composer_menus", None)
        if menus is None or not callable(getattr(menus, "skill_catalog", None)):
            return []
        try:
            catalog = menus.skill_catalog() or ()
        except Exception:
            return []
        out: list[PaletteItem] = []
        for entry in catalog:
            name = str(getattr(entry, "name", "") or "").strip()
            desc = str(getattr(entry, "description", "") or "").strip()
            if not name:
                continue
            if _matches_tokens(f"{name} {desc} skill 技能", tokens):
                out.append(
                    PaletteItem(
                        kind="skill",
                        title=f"/{name}",
                        subtitle=desc or "激活技能工作流",
                        badge="技能",
                        icon="rail_puzzle",
                        action_id="activate_skill",
                        payload=entry,
                        match_query=query,
                    )
                )
        return out[:8]

    def _build_space_items(self, query: str) -> list[PaletteItem]:
        tokens = _tokenize_query(query)
        projects = self._collect_projects()
        current_key = os.path.normcase(str(getattr(self.host, "project", "") or ""))
        out: list[PaletteItem] = []
        for path, name in projects:
            if tokens and not _matches_tokens(f"{name} {path} space 空间 项目", tokens):
                continue
            is_cur = os.path.normcase(str(path)) == current_key
            out.append(
                PaletteItem(
                    kind="space",
                    title=name,
                    subtitle=str(path),
                    badge="当前空间" if is_cur else "空间",
                    icon="settings_workspace",
                    project=path,
                    action_id="switch_space",
                    match_query=query,
                )
            )
        return out[:6] if not tokens else out[:10]

    def _build_session_items(self, query: str) -> list[PaletteItem]:
        tokens = _tokenize_query(query)
        nav = getattr(self.host, "sidebar_navigation", None)
        entries = list(getattr(nav, "entries", ()) or ()) if nav is not None else []
        registry = getattr(self.host, "project_registry", None)
        out: list[PaletteItem] = []
        for session, project in entries:
            title = (
                nav.title(session)
                if nav is not None and callable(getattr(nav, "title", None))
                else str(getattr(session, "title", "") or "未命名会话")
            )
            preview = str(getattr(session, "preview", "") or "").strip()
            proj_path = Path(project)
            space_name = (
                registry.display_name(proj_path)
                if registry is not None and callable(getattr(registry, "display_name", None))
                else proj_path.name
            )
            if tokens and not _matches_tokens(f"{title} {preview} {space_name}", tokens):
                continue
            updated = float(getattr(session, "updated_at", 0.0) or 0.0)
            stamp = time_ago(updated).replace(" ", "") if updated else ""
            badge = f"{space_name} · {stamp}" if stamp else space_name
            out.append(
                PaletteItem(
                    kind="session",
                    title=title,
                    subtitle=preview if preview and preview != title else "",
                    badge=badge,
                    icon="rail_chat",
                    project=proj_path,
                    session_id=str(getattr(session, "session_id", "") or ""),
                    match_query=query,
                    updated_at=updated,
                )
            )
        return out[:6] if not tokens else out[:14]

    def _rebuild_list(self, *, preserve_selection: bool = False) -> None:
        query = self.search_input.text().strip()
        prev_key = None
        if preserve_selection:
            cur = self.results_list.currentItem()
            if cur is not None:
                prev_item: PaletteItem | None = cur.data(_ITEM_ROLE)
                if prev_item is not None:
                    prev_key = (prev_item.kind, prev_item.action_id, prev_item.session_id, prev_item.title)

        sections: list[tuple[str, list[PaletteItem]]] = []
        if self._scope == "messages":
            if query:
                if self._message_hits:
                    sections.append(("消息正文匹配", self._message_hits))
            else:
                recent = self._build_session_items("")
                if recent:
                    sections.append(("输入关键词可跨空间全文检索消息正文 · 最近会话", recent))
        elif self._scope == "sessions":
            sessions = self._build_session_items(query)
            if sessions:
                sections.append(("会话" if query else "最近会话", sessions))
        elif self._scope == "commands":
            actions = self._build_actions(query)
            settings_items = self._build_setting_items(query)
            skills = self._build_skill_items(query)
            spaces = self._build_space_items(query)
            if actions:
                sections.append(("快捷操作", actions))
            if settings_items:
                sections.append(("直达设置", settings_items))
            if skills:
                sections.append(("技能", skills))
            if spaces:
                sections.append(("工作空间", spaces))
        else:  # all
            if not query:
                recent = self._build_session_items("")
                actions = self._build_actions("")
                spaces = self._build_space_items("")
                if recent:
                    sections.append(("最近会话", recent))
                if actions:
                    sections.append(("快捷操作", actions))
                if spaces:
                    sections.append(("工作空间", spaces))
            else:
                if self._message_hits:
                    sections.append(("消息正文匹配", self._message_hits))
                sessions = self._build_session_items(query)
                if sessions:
                    sections.append(("会话", sessions))
                actions = self._build_actions(query)
                if actions:
                    sections.append(("快捷操作", actions))
                settings_items = self._build_setting_items(query)
                if settings_items:
                    sections.append(("直达设置", settings_items))
                skills = self._build_skill_items(query)
                if skills:
                    sections.append(("技能", skills))
                spaces = self._build_space_items(query)
                if spaces:
                    sections.append(("工作空间", spaces))

        self.results_list.clear()
        first_selectable = -1
        restored_row = -1
        total_items = 0

        for heading, items in sections:
            hdr = QListWidgetItem(heading)
            hdr.setData(_HEADER_ROLE, heading)
            hdr.setFlags(Qt.ItemFlag.NoItemFlags)
            self.results_list.addItem(hdr)
            for item in items:
                row_item = QListWidgetItem()
                row_item.setData(_ITEM_ROLE, item)
                row_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                self.results_list.addItem(row_item)
                row_idx = self.results_list.count() - 1
                total_items += 1
                if first_selectable < 0:
                    first_selectable = row_idx
                if prev_key is not None and (item.kind, item.action_id, item.session_id, item.title) == prev_key:
                    restored_row = row_idx

        has_rows = total_items > 0
        self.results_list.setVisible(has_rows)
        self._empty_label.setVisible(not has_rows)
        if not has_rows:
            if self._searching_messages:
                self._empty_label.setText("正在跨空间检索历史消息正文…")
            elif self._scope == "messages" and not query:
                self._empty_label.setText("输入关键词，跨全部工作空间搜索历史对话正文与代码片段")
            else:
                self._empty_label.setText("已检索的历史消息中无匹配，部分记录尚未检索"
                                          if self._search_partial else "没有找到匹配的历史消息、会话或命令")
        else:
            target = restored_row if restored_row >= 0 else first_selectable
            if target >= 0:
                self.results_list.setCurrentRow(target)

        self._total_items = total_items
        self._update_status_label()

    def _update_status_label(self) -> None:
        total = getattr(self, "_total_items", 0)
        if self._searching_messages:
            self._status_label.setText(f"正在检索正文… ({total})" if total else "正在检索正文…")
        elif self._search_partial:
            self._status_label.setText(f"{total} 项 · 仅检索了部分历史消息")
        elif total > 0:
            self._status_label.setText(f"{total} 项")
        else:
            self._status_label.setText("")

    def _move_selection(self, delta: int) -> None:
        count = self.results_list.count()
        if count <= 0:
            return
        cur = self.results_list.currentRow()
        step = 1 if delta >= 0 else -1
        remaining = abs(delta)
        idx = cur
        last_valid = cur
        while remaining > 0:
            nxt = idx + step
            if nxt < 0 or nxt >= count:
                break
            idx = nxt
            item = self.results_list.item(idx)
            if item is not None and bool(item.flags() & Qt.ItemFlag.ItemIsSelectable):
                last_valid = idx
                remaining -= 1
        if 0 <= last_valid < count and last_valid != cur:
            self.results_list.setCurrentRow(last_valid)
            self.results_list.scrollToItem(self.results_list.item(last_valid))

    def _activate_current(self) -> None:
        cur = self.results_list.currentItem()
        if cur is not None:
            self._activate_list_item(cur)

    def _activate_list_item(self, list_item: QListWidgetItem) -> None:
        item: PaletteItem | None = list_item.data(_ITEM_ROLE)
        if item is None:
            return
        self.accept()
        self._execute_item(item)

    def _execute_item(self, item: PaletteItem) -> None:
        w = self.host
        if item.kind in {"session", "message"}:
            w._open_home()
            if item.session_id:
                view = getattr(w, "conversation_view", None)
                if view is not None:
                    if item.project is None:
                        view._open_session_by_id(item.session_id)
                    else:
                        view._request_session_open(
                            item.project,
                            item.session_id,
                            title=item.title,
                            from_sidebar=True,
                            interactive=True,
                        )
            return
        if item.kind == "space" and item.project is not None:
            w._open_home()
            if callable(getattr(w, "switch_project", None)):
                w.switch_project(item.project)
            return
        if item.kind == "setting" and isinstance(item.payload, str):
            w.open_settings(item.payload)
            return
        if item.kind == "skill" and item.payload is not None:
            w._open_home()
            menus = getattr(w, "_composer_menus", None)
            if menus is not None and callable(getattr(menus, "activate_skill", None)):
                menus.activate_skill(item.payload)
            return

        aid = item.action_id
        dest = w.active_destination() if callable(getattr(w, "active_destination", None)) else ""
        if aid == "new_chat":
            w._open_home()
            w.sidebar_navigation.new_chat()
        elif aid == "open_home":
            w._open_home()
        elif aid == "open_inbox":
            w._open_inbox()
        elif aid == "open_diagnostics":
            if dest != "runtime":
                w._open_runtime()
            w._runtime_page._set_tab("overview")
        elif aid == "open_runtime":
            if dest != "runtime":
                w._open_runtime()
            elif w._runtime_page.in_diagnostics:
                w._runtime_page._toggle_mode()
        elif aid == "open_automation":
            if dest != "schedules":
                w._open_automation()
        elif aid == "open_plugins":
            if dest != "plugins":
                w._open_plugins()
        elif aid == "open_usage":
            if dest != "usage":
                w._open_usage()
        elif aid == "open_settings":
            w.open_settings()
        elif aid == "toggle_theme":
            next_mode = theme.LIGHT if theme.is_dark() else theme.DARK
            w.apply_theme(next_mode)
        elif aid == "toggle_sidebar":
            w._toggle_sidebar()
        elif aid == "toggle_workspace":
            w._toggle_file_workspace()
        elif aid == "open_shortcuts":
            bar = getattr(w, "window_bar", None)
            if bar is not None and callable(getattr(bar, "shortcuts", None)):
                bar.shortcuts()

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(self.shadow, self.shadow, -self.shadow, -self.shadow)
            paint_popup_shadow(painter, rect, self.sheet_radius)
            border = theme.token_color("border_strong") if theme.is_dark() else popup_card_border()
            fill = theme.token_color("sheet")
            theme.paint_surface(painter, rect, self.sheet_radius, fill=fill, border=border)


def open_command_palette(window, *, initial_query: str = "") -> CommandPaletteDialog:
    """Toggle or open the global Command Palette dialog for *window*."""
    dlg = getattr(window, "_command_palette", None)
    if dlg is not None and isValid(dlg) and dlg.isVisible():
        dlg.reject()
        return dlg
    dismiss = getattr(window, "_dismiss_top_level_overlays", None)
    if callable(dismiss):
        dismiss(exclude="command_palette", close_settings=True)
    if dlg is None or not isValid(dlg):
        dlg = CommandPaletteDialog(window)
        window._command_palette = dlg
    dlg.open_palette(initial_query=initial_query)
    return dlg
