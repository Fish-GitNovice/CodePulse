"""Desktop context meter and settings.

The glass widget kit lives in :mod:`codepulse.desktop.desktop_glass`, so this module
imports it lazily — desktop_glass builds these components, and a module-level
import would be circular.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sys
import threading
import weakref
from dataclasses import replace
from pathlib import Path

from codepulse.desktop import ASSETS
from codepulse.token_display import compact_count as tokens_text

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox as QComboBox,
    QDialog,
    QFileDialog as QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from codepulse.compact.budget import (
    ContextPressure,
    compaction_threshold,
    evaluate_context_pressure,
)
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS, tool_label as tool_label
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_theme_prefs import (  # noqa: F401
    THEME_COMMIT_KEY,
    committed_theme,
)
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.font_catalog import UI_FONT_STACK_CSS
from codepulse.desktop.settings.desktop_settings_window import FloatingSettingsWindow
from codepulse.desktop.theme.desktop_wallpaper import WallpaperCanvas
from codepulse.llm.validator import (
    ContextWindowInfo,
    DEFAULT_CONTEXT_WINDOW,
    resolve_context_window_info,
)
from codepulse.preferences import (
    APPEARANCE_FIELDS,
    PREFERENCE_FIELDS,
    Preferences,
    load_preferences,
    preferences_from_mapping,
    save_preferences,
)

PERMISSION_TITLES = (
    ("default", "默认"),
    ("bypassPermissions", "完全访问"),
)


def _ui():
    from codepulse.desktop import desktop_glass

    return desktop_glass


_WINDOW_SOURCES = {"explicit": "模型配置", "known": "内置规则", "default": "默认回退", "anchor": "历史窗口"}


def window_source_label(source: str) -> str:
    return _WINDOW_SOURCES.get(source, "运行时窗口")


def row_label(text: str, *, muted: bool = False, wrap: bool = False, size: int = 13,
              bold: bool = False) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(wrap)
    label.setTextFormat(Qt.TextFormat.PlainText)
    # 模板一律存**浅色档**字面量，交给 `style_widget` 决定要不要翻深色档。
    # 以前是就地写 `typography.INK`（当前档位的值）且不登记，于是既躲开了主题
    # 刷新，也让设置窗这类"恒白面板"上的字留着深色档的浅墨（白底白字）。
    theme.style_widget(
        label,
        f"background: transparent; border: none;"
        f" color: {typography.LIGHT_MUTED if muted else typography.LIGHT_INK};"
        f" font-size: {size}px;" + (" font-weight: 700;" if bold else ""),
    )
    return label


class _SegmentedBar(QWidget):
    """圆角彩色分段进度条，用于上下文构成与缓存命中可视化。"""

    def __init__(self, parent=None, height: int = 6):
        super().__init__(parent)
        self._segments: list[tuple[float, QColor]] = []
        self.marker = 0.0
        self.setFixedHeight(height)

    def set_segments(self, segments: list[tuple[float, QColor]]) -> None:
        self._segments = [(max(0.0, float(r)), c) for r, c in segments if r > 0]
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            radius = rect.height() / 2.0
            clip = QPainterPath()
            clip.addRoundedRect(rect, radius, radius)
            painter.setClipPath(clip)
            track = QColor(255, 255, 255, 18) if theme.is_dark() else QColor(0, 0, 0, 14)
            painter.fillRect(rect, track)
            if not self._segments:
                return
            raw_total = sum(r for r, _ in self._segments)
            total_ratio = min(1.0, raw_total)
            avail_w = rect.width() * total_ratio
            gap = 1.5 if avail_w > 60 else 0.0
            n = len(self._segments)
            total_gap = gap * max(0, n - 1)
            if avail_w <= total_gap + n:
                gap = 0.0
                total_gap = 0.0
            draw_budget = max(0.0, avail_w - total_gap)
            x = rect.left()
            for idx, (ratio, colour) in enumerate(self._segments):
                if x >= rect.right():
                    break
                if idx > 0 and gap > 0 and x + gap < rect.right():
                    x += gap
                # 分段占比必须按未截断总和 raw_total 归一化：当上下文超过 100% 时，
                # 整条铺满 100% 宽度，同时所有构成项按真实比例完整呈现，不裁掉右侧分段。
                share = (ratio / raw_total) if raw_total > 0 else 0.0
                seg_w = draw_budget * share
                draw_w = min(seg_w, rect.right() - x)
                if draw_w > 0:
                    painter.fillRect(QRectF(x, rect.top(), draw_w, rect.height()), colour)
                    x += draw_w
            if 0 < self.marker < 1:
                x = rect.left() + rect.width() * self.marker
                painter.fillRect(QRectF(x - 1.5, 0, 3, rect.height()), theme.token_color("sheet"))
                painter.fillRect(QRectF(x - 0.65, 0, 1.3, rect.height()), theme.token_color("muted"))


class _Swatch(QWidget):
    """指标行前的小色块：抗锯齿自绘，不用 QFrame + 样式表。

    `border-radius` 走控件样式渲染，不做抗锯齿：小方块在 150% 缩放下四个角会
    毛成台阶，圆点把半径写成 4（差半个像素）也还是方角。自绘之后方角与正圆都由
    QPainter 平滑输出，浅色 / 深色两套主题共用同一套几何。

    两道细节都是为了「放大看也干净」：

    - 边长取 **10 逻辑像素**（偶数）：1 / 1.5 / 2 倍缩放下物理像素都是整数，
      不会出现半颗像素——那正是「一边圆、一边方」的来源。
    - 方形不用 `drawRoundedRect`，用超椭圆（squircle）：它从直边到拐角是连续
      曲率，圆弧拼接在 10px 见方时能明显看出一道「折」。
    """

    SIZE = 10
    #: 超椭圆阶数。2 是椭圆，越大越方；4 是 iOS 图标那一档的曲率。
    SQUIRCLE_POWER = 4.0
    #: 采样点数。10 逻辑像素的块每段折线不到 0.4 物理像素，抗锯齿后与真曲线无差。
    _SQUIRCLE_STEPS = 64

    def __init__(self, colour: str, *, dot: bool = False, size: int = SIZE, parent=None):
        super().__init__(parent)
        self._colour = QColor(colour)
        self._dot = dot
        self._path: tuple[tuple[float, float, float], QPainterPath] | None = None
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        # 只画色块本身，其余像素留给卡片底色，不要系统先刷一层。
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

    def _shape_rect(self) -> QRectF:
        """把色块吸附到整数物理像素上，并在控件里居中。

        控件宽高按逻辑像素给，150% 缩放下 10 逻辑 = 15 物理像素，边缘正好压在
        像素边界之间：四条边各吃到半颗像素，而且取整方向不一致时就成了「左上圆、
        右下偏方」。这里按物理像素取整、优先取偶数边长（圆心落在像素格点上，
        上下左右的抗锯齿完全对称）。
        """
        dpr = self.devicePixelRatioF() or 1.0
        side_px = int(self.width() * dpr + 1e-6)
        if side_px % 2:
            side_px -= 1
        side = max(1, side_px) / dpr
        return QRectF((self.width() - side) / 2.0, (self.height() - side) / 2.0, side, side)

    def _squircle(self, rect: QRectF) -> QPainterPath:
        """超椭圆路径（按控件尺寸缓存，重绘不重算）。"""
        key = (round(rect.x(), 3), round(rect.y(), 3), round(rect.width(), 3))
        if self._path is not None and self._path[0] == key:
            return self._path[1]
        centre = rect.center()
        half = rect.width() / 2.0
        power = 2.0 / self.SQUIRCLE_POWER
        path = QPainterPath()
        for i in range(self._SQUIRCLE_STEPS):
            theta = 2.0 * math.pi * i / self._SQUIRCLE_STEPS
            cos_t, sin_t = math.cos(theta), math.sin(theta)
            x = centre.x() + half * math.copysign(abs(cos_t) ** power, cos_t)
            y = centre.y() + half * math.copysign(abs(sin_t) ** power, sin_t)
            if i == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        path.closeSubpath()
        self._path = (key, path)
        return path

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._colour)
            rect = self._shape_rect()
            if self._dot:
                painter.drawEllipse(rect)
            else:
                painter.drawPath(self._squircle(rect))


class _CountPill(QWidget):
    """标题行右侧的小胶囊：「已压缩 2 次」。

    自绘而不是 `QLabel` + 样式表：`border-radius` 走控件样式渲染不做抗锯齿，
    这一档小胶囊在 150% 缩放下上下两端会毛。底色取 `composer_hover`（和输入栏
    模型 / 权限胶囊同一档灰），文字用 `muted`——它是读数，不该跟标题抢注意力。
    """

    PAD_X = 8
    PAD_Y = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        self._text = ""
        self._font = typography.control_font(10)
        # 纯展示：按压该落到卡片上（卡面要能圈选、也不该被这枚小胶囊挡住）。
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.hide()

    def _ink(self):
        """字形外接框（相对基线）。度量交给同一个 font metrics，不手写魔数。"""
        metrics = QFontMetricsF(self._font, self)
        ink = metrics.tightBoundingRect(self._text)
        return metrics, ink if not ink.isEmpty() else metrics.boundingRect(self._text)

    def set_count(self, count: int) -> None:
        """次数为 0 时整枚胶囊不出现（图一那种「没压缩过」的状态）。"""
        text = f"已压缩 {count} 次" if count > 0 else ""
        if text == self._text:
            return
        self._text = text
        if not text:
            self.hide()
            return
        metrics, ink = self._ink()
        # 高度按「字形高度 + 上下等距内边距」算，不用行盒高度：行盒给西文下伸留的
        # 空间会把胶囊撑高，中文就只有上半段空、下半段挤，看着没对齐。
        self.setFixedSize(
            int(metrics.horizontalAdvance(text) + 0.5) + self.PAD_X * 2,
            int(ink.height() + 0.5) + self.PAD_Y * 2,
        )
        self.show()

    def paintEvent(self, event):
        if not self._text:
            return
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme.token_color("composer_hover"))
            radius = self.height() / 2.0
            # 纯填充不做半像素内缩：内缩在 150% 缩放下会被取整成「上边多、下边少」
            # 的 1px 偏移，胶囊就比左侧标题高一线。
            painter.drawRoundedRect(QRectF(self.rect()), radius, radius)
            painter.setFont(self._font)
            painter.setPen(theme.token_color("muted"))
            metrics, ink = self._ink()
            # 基线定位：让字形墨迹（不是行盒）落在胶囊的正中。
            baseline = self.height() / 2.0 - (ink.top() + ink.bottom()) / 2.0
            painter.drawText(QPointF((self.width() - metrics.horizontalAdvance(self._text)) / 2.0, baseline),
                             self._text)


_DEFAULT_TOOL_DEF_MAP: dict[str, dict] | None = None


def _utf8_tokens(text: str) -> int:
    """与 request_overhead 同源的保守 token 估算（UTF-8 字节 / 3 向上取整）。"""
    if not text:
        return 0
    return math.ceil(len(text.encode("utf-8")) / 3)


def _json_tools_tokens(defs: list[dict]) -> int:
    """按 request_overhead 口径估算工具 schema 序列化与单工具包装开销。"""
    if not defs:
        return 0
    payload = json.dumps(defs, ensure_ascii=False)
    return _utf8_tokens(payload) + 16 * len(defs)


def _default_tool_definition_map() -> dict[str, dict]:
    """懒加载并全局缓存内置默认工具 schema，避免浮窗刷新时反复建表。"""
    global _DEFAULT_TOOL_DEF_MAP
    if _DEFAULT_TOOL_DEF_MAP is None:
        from codepulse.tool import new_default_registry

        registry = new_default_registry(Path("."))
        _DEFAULT_TOOL_DEF_MAP = {item["name"]: item for item in registry.definitions()}
    return _DEFAULT_TOOL_DEF_MAP


def _has_prompt_context_source(window) -> bool:
    """区分完整应用窗口与仅含对话对象的极简测试替身。"""
    return any(
        getattr(window, attr, None) is not None
        for attr in (
            "project",
            "live_registry",
            "enabled_tools",
            "memory_manager",
            "skills_catalog",
            "active_skills",
            "team_manager",
        )
    ) or bool(getattr(window, "instruction_text", ""))


def _extra_tool_definitions(window) -> tuple[dict[str, dict], set[str]]:
    defs_by_name: dict[str, dict] = {}
    sys_tools: set[str] = set()
    for attr, is_skill_group in (("skill_tools", True), ("agent_tools", False), ("team_tools", False)):
        for tool in getattr(window, attr, ()) or ():
            definition = getattr(tool, "definition", None)
            if not callable(definition):
                continue
            item = definition()
            name = str(item.get("name", ""))
            if not name:
                continue
            defs_by_name.setdefault(name, item)
            if is_skill_group or name in {"load_skill", "install_skill", "discover_tools"}:
                sys_tools.add(name)
    return defs_by_name, sys_tools


def _merge_default_tool_definitions(
    enabled_set: frozenset[str] | None,
    extra_defs: dict[str, dict],
    extra_sys: set[str],
) -> tuple[list[dict], set[str]]:
    builtin_set = set(BUILTIN_TOOLS)
    defs_by_name: dict[str, dict] = {}
    for name, item in _default_tool_definition_map().items():
        if enabled_set is not None:
            if name == "open_preview" and "browser" not in enabled_set:
                continue
            if name in builtin_set and name not in enabled_set:
                continue
        defs_by_name[name] = item
    for name, item in extra_defs.items():
        defs_by_name.setdefault(name, item)
    return list(defs_by_name.values()), set(extra_sys)


def _resolve_tool_definitions(window) -> tuple[list[dict], set[str]]:
    """获取当前窗口有效工具定义列表与系统核心工具名集合。"""
    live_registry = getattr(window, "live_registry", None)
    if live_registry is not None and hasattr(live_registry, "definitions"):
        defs = list(live_registry.definitions())
        sys_tools = {
            str(d.get("name", ""))
            for d in defs
            if hasattr(live_registry, "is_system_tool") and live_registry.is_system_tool(d.get("name", ""))
        }
        return defs, sys_tools

    if not _has_prompt_context_source(window):
        return [], set()

    enabled = getattr(window, "enabled_tools", None)
    enabled_set = frozenset(enabled) if enabled is not None else None
    extra_defs, sys_tools = _extra_tool_definitions(window)
    return _merge_default_tool_definitions(enabled_set, extra_defs, sys_tools)


def _select_effective_tools(
    all_defs: list[dict],
    sys_tools: set[str],
    history_tools: frozenset[str],
    *,
    context_window: int = 0,
    goal: str = "",
) -> tuple[list[dict], str]:
    """按 Agent 同款 adaptive/guided/full 策略筛出实际会随请求发送的工具定义。"""
    if not all_defs:
        return [], ""
    from codepulse.agent.contracts import ToolLoading, guided_tools, select_tool_loading_mode

    loading = select_tool_loading_mode(all_defs, context_window, os.getenv("CODEPULSE_TOOL_LOADING"))
    if loading == "full":
        return all_defs, ""
    loader = ToolLoading()
    loader.loaded.update(sys_tools)
    loader.loaded.update(history_tools)
    if loading == "guided":
        initial = guided_tools(goal, {str(d.get("name", "")) for d in all_defs if d.get("name")})
        if initial is None:
            return all_defs, ""
        loader.loaded.update(initial)
    return loader.select(all_defs)


def _lru_window_cache_get(window, attr: str, key):
    from collections import OrderedDict

    cache = getattr(window, attr, None)
    if isinstance(cache, OrderedDict):
        sentinel = _LRU_MISS
        value = cache.get(key, sentinel)
        if value is not sentinel:
            cache.move_to_end(key)
            return value
    return _LRU_MISS


def _lru_window_cache_put(window, attr: str, key, value, *, maxsize: int = 8):
    from collections import OrderedDict

    try:
        cache = getattr(window, attr, None)
        if not isinstance(cache, OrderedDict):
            cache = OrderedDict()
            setattr(window, attr, cache)
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > maxsize:
            cache.popitem(last=False)
    except Exception:
        logging.getLogger(__name__).debug("写入窗口 LRU 缓存 %s 失败", attr, exc_info=True)


_LRU_MISS = object()


def _history_tool_names(window, conversation) -> frozenset[str]:
    """按历史标识缓存已调用过的工具名集合，供自适应工具加载口径一致计算。"""
    if conversation is None or not getattr(conversation, "history", None):
        return frozenset()
    history = conversation.history
    sig = (id(conversation), id(history), len(history), id(history[-1]))
    cached = _lru_window_cache_get(window, "_context_history_tools_cache", sig)
    if cached is not _LRU_MISS:
        return cached
    if hasattr(conversation, "_history_features"):
        names = frozenset(conversation._history_features()[0])
    else:
        names = frozenset(
            tu.name
            for msg in history
            for tu in getattr(msg, "tool_uses", ()) or ()
            if getattr(tu, "name", "")
        )
    _lru_window_cache_put(window, "_context_history_tools_cache", sig, names)
    return names


def _effective_history(window, conversation) -> list | None:
    """只读还原经第一层转存/裁剪后实际进上下文的消息序列，与实测锚点口径保持一致。"""
    if conversation is None or not getattr(conversation, "history", None):
        return None
    runtime = getattr(window, "context_runtime", None)
    ledger = getattr(runtime, "replacements", None)
    if ledger is None:
        return None
    from codepulse.compact.layer1 import meter_history

    history = conversation.history
    threshold = int(getattr(getattr(window, "context_ring", None), "threshold", 0) or 0)
    with ledger.lock:
        sig = (id(conversation), id(history), len(history), id(history[-1]), conversation.version,
               id(ledger), len(ledger.replacements), ledger.mutations_elided, threshold)
    cached = _lru_window_cache_get(window, "_effective_history_cache", sig)
    if cached is not _LRU_MISS:
        return cached
    projected = meter_history(conversation, runtime, threshold=threshold)
    _lru_window_cache_put(window, "_effective_history_cache", sig, projected)
    return projected


def _effective_unit_breakdown(conversation, projected: list | None) -> tuple[int, int, int, int]:
    """按实际入模消息序列统计四类历史单位，复用 Conversation 增量缓存。"""
    measured = getattr(conversation, "_anchor_breakdown", None)
    if measured is not None and conversation.units() == conversation._anchor_raw_units:
        return measured
    if projected is None:
        return conversation.unit_breakdown()
    from codepulse.conversation import _block_breakdown

    conversation.units()
    by_id = conversation._unit_by_id
    extra = getattr(conversation, "_extra_unit_by_id", {})
    text = thinking = tool = attach = 0
    for msg in projected:
        key = id(msg)
        entry = by_id.get(key)
        if entry is not None and entry[0] is msg:
            b = entry[2]
        else:
            cached = extra.get(key)
            if cached is not None and cached[0] is msg:
                b = cached[2]
            else:
                b = _block_breakdown(msg)
        text += b[0]
        thinking += b[1]
        tool += b[2]
        attach += b[3]
    return text, thinking, tool, attach


def _overhead_snapshot(
    window,
    conversation=None,
    *,
    include_history_tools: bool = True,
):
    if not _has_prompt_context_source(window):
        return None, None

    live_reg = getattr(window, "live_registry", None)
    live_reg_sig = (
        id(live_reg),
        live_reg.count() if live_reg is not None and hasattr(live_reg, "count") else 0,
    ) if live_reg is not None else None
    enabled = getattr(window, "enabled_tools", None)
    enabled_sig = frozenset(enabled) if enabled is not None else None
    inst_text = str(getattr(window, "instruction_text", "") or "")
    cap_mode = str(getattr(window, "capability_mode", "") or "")

    mem_mgr = getattr(window, "memory_manager", None)
    mem_text = mem_mgr.build_system_reminder() if mem_mgr is not None and hasattr(mem_mgr, "build_system_reminder") else ""

    catalog = getattr(window, "skills_catalog", None)
    records = list(catalog.to_prompt_records()) if catalog is not None and hasattr(catalog, "to_prompt_records") else []
    catalog_sig = tuple((getattr(r, "name", ""), len(getattr(r, "description", ""))) for r in records)

    active_sk = getattr(window, "active_skills", None)
    active_names = tuple(active_sk.names()) if active_sk is not None and hasattr(active_sk, "names") else ()

    team_mgr = getattr(window, "team_manager", None)
    team_snapshots = [item.snapshot() for item in team_mgr.list()] if team_mgr is not None else None
    team_count = len(team_snapshots) if team_snapshots is not None else -1
    extra_counts = tuple(len(getattr(window, k, ()) or ()) for k in ("skill_tools", "agent_tools", "team_tools"))

    providers = getattr(window, "providers", None) or ()
    p_idx = int(getattr(window, "provider_index", 0) or 0)
    provider_cfg = providers[p_idx] if 0 <= p_idx < len(providers) else None
    model_name = str(getattr(provider_cfg, "model", "") or "")
    model_caps = getattr(provider_cfg, "capabilities", None)
    explicit_window = getattr(provider_cfg, "context_window", None)
    from codepulse.llm.validator import resolve_context_window
    context_window = int(resolve_context_window(explicit_window, model_name) or 0) if (explicit_window or model_name) else 0

    history_tools = _history_tool_names(window, conversation) if include_history_tools else frozenset()

    cache_key = (
        str(getattr(window, "project", "") or ""),
        live_reg_sig,
        enabled_sig,
        len(inst_text),
        hash(inst_text),
        cap_mode,
        len(mem_text),
        hash(mem_text),
        catalog_sig,
        active_names,
        team_count,
        extra_counts,
        model_name,
        context_window,
        getattr(model_caps, "vision", None) if model_caps is not None else None,
        os.getenv("CODEPULSE_TOOL_LOADING", ""),
        history_tools,
    )
    if live_reg is not None and hasattr(live_reg, "definitions"):
        live_defs = list(live_reg.definitions())
        live_sys = {
            str(d.get("name", ""))
            for d in live_defs
            if hasattr(live_reg, "is_system_tool") and live_reg.is_system_tool(d.get("name", ""))
        }
        tool_source = ("live", live_defs, live_sys)
    else:
        extra_defs, extra_sys = _extra_tool_definitions(window)
        tool_source = ("default", enabled_sig, extra_defs, extra_sys)

    worktree_mgr = getattr(window, "worktree_manager", None)
    if worktree_mgr is None:
        worktree_mgr = getattr(getattr(window, "agent_tool", None), "worktree_mgr", None)
    active_entries = ()
    if active_sk is not None:
        active_entries = (
            active_sk.prompt_entries() if hasattr(active_sk, "prompt_entries") else active_sk.snapshot()
        )
    snapshot = {
        "project_str": str(getattr(window, "project", "") or "."),
        "inst_text": inst_text,
        "cap_mode": cap_mode,
        "mem_text": mem_text,
        "records": records,
        "active_entries": active_entries,
        "team_snapshots": team_snapshots,
        "worktree_enabled": worktree_mgr is not None,
        "model_name": model_name,
        "context_window": context_window,
        "model_caps": model_caps,
        "history_tools": history_tools,
        "tool_source": tool_source,
    }
    return cache_key, snapshot


def _compute_overhead_from_snapshot(snapshot: dict) -> dict[str, int]:
    from codepulse import __version__
    from codepulse.capability import CAPABILITY_DIRECTIVES
    from codepulse.prompt import (
        build_system_prompt,
        gather_environment,
        optional_modules,
        render_active_skills_block,
        render_capabilities,
        render_skills_catalog,
    )
    from codepulse.prompt.budget import CATALOG_BYTES, INSTRUCTION_BYTES, MEMORY_BYTES, bounded_text
    from codepulse.prompt.projection import project_system_prompt, render_tool_guidance

    tool_source = snapshot["tool_source"]
    if tool_source[0] == "live":
        all_defs, sys_tools = tool_source[1], tool_source[2]
    else:
        _, enabled_sig, extra_defs, extra_sys = tool_source
        all_defs, sys_tools = _merge_default_tool_definitions(enabled_sig, extra_defs, extra_sys)
    sent_defs, tool_directory = _select_effective_tools(
        all_defs,
        sys_tools,
        snapshot["history_tools"],
        context_window=int(snapshot.get("context_window") or 0),
    )
    exposed_names = {str(d.get("name", "")) for d in sent_defs if d.get("name")}

    core_stable = project_system_prompt(build_system_prompt())
    guidance = render_tool_guidance(exposed_names)
    caps_block = render_capabilities(exposed_names, model_capabilities=snapshot["model_caps"])
    env_block = gather_environment(
        __version__,
        snapshot["model_name"],
        snapshot["project_str"],
        include_git=False,
    ).render()
    team_block = ""
    team_snapshots = snapshot["team_snapshots"]
    if team_snapshots is not None:
        from codepulse.team.coordinator import lead_prompt

        team_block = lead_prompt(worktree_enabled=snapshot["worktree_enabled"])
        if team_snapshots:
            team_block += "\nCurrent teams: " + json.dumps(team_snapshots, ensure_ascii=False)
    system_text = "\n\n".join(part for part in (core_stable, guidance, caps_block, env_block, team_block) if part)

    cap_mode = snapshot["cap_mode"]
    inst_text = snapshot["inst_text"]
    directive = CAPABILITY_DIRECTIVES.get(cap_mode, "")
    full_instructions = f"{inst_text}\n\n{directive}".strip() if directive else inst_text
    opt_mods = optional_modules(
        bounded_text(full_instructions, INSTRUCTION_BYTES, "项目指令"),
        bounded_text(snapshot["mem_text"], MEMORY_BYTES, "记忆索引"),
        "",
    )
    inst_mem_text = "\n\n".join(m.content for m in opt_mods if m.name != "skills_catalog" and m.content.strip())

    records = snapshot["records"]
    catalog_text = bounded_text(render_skills_catalog(records), CATALOG_BYTES, "Skill 清单") if records else ""
    active_entries = snapshot["active_entries"]
    active_text = render_active_skills_block(active_entries) if active_entries else ""
    skills_text = "\n\n".join(part for part in (catalog_text, active_text) if part)

    builtin_defs = [d for d in sent_defs if not str(d.get("name", "")).startswith("mcp__")]
    mcp_defs = [d for d in sent_defs if str(d.get("name", "")).startswith("mcp__")]

    return {
        "system": _utf8_tokens(system_text),
        "instructions_memory": _utf8_tokens(inst_mem_text),
        "skills": _utf8_tokens(skills_text),
        "builtin_tools": _json_tools_tokens(builtin_defs) + _utf8_tokens(tool_directory),
        "mcp_tools": _json_tools_tokens(mcp_defs),
    }


def _estimate_overhead_parts(
    window,
    conversation=None,
    *,
    include_history_tools: bool = True,
) -> dict[str, int]:
    """估算当前窗口的系统提示词、指令/记忆、技能与工具定义 token 开销。

    结果按状态签名缓存在窗口对象上，确保上下文环刷新维持在亚毫秒级且绝不在 GUI
    线程扫描工作区 git 状态或对话全历史。
    """
    zero = {"system": 0, "instructions_memory": 0, "skills": 0, "builtin_tools": 0, "mcp_tools": 0}
    cache_key, snapshot = _overhead_snapshot(
        window,
        conversation,
        include_history_tools=include_history_tools,
    )
    if cache_key is None or snapshot is None:
        return zero
    cached = _lru_window_cache_get(window, "_context_overhead_cache", cache_key)
    if cached is not _LRU_MISS:
        return dict(cached)
    result = _compute_overhead_from_snapshot(snapshot)
    _lru_window_cache_put(window, "_context_overhead_cache", cache_key, result)
    return dict(result)


_REAL_DEFAULT_TOOL_DEF_MAP = _default_tool_definition_map
_REAL_ESTIMATE_OVERHEAD_PARTS = _estimate_overhead_parts


def _allocate_largest_remainder(total: int, weights: list[int]) -> list[int]:
    """最大余数法分摊整数总量，保证各分项之和严格等于 total。"""
    n = len(weights)
    if total <= 0 or n == 0:
        return [0] * n
    parts_sum = sum(max(0, w) for w in weights)
    if parts_sum <= 0:
        return [0] * n
    scale = total / parts_sum
    shares = [max(0, w) * scale for w in weights]
    floored = [int(v) for v in shares]
    order = sorted(range(n), key=lambda i: shares[i] - floored[i], reverse=True)
    for i in order[:total - sum(floored)]:
        floored[i] += 1
    return floored


def _context_breakdown_grouped(
    window, used: int, window_tokens: int
) -> tuple[list[tuple[str, int, str, bool, list[tuple[str, int, str]]]], list[tuple[str, int, str]]]:
    """上下文窗口分层构成拆分：顶层精简分组 + 可展开子明细，以及缓存复用块。"""
    conversation = getattr(window, "conversation", None)
    projected = _effective_history(window, conversation)
    text_u = thinking_u = tool_u = attach_u = 0
    if conversation is not None and getattr(conversation, "history", None):
        try:
            text_u, thinking_u, tool_u, attach_u = _effective_unit_breakdown(conversation, projected)
        except Exception:
            # 拆不出来时按“全部是正文”兜底，弹层宁可失真也不留空白。
            text_u = used

    overhead = _estimate_overhead_parts(window, conversation, include_history_tools=True)
    sys_u = overhead["system"]
    inst_u = overhead["instructions_memory"]
    skills_u = overhead["skills"]
    builtin_u = overhead["builtin_tools"]
    mcp_u = overhead["mcp_tools"]
    raw_ov = sys_u + inst_u + skills_u + builtin_u + mcp_u

    anchor_overhead = max(0, int(getattr(conversation, "_anchor_overhead_tokens", 0) or 0))
    if anchor_overhead > 0:
        if raw_ov > 0:
            sys_u, inst_u, skills_u, builtin_u, mcp_u = _allocate_largest_remainder(
                anchor_overhead, [sys_u, inst_u, skills_u, builtin_u, mcp_u]
            )
        else:
            sys_u = anchor_overhead

    ov_weights = [sys_u, inst_u, skills_u, builtin_u, mcp_u]
    ov_sum = sum(ov_weights)
    msg_weights = [text_u, thinking_u, tool_u, attach_u]
    msg_sum = sum(msg_weights)
    if used <= 0:
        sys_t = inst_t = skills_t = builtin_t = mcp_t = text_t = thinking_t = tool_t = attach_t = 0
    elif ov_sum <= 0 and msg_sum <= 0:
        # 拆不出来时按“全部是正文”兜底，弹层宁可失真也不留空白。
        sys_t = inst_t = skills_t = builtin_t = mcp_t = 0
        text_t, thinking_t, tool_t, attach_t = used, 0, 0, 0
    elif ov_sum > 0 and msg_sum > 0 and (
        (anchor_overhead == 0 and used > ov_sum + msg_sum)
        or (anchor_overhead > 0 and used > int((ov_sum + msg_sum) * 1.5))
    ):
        # 系统提示、工具定义与技能属于近似固定开销：当实测 used 明显高于本地估算总和时，
        # 固定开销按自身估算（或已锚定开销）封顶，绝不随总 used 等比放大成几十万 token；
        # 余量全部归属对话消息历史按权重分摊（与 compact/token.py 同源）。
        ov_cap = ov_sum if anchor_overhead == 0 else int(ov_sum * 1.5)
        ov_budget = min(used, ov_cap)
        sys_t, inst_t, skills_t, builtin_t, mcp_t = _allocate_largest_remainder(ov_budget, ov_weights)
        msg_budget = max(0, used - ov_budget)
        text_t, thinking_t, tool_t, attach_t = _allocate_largest_remainder(msg_budget, msg_weights)
    else:
        (
            sys_t,
            inst_t,
            skills_t,
            builtin_t,
            mcp_t,
            text_t,
            thinking_t,
            tool_t,
            attach_t,
        ) = _allocate_largest_remainder(used, ov_weights + msg_weights)

    remaining = max(0, window_tokens - used)
    msg_children = [
        item
        for item in (
            ("对话消息", text_t, "#5B8DEF"),
            ("思考过程", thinking_t, "#9B7EDE"),
            ("工具调用与结果", tool_t, "#E69B5C"),
            ("附件与图片", attach_t, "#56B89A"),
        )
        if item[1] > 0
    ]
    prompt_children = [
        item
        for item in (
            ("系统提示词", sys_t, "#7C8594"),
            ("项目指令与记忆", inst_t, "#D4789C"),
        )
        if item[1] > 0
    ]
    groups: list[tuple[str, int, str, bool, list[tuple[str, int, str]]]] = [
        ("消息", text_t + thinking_t + tool_t + attach_t, "#3B82F6", False, msg_children),
        ("系统提示", sys_t + inst_t, "#E8592A", False, prompt_children),
        ("系统工具", builtin_t, "#10A37F", False, []),
        ("技能", skills_t, "#8AB157", False, []),
        ("MCP 工具", mcp_t, "#9B7EDE", False, []),
        ("剩余空间", remaining, "", True, []),
    ]

    cache_read, incoming = _step_cache_numbers(window, used, window_tokens)
    cache_rows: list[tuple[str, int, str]] = []
    if cache_read > 0 or incoming > 0:
        cache_rows = [
            ("已复用缓存", cache_read, "#5B8DEF"),
            ("未复用缓存", incoming, "#E69B5C"),
        ]
    return groups, cache_rows


def _context_breakdown(window, used: int, window_tokens: int) -> tuple[list[tuple[str, int, str, bool]], list[tuple[str, int, str]]]:
    """上下文窗口精简分组拆分（返回顶层分类行与缓存复用行）。"""
    groups, cache_rows = _context_breakdown_grouped(window, used, window_tokens)
    rows = [(name, tokens, colour, is_rem) for name, tokens, colour, is_rem, _children in groups]
    return rows, cache_rows


def _step_cache_numbers(window, used: int | None = None, window_tokens: int | None = None) -> tuple[int, int]:
    """Return ``(cache_read, step_uncached_input)`` for the latest request.

    ``total_input_tokens`` accumulates across all turns in a session, whereas
    ``cache_read_tokens`` records only the latest request. Mixing them inflates
    the non-cached row (e.g. multi-million totals vs one step's cache read), so
    prefer per-step ``last_input_tokens``.
    """
    cache_read = max(0, int(getattr(window, "cache_read_tokens", 0) or 0))
    last_in = getattr(window, "last_input_tokens", None)
    if isinstance(last_in, int) and not isinstance(last_in, bool) and last_in >= 0:
        return cache_read, last_in
    total_in = max(0, int(getattr(window, "total_input_tokens", 0) or 0))
    win_cap = int(window_tokens or getattr(window, "context_window", DEFAULT_CONTEXT_WINDOW) or DEFAULT_CONTEXT_WINDOW)
    if cache_read > 0 and total_in > max(win_cap, cache_read * 2):
        # Legacy archives only saved cumulative total_input_tokens; bound the fallback
        # using current context usage rather than displaying multi-turn cumulative totals.
        est = max(0, int(used or 0))
        return cache_read, max(0, est - cache_read) if est >= cache_read else 0
    return cache_read, total_in


class ContextPopup(QWidget):
    """上下文窗口分解浮层卡片（对标现代上下文明细视图）。

    卡片自己接住鼠标：读数可圈选复制，点在卡面上不会收起；只有点外面、
    按 Esc 或再点一次圆环才收。
    """

    RADIUS = 14
    TAIL = 0
    CARD_WIDTH = 296
    EDGE_MARGIN = 8
    TITLE_PX = 12
    USAGE_PX = 13
    FRACTION_PX = 12
    ROW_PX = 11
    COMPACT_ROW_PX = 10.5

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setProperty("_codepulseDeferredTheme", True)
        self.setProperty("_codepulseStandaloneStyle", True)
        self._style_key = None
        # 卡片是「可读、可圈选」的：鼠标事件必须落在卡面上，文字才能选中复制。
        # 以前这里设了 `WA_TransparentForMouseEvents`，点卡片的那一下会穿透到
        # 下面的对话区，钉住态的应用级过滤器把它当「点外面」直接收掉——用户
        # 看到的就是「点弹窗，弹窗消失」。
        self.setVisible(False)
        self._tip_x = 0
        self._model_note_full = ""
        self.setFixedWidth(self._target_card_width())

        root = QVBoxLayout(self)
        root.setContentsMargins(15, 12, 15, 13)
        root.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self._title = QLabel("上下文窗口", self)
        #: 标题右侧的「已压缩 N 次」；没压缩过就不显示。
        self._compact_pill = _CountPill(self)
        title_row.addWidget(self._title)
        title_row.addStretch(1)
        title_row.addWidget(self._compact_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(title_row)
        self._model_note = QLabel(self)
        self._model_note.hide()
        root.addWidget(self._model_note)

        summary = QHBoxLayout()
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setSpacing(8)
        self.usage = QLabel("", self)
        self.usage.setTextFormat(Qt.TextFormat.PlainText)
        self._fraction = QLabel("", self)
        self._fraction.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        summary.addWidget(self.usage, 1)
        summary.addWidget(self._fraction)
        root.addLayout(summary)

        self._main_bar = _SegmentedBar(self, height=7)
        root.addWidget(self._main_bar)

        budget_row = QHBoxLayout()
        self._threshold = QLabel(self)
        self._headroom = QLabel(self)
        self._headroom_tone = "muted"
        budget_row.addWidget(self._threshold)
        budget_row.addStretch(1)
        budget_row.addWidget(self._headroom)
        root.addLayout(budget_row)

        self._rows_box = QVBoxLayout()
        self._rows_box.setContentsMargins(0, 2, 0, 0)
        self._rows_box.setSpacing(5)
        root.addLayout(self._rows_box)

        self._cache_divider = QFrame(self)
        self._cache_divider.setFixedHeight(1)
        root.addWidget(self._cache_divider)

        cache_header = QHBoxLayout()
        self._cache_title = QLabel(self)
        self._cache_total = QLabel(self)
        cache_header.addWidget(self._cache_title)
        cache_header.addStretch(1)
        cache_header.addWidget(self._cache_total)
        root.addLayout(cache_header)
        self._cache_bar = _SegmentedBar(self, height=5)
        root.addWidget(self._cache_bar)

        self._cache_rows_box = QVBoxLayout()
        self._cache_rows_box.setContentsMargins(0, 2, 0, 0)
        self._cache_rows_box.setSpacing(5)
        root.addLayout(self._cache_rows_box)

        self._row_widgets: list[QWidget] = []
        self._sub_containers: list[QWidget] = []
        self._cache_widgets: list[QWidget] = []
        self._expanded_groups: set[str] = set()
        self._last_anchor: QPoint | None = None
        self._sync_ink()
        for label in (self._title, self._model_note, self.usage, self._fraction,
                      self._threshold, self._headroom, self._cache_title, self._cache_total):
            label.setTextFormat(Qt.TextFormat.PlainText)
            self._selectable(label)
        from codepulse.desktop.theme.desktop_scaling import mark_deferred_typography
        mark_deferred_typography(self)

    @staticmethod
    def _selectable(label: QLabel) -> QLabel:
        """让卡片上的读数能像普通文本一样圈选复制。"""
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _clear_box(self, box: QVBoxLayout, store: list[QWidget]) -> None:
        while store:
            w = store.pop()
            box.removeWidget(w)
            w.hide()
            w.setParent(None)
            w.deleteLater()

    @staticmethod
    def _tabular_font(size: float, weight: int = 500):
        """界面字体 + 等宽数字，与「会话统计」卡的数值列同款。"""
        font = typography.control_font(size)
        typography.apply_font_weight(font, weight)
        try:
            font.setFeature(font.Tag.fromString("tnum"), 1)
        except Exception:
            pass
        return font

    def _pct_column_width(self) -> int:
        pct_fm = QFontMetricsF(self._tabular_font(self.ROW_PX, 500))
        # 为 "100.0%" 在 Google Sans Code 等偏宽等宽/混合字体下按真实字体度量留出余量，
        # 避免右对齐百分比末尾 `%` 被固定列宽裁掉右侧几像素。
        return max(
            48,
            math.ceil(max(pct_fm.horizontalAdvance("100.0%"), pct_fm.boundingRect("100.0%").width())) + 6,
        )

    def _make_chevron(self, expanded: bool, parent: QWidget) -> QWidget:
        from codepulse.desktop.theme.desktop_ui import draw_chevron

        class _GroupChevron(QWidget):
            def __init__(self, is_open: bool, owner: QWidget):
                super().__init__(owner)
                self._open = is_open
                self.setFixedSize(12, 16)
                self.setCursor(Qt.CursorShape.PointingHandCursor)

            def set_open(self, is_open: bool) -> None:
                self._open = is_open
                self.update()

            def paintEvent(self, _event):
                with QPainter(self) as painter:
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    draw_chevron(
                        painter,
                        QPointF(self.width() / 2.0, self.height() / 2.0),
                        size=2.6,
                        color=theme.token_color("muted"),
                        direction="down" if self._open else "right",
                    )

        return _GroupChevron(expanded, parent)

    def _make_metric_row(
        self,
        name: str,
        tokens: int,
        pct: float,
        colour: str,
        *,
        is_remaining: bool = False,
        dot_round: bool = False,
        show_tokens: bool = True,
        expandable: bool = False,
        expanded: bool = False,
        on_toggle=None,
        indent: int = 0,
        compact: bool = False,
    ) -> QWidget:
        if expandable:
            class _ExpandableRow(QWidget):
                def __init__(self, parent_popup):
                    super().__init__(parent_popup)
                    self._press_pos = None
                    self._on_toggle = None

                def mousePressEvent(self, event):
                    if event.button() == Qt.MouseButton.LeftButton:
                        self._press_pos = event.globalPosition().toPoint()
                        event.accept()
                        return
                    super().mousePressEvent(event)

                def mouseReleaseEvent(self, event):
                    if event.button() == Qt.MouseButton.LeftButton:
                        start = self._press_pos
                        self._press_pos = None
                        if (
                            start is not None
                            and callable(self._on_toggle)
                            and (event.globalPosition().toPoint() - start).manhattanLength() < 4
                            and not any(child.hasSelectedText() for child in self.findChildren(QLabel))
                        ):
                            self._on_toggle()
                        event.accept()
                        return
                    super().mouseReleaseEvent(event)

            row = _ExpandableRow(self)
        else:
            row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(indent, 0, 0, 0)
        layout.setSpacing(8)

        swatch_size = 8 if compact else _Swatch.SIZE
        swatch = _Swatch(
            "#323642" if (is_remaining and theme.is_dark()) else ("#E4E4E7" if is_remaining else colour),
            size=swatch_size,
            dot=dot_round,
            parent=row,
        )
        layout.addWidget(swatch, 0, Qt.AlignmentFlag.AlignVCenter)

        ink = theme.token("ink")
        muted = theme.token("muted")
        font_css = UI_FONT_STACK_CSS

        name_colour = muted
        name_size = self.COMPACT_ROW_PX if compact else self.ROW_PX
        lbl = QLabel(name, row)
        theme.apply_stylesheet(
            lbl,
            f"background:transparent; border:none; color:{name_colour}; font-size:{name_size}px;"
            f" font-weight:400; font-family:{font_css};",
        )
        self._selectable(lbl)

        chevron = None
        if expandable:
            name_wrap = QWidget(row)
            name_layout = QHBoxLayout(name_wrap)
            name_layout.setContentsMargins(0, 0, 0, 0)
            name_layout.setSpacing(4)
            name_layout.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)
            chevron = self._make_chevron(expanded, name_wrap)
            name_layout.addWidget(chevron, 0, Qt.AlignmentFlag.AlignVCenter)
            name_layout.addStretch(1)
            layout.addWidget(name_wrap, 1)
            row.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            layout.addWidget(lbl, 1)

        if show_tokens:
            tok_size = self.COMPACT_ROW_PX if compact else self.ROW_PX
            tok = QLabel(tokens_text(tokens), row)
            tok.setToolTip(f"{tokens:,} tokens")
            tok.setFont(self._tabular_font(tok_size, 400))
            tok.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            theme.apply_stylesheet(
                tok,
                f"background:transparent; border:none; color:{muted}; font-size:{tok_size}px;"
                f" font-weight:400; font-family:{font_css};",
            )
            layout.addWidget(self._selectable(tok))

        pct_size = self.COMPACT_ROW_PX if compact else self.ROW_PX
        pct_lbl = QLabel(f"{pct:.1f}%", row)
        pct_lbl.setFont(self._tabular_font(pct_size, 500))
        pct_lbl.setFixedWidth(self._pct_column_width())
        pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        theme.apply_stylesheet(
            pct_lbl,
            f"background:transparent; border:none; color:{ink}; font-size:{pct_size}px;"
            f" font-weight:500; font-family:{font_css};",
        )
        layout.addWidget(self._selectable(pct_lbl))

        if expandable:
            row._chevron = chevron
            row._on_toggle = on_toggle

            class _ChildClickFilter(QObject):
                def eventFilter(self, _watched, event):
                    etype = event.type()
                    if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                        row._press_pos = event.globalPosition().toPoint()
                    elif etype == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                        start = row._press_pos
                        row._press_pos = None
                        if (
                            start is not None
                            and callable(row._on_toggle)
                            and (event.globalPosition().toPoint() - start).manhattanLength() < 4
                            and not any(child.hasSelectedText() for child in row.findChildren(QLabel))
                        ):
                            row._on_toggle()
                    return False

            filt = _ChildClickFilter(row)
            row._click_filter = filt
            for target in row.findChildren(QWidget):
                target.installEventFilter(filt)
        return row

    def _toggle_group(self, name: str, sub_box: QWidget, chevron: QWidget | None) -> None:
        from codepulse.desktop.theme import desktop_ui as ui
        with ui.disclosure_batch(self):
            if name in self._expanded_groups:
                self._expanded_groups.remove(name)
                sub_box.hide()
                if chevron is not None and hasattr(chevron, "set_open"):
                    chevron.set_open(False)
            else:
                self._expanded_groups.add(name)
                sub_box.show()
                if chevron is not None and hasattr(chevron, "set_open"):
                    chevron.set_open(True)
            self._relayout_after_rebuild()
            if self._last_anchor is not None and self.isVisible():
                self.show_at(self._last_anchor)

    def _set_budget_detail(self, pressure: ContextPressure, show_usage: bool, auto_compact: bool) -> None:
        used, window, threshold = pressure.used, pressure.window_tokens, pressure.threshold
        self._main_bar.marker = threshold / window if not pressure.is_overflow else 0.0
        # 低占用时仅保留刻度。临近阈值才展开提示，避免和整窗剩余空间混淆。
        near_limit = threshold > 0 and used >= threshold * 0.8
        self._threshold.setVisible(near_limit)
        self._headroom.setVisible(near_limit or pressure.is_overflow)
        limit = tokens_text(threshold) if show_usage else f"{threshold / window:.1%}"
        self._threshold.setText(f"压缩阈值 {limit}")
        lines = [f"{used:,} / {window:,} tokens"] if show_usage else []
        if threshold:
            lines.append(f"压缩阈值 {threshold:,} tokens" if show_usage else self._threshold.text())
            if show_usage:
                lines.append(f"输出及安全预留 {max(0, window - threshold):,} tokens")
        self._headroom_tone = "muted"
        if pressure.is_overflow:
            excess = f" {tokens_text(pressure.overflow_tokens)}" if show_usage else ""
            detail = f"超出窗口{excess}"
            lines.append("下方分类占比按已用量计算")
            self._headroom_tone = "danger"
        elif not auto_compact:
            detail = "自动压缩已关闭"
        elif not threshold:
            detail = ""
        elif used >= threshold:
            detail = "已达压缩阈值"
            self._headroom_tone = "warning"
        else:
            gap = tokens_text(threshold - used) if show_usage else f"{(threshold - used) / window:.1%}"
            detail = f"距阈值还有 {gap}"
        self._headroom.setText(detail)
        if detail:
            if show_usage and auto_compact and used < threshold:
                lines.append(f"距阈值还有 {threshold - used:,} tokens")
            else:
                lines.append(detail)
        hint = "\n".join(lines)
        for widget in (self._fraction, self._main_bar, self._headroom, self._threshold):
            widget.setToolTip(hint)
        self._main_bar.setAccessibleDescription(hint)

    def set_values(
        self,
        used: int,
        window_tokens: int,
        threshold: int,
        hit: int,
        show_usage: bool = True,
        *,
        breakdown=None,
        cache_stats=None,
        compactions: int = 0,
        basis: str = "",
        window_source: str = "",
        previous_model: str = "",
        target_window: int = 0,
        cache_estimated: bool = False,
        auto_compact: bool = True,
    ) -> None:
        used = max(0, int(used))
        window_tokens = max(1, int(window_tokens))
        pressure = evaluate_context_pressure(used, window_tokens, threshold)
        # 次数即本会话真正生效过的压缩次数（见 ContextManager.acompact）。
        self.setFixedWidth(self._target_card_width())
        self._compact_pill.set_count(int(compactions or 0))
        source = window_source_label(window_source) if window_source else ""
        explanation = " · ".join(part for part in (basis, source) if part)
        if explanation:
            explanation += "\n上限以服务商为准"
        self._title.setToolTip(explanation)
        self._title.setAccessibleDescription(explanation)
        self._model_note_full = ""
        self._model_note.clear()
        self._model_note.setToolTip("")
        self._model_note.setVisible(bool(previous_model))
        if previous_model:
            target = f" {tokens_text(target_window)}" if show_usage and target_window else ""
            self._model_note_full = f"上次请求 {previous_model}  →  已选模型{target}"
            self._sync_model_note_elide()
            self._model_note.setToolTip(self._model_note_full)
        self._set_budget_detail(pressure, show_usage, auto_compact)
        self._sync_ink()

        if used <= 0:
            self.usage.setText("上下文尚未使用")
            self._fraction.setText(tokens_text(window_tokens) if show_usage else "")
        else:
            # 容量表百分比严格限制在 0.0%–100.0%，杜绝任何极端路径出现 >100% 数值。
            used_tenths = min(1000, round(used * 1000 / window_tokens))
            self.usage.setText(f"已使用 {used_tenths / 10:.1f}%")
            self._fraction.setText(
                f"{tokens_text(used)} / {tokens_text(window_tokens)}" if show_usage else ""
            )

        if breakdown is None:
            breakdown = [
                ("上下文消息", used, "#2563eb", False, []),
                ("剩余空间", max(0, window_tokens - used), "", True, []),
            ] if used > 0 else [("剩余空间", window_tokens, "", True, [])]

        self._clear_box(self._rows_box, self._row_widgets)
        self._clear_box(self._rows_box, self._sub_containers)
        normalised = [
            (entry[0], entry[1], entry[2], entry[3], list(entry[4]) if len(entry) > 4 else [])
            for entry in breakdown
        ]
        # 极端情况下 used > window_tokens 时隐藏「剩余空间 0 / 0.0%」，各已用分类严格归一化至 100.0%。
        visible_rows = [
            (name, tokens, colour, is_rem, children)
            for name, tokens, colour, is_rem, children in normalised
            if (not is_rem and tokens > 0) or (is_rem and not pressure.is_overflow)
        ]
        used_items = [i for i, (_, _, _, is_rem, _) in enumerate(visible_rows) if not is_rem]
        used_sum = sum(visible_rows[i][1] for i in used_items)
        if used <= 0:
            row_tenths = [1000 if visible_rows[i][3] else 0 for i in range(len(visible_rows))]
        elif pressure.is_overflow:
            used_pct_alloc = _allocate_largest_remainder(
                1000, [visible_rows[i][1] for i in used_items]
            ) if used_sum > 0 else [0] * len(used_items)
            alloc_iter = iter(used_pct_alloc)
            row_tenths = [0 if visible_rows[i][3] else next(alloc_iter) for i in range(len(visible_rows))]
        else:
            header_tenths = min(1000, round(used * 1000 / window_tokens))
            used_pct_alloc = _allocate_largest_remainder(
                header_tenths, [visible_rows[i][1] for i in used_items]
            ) if used_sum > 0 else [0] * len(used_items)
            alloc_iter = iter(used_pct_alloc)
            row_tenths = []
            for i in range(len(visible_rows)):
                if visible_rows[i][3]:
                    row_tenths.append(max(0, 1000 - header_tenths))
                else:
                    row_tenths.append(next(alloc_iter))

        seg_denom = float(used_sum if (pressure.is_overflow and used_sum > 0) else window_tokens)
        segments: list[tuple[float, QColor]] = []
        for idx, (name, tokens, colour, is_rem, children) in enumerate(visible_rows):
            pct = row_tenths[idx] / 10.0
            if not is_rem and tokens > 0 and seg_denom > 0:
                segments.append((tokens / seg_denom, QColor(colour)))
            has_children = bool(children) and not is_rem
            expanded = has_children and (name in self._expanded_groups)

            sub_box = None
            if has_children:
                sub_box = QWidget(self)
                sub_layout = QVBoxLayout(sub_box)
                sub_layout.setContentsMargins(0, 0, 0, 2)
                sub_layout.setSpacing(5)
                child_tenths = _allocate_largest_remainder(
                    row_tenths[idx], [c_tok for _, c_tok, _ in children]
                )
                for c_idx, (c_name, c_tokens, c_colour) in enumerate(children):
                    c_row = self._make_metric_row(
                        c_name,
                        c_tokens,
                        child_tenths[c_idx] / 10.0,
                        c_colour,
                        dot_round=True,
                        show_tokens=show_usage,
                        indent=14,
                        compact=True,
                    )
                    sub_layout.addWidget(c_row)
                sub_box.setVisible(expanded)

            w = self._make_metric_row(
                name,
                tokens,
                pct,
                colour,
                is_remaining=is_rem,
                show_tokens=show_usage,
                expandable=has_children,
                expanded=expanded,
            )
            if has_children and sub_box is not None:
                chevron = getattr(w, "_chevron", None)
                w._on_toggle = lambda group_name=name, box=sub_box, chev=chevron: self._toggle_group(
                    group_name, box, chev
                )

            self._rows_box.addWidget(w)
            self._row_widgets.append(w)
            if sub_box is not None:
                self._rows_box.addWidget(sub_box)
                self._sub_containers.append(sub_box)
        self._main_bar.set_segments(segments)

        self._clear_box(self._cache_rows_box, self._cache_widgets)
        total_cache_io = sum(t for _, t, _ in cache_stats) if cache_stats and show_usage else 0
        has_cache = total_cache_io > 0
        for widget in (self._cache_divider, self._cache_title, self._cache_total, self._cache_bar):
            widget.setVisible(has_cache)
        if has_cache:
            self._cache_title.setText("输入构成 · 估算" if cache_estimated else "上次请求输入")
            self._cache_total.setText(tokens_text(total_cache_io))
            self._cache_total.setToolTip(f"{total_cache_io:,} tokens · 按本次输入计算")
            c_tenths = _allocate_largest_remainder(1000, [t for _, t, _ in cache_stats])
            c_segs: list[tuple[float, QColor]] = []
            for idx, (name, tokens, colour) in enumerate(cache_stats):
                pct = c_tenths[idx] / 10.0
                if tokens > 0:
                    c_segs.append((tokens / total_cache_io, QColor(colour)))
                w = self._make_metric_row(name, tokens, pct, colour, dot_round=True, show_tokens=True)
                self._cache_rows_box.addWidget(w)
                self._cache_widgets.append(w)
            self._cache_bar.set_segments(c_segs)
        else:
            self._cache_total.clear()
            self._cache_total.setToolTip("")
            self._cache_bar.set_segments([])

        self._relayout_after_rebuild()

    def _relayout_after_rebuild(self) -> None:
        """重建行之后先让新行真正「可见」，再量卡片尺寸。"""
        for widget in (*self._row_widgets, *self._cache_widgets):
            widget.show()
        for sub_box in self._sub_containers:
            for child in sub_box.findChildren(QWidget):
                child.show()
        layout = self.layout()
        if layout is not None:
            layout.activate()
        self.adjustSize()

    def _conversation_bounds(self) -> QRect | None:
        """返回对话区域在父控件坐标系内的矩形；无独立对话区时退回父控件矩形。"""
        from codepulse.desktop.theme.desktop_popup import conversation_bounds_widget

        window = self.parentWidget()
        if window is None:
            return None
        pane = conversation_bounds_widget(window)
        if pane is not None and pane is not window:
            pane_rect = QRect(pane.mapTo(window, QPoint(0, 0)), pane.size())
            overlap = window.rect().intersected(pane_rect)
            if overlap.width() >= 120 and overlap.height() >= 120:
                return overlap
        return window.rect()

    def _target_card_width(self) -> int:
        desired = typography.ui_px(self.CARD_WIDTH)
        bounds = self._conversation_bounds()
        if bounds is None or bounds.width() <= 0:
            return desired
        avail = max(1, bounds.width() - 2 * self.EDGE_MARGIN)
        if avail >= desired:
            return desired
        # 优先按对话列可用宽度收窄，避免放大字号或拉窄聊天列时卡片溢出到侧栏/工作区。
        min_hint = self.minimumSizeHint().width() if self.layout() is not None else 0
        floor = max(1, min(desired, min_hint)) if min_hint > 0 else 1
        return min(desired, max(floor, avail))

    def _sync_model_note_elide(self) -> None:
        if not self._model_note_full:
            return
        self._model_note.setText(self._model_note.fontMetrics().elidedText(
            self._model_note_full, Qt.TextElideMode.ElideMiddle, max(1, self.width() - 32)
        ))

    def sync_width(self) -> bool:
        target = self._target_card_width()
        if self.width() == target:
            return False
        self.setFixedWidth(target)
        self._sync_model_note_elide()
        self._relayout_after_rebuild()
        return True

    def refresh_typography(self) -> None:
        self._sync_ink()
        self.sync_width()
        if self._last_anchor is not None and self.isVisible():
            self.show_at(self._last_anchor)

    def show_at(self, anchor: QPoint) -> None:
        self._last_anchor = QPoint(anchor)
        self.sync_width()
        self.adjustSize()
        self._sync_ink()
        bounds = self._conversation_bounds()
        x = anchor.x() - self.width() // 2
        y = anchor.y() - self.height() - 10
        if bounds is not None:
            pad = self.EDGE_MARGIN
            min_x = bounds.left() + pad
            max_x = bounds.right() + 1 - self.width() - pad
            x = min_x if max_x < min_x else max(min_x, min(x, max_x))
            min_y = bounds.top() + pad
            max_y = bounds.bottom() + 1 - self.height() - pad
            y = min_y if max_y < min_y else max(min_y, min(y, max_y))
        self.move(x, y)
        self._tip_x = max(11, min(self.width() - 11, anchor.x() - x))
        self.update()
        self.raise_()
        self.show()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        from codepulse.desktop.theme.desktop_scaling import sync_deferred_typography_on_show
        sync_deferred_typography_on_show(self)
        self._sync_ink()

    def _sync_ink(self) -> None:
        ink = theme.token("ink")
        muted = theme.token("muted")
        border = theme.token("border")
        headroom_color = theme.token(self._headroom_tone)
        font_css = UI_FONT_STACK_CSS
        key = (ink, muted, border, headroom_color, font_css, round(float(typography.ui_scale()), 3))
        if getattr(self, "_style_key", None) == key:
            return
        self._style_key = key

        def style(label: QLabel, size: int, weight: int, color: str) -> None:
            css_weight = typography.css_font_weight(weight)
            label.setFont(self._tabular_font(size, css_weight))
            theme.apply_stylesheet(
                label,
                f"background:transparent; border:none; color:{color}; font-size:{size}px;"
                f" font-weight:{css_weight}; font-family:{font_css};",
            )

        style(self._title, self.TITLE_PX, 500, ink)
        style(self._model_note, 11, 400, muted)
        style(self.usage, self.USAGE_PX, 700, ink)
        style(self._fraction, self.FRACTION_PX, 500, ink)
        style(self._threshold, 10, 400, muted)
        style(self._headroom, 10, 400, headroom_color)
        style(self._cache_title, 11, 500, ink)
        style(self._cache_total, 11, 500, ink)
        self._cache_divider.setStyleSheet(f"background:{border}; border:none;")
        # 胶囊的底色 / 字色在 paintEvent 里按 token 取，换主题后重画一次即可。
        self._compact_pill.update()

    def mousePressEvent(self, event):
        """卡面自己吃掉左键，空白处也不让点击穿透到下面的对话区。

        文字标签各自可圈选、会处理落在字上的按下；这里兜住标签之间的间距、
        色块和进度条。以前卡片对鼠标完全穿透，点在卡上的任何位置都会落到
        对话区，被钉住态的「点外面就收」过滤器当成外部点击。
        """
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect())
            if theme.animation_enabled():
                path = QPainterPath()
                path.addRoundedRect(rect, self.RADIUS, self.RADIUS)
                theme.paint_animation_backdrop(self, painter, rect, self.RADIUS, path=path)
                theme.paint_surface(
                    painter, rect, self.RADIUS,
                    fill=theme.animation_surface_color(), border="border_strong",
                )
                return
            theme.paint_surface(painter, rect, self.RADIUS, fill=theme.token_color("sheet"), border="border")


class ContextRing(QWidget):
    """Small context ring next to the model selector; hover only highlights the
    capsule, clicking opens the interactive breakdown card."""

    DIAMETER = 20
    STROKE = 2.5
    _overhead_ready = Signal(object, object, object)

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.app_window = window
        self.used = 0
        self.window_tokens = DEFAULT_CONTEXT_WINDOW
        self.threshold = compaction_threshold(DEFAULT_CONTEXT_WINDOW)
        self.pressure: ContextPressure = evaluate_context_pressure(0, DEFAULT_CONTEXT_WINDOW, self.threshold)
        self.window_source: str = "default"
        self.cross_model_anchor: bool = False
        self.anchor_model: str = ""
        self.hit = 0
        self._text_ref = None
        self._overhead_job_key = None
        self._overhead_ready.connect(self._on_overhead_ready, Qt.ConnectionType.QueuedConnection)
        #: 上一次称读数时用的那个会话对象（弱引用，不比 id，避免 id 复用误判）。
        self._conversation_ref = None
        #: 点过之后卡片被「钉住」：鼠标松开、指针移开都不收，再点一次才收。
        self._pinned = False
        #: 钉住期间才挂的应用级收卡过滤器（见 `_arm_click_away`）。
        self._click_away = False
        self.setFixedSize(self.DIAMETER, self.DIAMETER)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        # 这枚胶囊现在点了有反应，指针给手形；箭头会让人以为它只是个读数。
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.popup = ContextPopup(self.app_window)
        self.refresh()

    def align_with(self, widget) -> None:
        """让圆心跟某个控件的文字「中心对中心」（输入栏里是模型名）。"""
        self._text_ref = widget
        self.update()

    def _compact_offset(self) -> float:
        """折叠态圆环要下沉多少，才能和旁边的模型名「中心对中心」。

        文字按 ``AlignVCenter`` 绘制时 Qt 居中的是 ascent+descent 组成的行盒，
        而文字真正的视觉中心是它**字形外接矩形**的上下边中点（含 g/p 的下伸部）。
        圆心只跟行盒走就会比文字高一线，所以按字形外接矩形把圆心挪到同一条
        中线上。字重算没有缓存——换了模型名，圆环自动跟着重新对齐。
        """
        ref = self._text_ref
        if ref is not None and getattr(ref, 'compact', False):
            return 0.0
        font = ref.font() if ref is not None else text_font(15)
        text = ref.text() if ref is not None else ""
        cache_key = (id(ref) if ref is not None else 0, ref.height() if ref is not None else 0, font.key(), text)
        cached = getattr(self, "_compact_offset_cache", None)
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        metrics = QFontMetricsF(font, self)
        if not text:
            offset = (metrics.ascent() - metrics.capHeight()) / 2
            self._compact_offset_cache = (cache_key, offset)
            return offset
        line_box_centre = ref.height() / 2
        baseline = line_box_centre + (metrics.ascent() - metrics.descent()) / 2
        glyphs = metrics.tightBoundingRect(text)
        # 旁边的模型名由 `draw_text_centred` 绘制：它已经按视觉中心上移了
        # `visual_centre_shift`。这里要减掉同一个位移，圆环才跟文字同一条中线。
        from codepulse.desktop.theme.desktop_typography import visual_centre_shift
        offset = (baseline + (glyphs.top() + glyphs.bottom()) / 2 - line_box_centre
                  - visual_centre_shift(font))
        self._compact_offset_cache = (cache_key, offset)
        return offset

    def _active_provider_config(self):
        providers = getattr(self.app_window, "providers", None) or ()
        p_idx = int(getattr(self.app_window, "provider_index", 0) or 0)
        if not (0 <= p_idx < len(providers)):
            return None
        return providers[p_idx]

    def _provider_config_for(self, model: str, provider: str = ""):
        providers = getattr(self.app_window, "providers", None) or ()
        target_model = str(model or "").strip().lower()
        target_provider = str(provider or "").strip().lower()
        if not target_model:
            return None
        if target_provider:
            for item in providers:
                if (
                    str(getattr(item, "model", "") or "").strip().lower() == target_model
                    and str(getattr(item, "name", "") or "").strip().lower() == target_provider
                ):
                    return item
        for item in providers:
            if str(getattr(item, "model", "") or "").strip().lower() == target_model:
                return item
        return None

    def _effective_active_provider_config(self, provider_cfg):
        if provider_cfg is None:
            return None
        resolver = getattr(self.app_window, "_effective_provider_config", None)
        if callable(resolver):
            try:
                return resolver(provider_cfg)
            except Exception:
                return provider_cfg
        return provider_cfg

    def _is_idle_cross_model(self, conversation, provider_cfg) -> bool:
        """当前会话锚点仍属于上一执行模型、尚未在新模型上完成压缩或取得实测用量时返回 True。

        即使刚按下发送（busy=True）正处于自动压缩前/压缩中，也保持上一轮窗口锚定，
        直到压缩替换历史（清空锚点）或后端发出新模型 usage 后才切换，
        防止发送瞬间先闪红 100% 再掉回低占比。
        """
        if provider_cfg is None:
            return False
        if not getattr(conversation, "history", None):
            return False
        if int(getattr(conversation, "_anchor_window_tokens", 0) or 0) <= 0:
            return False
        if not str(getattr(conversation, "_anchor_model", "") or "").strip():
            return False
        active_model = str(getattr(provider_cfg, "model", "") or "")
        active_provider = str(getattr(provider_cfg, "name", "") or "")
        anchor_matches = getattr(conversation, "anchor_matches", None)
        return bool(active_model and callable(anchor_matches) and not anchor_matches(active_model, active_provider))

    def _numbers(self, used=None, *, defer_overhead: bool = False):
        conversation = self.app_window.conversation
        deferred_pending = False
        if used is None:
            if (
                getattr(conversation, "_anchor_input_tokens", None) is None
                and getattr(conversation, "history", None)
            ):
                projected = _effective_history(self.app_window, conversation)
                if defer_overhead:
                    used = conversation.estimate_tokens(projected)
                    deferred_pending = True
                else:
                    est_overhead = sum(
                        _estimate_overhead_parts(self.app_window, conversation, include_history_tools=True).values()
                    )
                    used = conversation.estimate_tokens(
                        projected,
                        overhead_tokens=est_overhead if est_overhead > 0 else None,
                    )
            else:
                used = conversation.estimate_tokens()
        active_window = int(getattr(self.app_window, "context_window", DEFAULT_CONTEXT_WINDOW))
        provider_cfg = self._active_provider_config()
        cross_model_idle = self._is_idle_cross_model(conversation, provider_cfg)
        # 与 tok/s 保持一致：仅切换输入框下拉框、尚未向新模型发起请求时，
        # 圆环仍按上一真实执行轮次的窗口计量，不拿旧轮 token 除以新模型窗口制造跳变或 >100%；
        # 真正发送下一轮后由后端运行时自动压缩/适配并按新模型实测结果刷新。
        if cross_model_idle:
            total = int(getattr(conversation, "_anchor_window_tokens", 0) or active_window)
            anchor_cfg = self._provider_config_for(
                getattr(conversation, "_anchor_model", ""),
                getattr(conversation, "_anchor_provider", ""),
            )
            meter_cfg = anchor_cfg
        else:
            total = active_window
            meter_cfg = provider_cfg

        live_provider = getattr(self.app_window, "live_provider", None)
        use_live_provider = live_provider is not None and not cross_model_idle
        if use_live_provider and meter_cfg is not None and not getattr(self.app_window, "busy", False):
            live_model = str(getattr(live_provider, "model", "") or "")
            live_name = str(getattr(live_provider, "name", "") or "")
            cfg_model = str(getattr(meter_cfg, "model", "") or "")
            cfg_name = str(getattr(meter_cfg, "name", "") or "")
            if (live_model and cfg_model and live_model != cfg_model) or (
                live_name and cfg_name and live_name != cfg_name
            ):
                use_live_provider = False
        live_out = getattr(live_provider, "_max_output_tokens", None) if use_live_provider else None
        output_tokens: int | None = int(live_out) if isinstance(live_out, int) and live_out > 0 else None
        if output_tokens is None and meter_cfg is not None:
            from codepulse.reasoning import output_budget
            effective_cfg = self._effective_active_provider_config(meter_cfg)
            raw_out = output_budget(effective_cfg)
            if isinstance(raw_out, int) and raw_out > 0:
                output_tokens = raw_out
        cache, incoming = _step_cache_numbers(self.app_window, used, total)
        hit = round(cache / (incoming + cache) * 100) if (incoming + cache) else 0
        return used, total, compaction_threshold(total, output_tokens), hit, deferred_pending

    def _refresh_deferred_overhead(self):
        ref = getattr(self, "_conversation_ref", None)
        if ref is None or ref() is not self.app_window.conversation:
            return
        if (
            _estimate_overhead_parts is not _REAL_ESTIMATE_OVERHEAD_PARTS
            or _default_tool_definition_map is not _REAL_DEFAULT_TOOL_DEF_MAP
        ):
            self.refresh()
            return
        conversation = self.app_window.conversation
        cache_key, snapshot = _overhead_snapshot(
            self.app_window,
            conversation,
            include_history_tools=True,
        )
        if (
            cache_key is None
            or snapshot is None
            or _lru_window_cache_get(self.app_window, "_context_overhead_cache", cache_key) is not _LRU_MISS
        ):
            self.refresh()
            return
        if self._overhead_job_key == cache_key:
            return
        self._overhead_job_key = cache_key
        conv_ref = weakref.ref(conversation)

        def worker():
            result = None
            try:
                result = _compute_overhead_from_snapshot(snapshot)
            except Exception:
                pass
            try:
                self._overhead_ready.emit(conv_ref, cache_key, result)
            except RuntimeError:
                pass

        threading.Thread(target=worker, name="codepulse-overhead", daemon=True).start()

    def _on_overhead_ready(self, conv_ref, cache_key, result) -> None:
        if self._overhead_job_key == cache_key:
            self._overhead_job_key = None
        if result is None:
            return
        conv = conv_ref() if conv_ref is not None else None
        if conv is None or conv is not self.app_window.conversation:
            return
        _lru_window_cache_put(self.app_window, "_context_overhead_cache", cache_key, result)
        self.refresh()

    def refresh(self, *, used=None, repaint=True, defer_overhead: bool = False):
        self.used, self.window_tokens, self.threshold, self.hit, deferred_pending = self._numbers(
            used, defer_overhead=defer_overhead
        )
        self.pressure = evaluate_context_pressure(self.used, self.window_tokens, self.threshold)
        conversation = self.app_window.conversation
        provider_cfg = self._active_provider_config()
        self.cross_model_anchor = self._is_idle_cross_model(conversation, provider_cfg)
        self.anchor_model = str(getattr(conversation, "_anchor_model", "") or "") if self.cross_model_anchor else ""
        if self.cross_model_anchor:
            self.window_source = "anchor"
        elif provider_cfg is not None:
            info = resolve_window_info(provider_cfg)
            self.window_source = info.source if info.tokens == self.window_tokens else "runtime"
        else:
            self.window_source = str(getattr(self.app_window, "context_window_source", "default") or "default")

        self._conversation_ref = weakref.ref(conversation)
        history = getattr(conversation, "history", None)
        self.conversation_signature = (
            id(history), len(history), id(history[-1]) if history else None,
            getattr(conversation, "_anchor_input_tokens", None), getattr(conversation, "_anchor_units", 0)
        ) if history is not None else None
        self.setToolTip("")  # Only the custom tooltip should appear on hover.
        self.setAccessibleName("上下文用量")
        clamped_pct = min(100.0, self.used / self.window_tokens * 100.0) if self.window_tokens else 0.0
        fraction = (f"（{tokens_text(self.used)} / {tokens_text(self.window_tokens)}）"
                    if getattr(self.app_window, "show_usage", True) else "")
        self.setAccessibleDescription(
            f"上下文 {clamped_pct:.1f}%{fraction}"
            f" · {window_source_label(self.window_source)}"
            + (f" · 上次请求 {self.anchor_model}" if self.cross_model_anchor else "")
        )
        self._sync_capsule_width()
        if repaint:
            self.update()
        if deferred_pending:
            QTimer.singleShot(100, self, self._refresh_deferred_overhead)

    def _percent_text(self) -> str:
        if self.used <= 0 or not self.window_tokens:
            return ""
        pct = min(100.0, self.used / self.window_tokens * 100.0)
        return f"{pct:.1f}%"

    def _ring_font(self):
        from codepulse.desktop.theme.desktop_typography import control_font

        font = control_font(11.5)
        font.setWeight(font.Weight.Medium)
        return font

    def _sync_capsule_width(self) -> None:
        text = self._percent_text()
        if not text:
            if self.width() != self.DIAMETER or self.height() != self.DIAMETER:
                self.setFixedSize(self.DIAMETER, self.DIAMETER)
            return
        font = self._ring_font()
        metrics = QFontMetricsF(font, self)
        h = typography.ui_px(28)
        w = int(round(8 + 12 + 6 + metrics.horizontalAdvance(text) + 8))
        if self.width() != w or self.height() != h:
            self.setFixedSize(w, h)

    def _sync_conversation(self) -> None:
        """会话对象被换掉时，先把读数重新称一遍再画。

        ``used`` 是 ``refresh`` 那一刻算好存下来的，而「新会话」「切项目」
        「编辑后重发」换掉的都是 ``app_window.conversation`` 这个**对象本身**，
        换的人不一定记得回头刷新圆环。漏了这一下，新建的空会话仍顶着上一场的
        百分比：实测上一场 62K/200K，新会话第一帧就画成一圈 31% 的弧，看起来
        像"还没开口就用了三成上下文"。
        这里只比一次对象身份，稳态零成本；真换了才走重算那一遍。
        """
        reference = self._conversation_ref
        conversation = self.app_window.conversation
        if reference is not None and reference() is conversation:
            return
        # 画之前已经"在画这一帧"了，不必再 schedule 一次重绘。
        self.refresh(repaint=False)

    def ratio(self) -> float:
        return min(1.0, self.used / self.window_tokens) if self.window_tokens else 0.0

    def _colour(self) -> QColor:
        pressure = evaluate_context_pressure(self.used, self.window_tokens, self.threshold)
        dark = theme.is_dark()
        if pressure.is_overflow or pressure.raw_ratio >= 0.95:
            return theme.token_color("danger")
        if pressure.level in ("threshold", "warning") or pressure.raw_ratio >= 0.75:
            return QColor("#e0ad2b") if dark else QColor("#ac830b")
        if pressure.level == "elevated" or pressure.raw_ratio >= 0.50:
            return QColor("#60a5fa") if dark else QColor("#2563eb")
        if self.property("composerCompact"):
            # 低占用态保持中性墨色，不抢模型名与权限色的注意力。
            return theme.token_color("ink_soft")
        return theme.token_color("accent")

    def _is_tinted_level(self) -> bool:
        pressure = evaluate_context_pressure(self.used, self.window_tokens, self.threshold)
        return pressure.level != "normal" or pressure.raw_ratio >= 0.50

    def _device_y_phase(self, device_dy: float | None = None) -> float:
        if device_dy is None:
            win = self.window()
            if win is not None and win is not self:
                dpr = float(self.devicePixelRatioF() or 1.0)
                device_dy = float(self.mapTo(win, QPoint(0, 0)).y()) * dpr
            else:
                device_dy = 0.0
        phase = round((float(device_dy) % 1.0) * 16.0) / 16.0
        return 0.0 if phase >= 1.0 or phase < 0.0 else phase

    def _percent_alignment(self, text: str, dpr: float, dy_phase: float) -> tuple[float, float]:
        """Compute exact baseline Y and ring center Y so the arc and percentage text share the same visual center."""
        height = float(self.height())
        font = self._ring_font()
        cache = getattr(self, "_percent_align_cache", None)
        if cache is None:
            cache = {}
            self._percent_align_cache = cache
        key = (font.key(), round(dpr, 3), round(dy_phase, 4), text, round(height, 2))
        cached = cache.get(key)
        if cached is not None:
            return cached

        path = QPainterPath()
        path.addText(0.0, 0.0, font, text)
        pb = path.boundingRect()
        line_centre = height / 2.0
        if pb.isEmpty():
            result = (line_centre, line_centre)
            cache[key] = result
            return result

        raw_baseline = line_centre - (pb.top() + pb.bottom()) / 2.0
        baseline_y = round(raw_baseline * dpr) / dpr if dpr > 0 else raw_baseline
        ring_center_y = line_centre

        w_px = max(16, int(math.ceil(pb.width() * dpr)) + 12)
        h_px = max(16, int(math.ceil((height + 2.0) * dpr)))
        probe = QImage(w_px, h_px, QImage.Format.Format_ARGB32_Premultiplied)
        probe.setDevicePixelRatio(dpr)
        probe.fill(0)
        with QPainter(probe) as p:
            p.translate(0.0, dy_phase / dpr)
            p.setFont(font)
            p.setPen(QColor(255, 255, 255))
            p.drawText(QPointF(2.0, baseline_y), text)
        raw = bytes(probe.constBits())
        stride = probe.bytesPerLine()
        span = probe.width() * 4
        alpha_offset = 3 if sys.byteorder == "little" else 0
        row_alphas = [
            max(raw[y * stride + alpha_offset : y * stride + span : 4], default=0)
            for y in range(probe.height())
        ]
        peak = max(row_alphas) if row_alphas else 0
        if peak > 0:
            threshold = peak * 0.4
            active = [y for y, alpha in enumerate(row_alphas) if alpha >= threshold]
            if active:
                text_mid_px = (active[0] + active[-1]) / 2.0 - dy_phase
                ring_center_y = (text_mid_px + 0.5) / dpr

        if len(cache) >= 64:
            cache.clear()
        result = (baseline_y, ring_center_y)
        cache[key] = result
        return result

    def _ring_geometry(self, *, dy_phase: float | None = None) -> tuple[QRectF, float]:
        """圆环的绘制矩形与线宽；有百分比文字时与文字同心居中绘制。"""
        compact = bool(self.property("composerCompact"))
        text = self._percent_text()
        if text:
            stroke = 2.0
            d = 12.0
            dpr = float(self.devicePixelRatioF() or 1.0)
            phase = self._device_y_phase() if dy_phase is None else dy_phase
            _, ring_center_y = self._percent_alignment(text, dpr, phase)
            y = ring_center_y - d / 2.0
            return QRectF(8.0, y, d, d), stroke
        stroke = 1.5 if compact else self.STROKE
        inset = 4.5 if compact else stroke / 2 + .5
        rect = QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset)
        if compact:
            # 跟模型名共用同一条视觉中线，而不是行盒中心。
            rect.translate(0, self._compact_offset())
        return rect, stroke

    def paintEvent(self, event):
        """The compact ring uses the same theme as the composer."""
        self._sync_conversation()
        self._paint_ring(event)

    def _paint_ring(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            text = self._percent_text()
            dark = theme.is_dark()
            hovered = self.underMouse()
            if text and hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                # 和模型 / 权限胶囊同一档底色与同高绘制：统一用 28px 高 + inside_stroke_rect。
                painter.setBrush(theme.token_color("composer_hover"))
                area = theme.inside_stroke_rect(painter, self.rect(), 2.0)
                painter.drawRoundedRect(area, area.height() / 2.0, area.height() / 2.0)
            dpr = float(self.devicePixelRatioF() or 1.0)
            dy_phase = self._device_y_phase(painter.deviceTransform().dy()) if text else 0.0
            rect, stroke = self._ring_geometry(dy_phase=dy_phase)
            ratio = self.ratio()
            tinted = self._is_tinted_level()
            semantic = self._colour() if tinted else theme.token_color("ink" if hovered else "muted")
            if tinted:
                track_color = QColor(semantic)
                track_color.setAlpha((56 if hovered else 46) if dark else (54 if hovered else 44))
            else:
                track_color = QColor(255, 255, 255, 42 if not hovered else 56) if dark else QColor(0, 0, 0, 34 if not hovered else 46)
            pen = QPen(track_color, stroke)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap if text else Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawArc(rect, 90 * 16, -360 * 16)
            if ratio > 0:
                arc_color = semantic if (text or tinted) else self._colour()
                pen.setColor(arc_color)
                painter.setPen(pen)
                painter.drawArc(rect, 90 * 16, -int(360 * 16 * ratio))
            if text:
                font = self._ring_font()
                painter.setFont(font)
                painter.setPen(semantic)
                baseline_y, _ = self._percent_alignment(text, dpr, dy_phase)
                painter.drawText(QPointF(rect.right() + 6.0, baseline_y), text)

    # ── 点击弹窗 ────────────────────────────────────────────────
    def show_popup(self):
        """点击圆环弹上下文窗口分解卡片；空会话不弹。"""
        from codepulse.desktop.theme.desktop_tooltip import hide_active_tooltip
        hide_active_tooltip()
        meter = getattr(self.app_window, "speed_meter", None)
        if meter is not None and meter.popup.isVisible():
            meter.hide_popup()
        self.refresh()
        if self.used <= 0:
            self.hide_popup()
            return
        breakdown, cache_stats = _context_breakdown_grouped(self.app_window, self.used, self.window_tokens)
        conv = self.app_window.conversation
        basis = "实测校准" if getattr(conv, "_anchor_input_tokens", None) is not None else "本地估算"
        from codepulse.compact.manager import auto_compact_enabled
        self.popup.set_values(
            self.used, self.window_tokens, self.threshold, self.hit,
            getattr(self.app_window, "show_usage", True),
            breakdown=breakdown,
            cache_stats=cache_stats,
            compactions=getattr(conv, "compactions", 0),
            basis=basis,
            window_source=self.window_source,
            previous_model=self.anchor_model,
            target_window=getattr(self.app_window, "context_window", 0),
            cache_estimated=getattr(self.app_window, "last_input_tokens", None) is None,
            auto_compact=auto_compact_enabled(),
        )
        self.popup.show_at(self.mapTo(
            self.app_window,
            QPoint(self.width() // 2, 0),
        ))
        if self._pinned:
            # 只有真钉住才挂应用级过滤器：纯悬停预览一律不碰全局事件流，
            # 免得每次划过输入栏都多一道派发开销。
            self._arm_click_away()

    def reposition_popup(self) -> None:
        if not self.popup.isVisible():
            return
        self.popup.sync_width()
        self.popup.show_at(self.mapTo(self.app_window, QPoint(self.width() // 2, 0)))

    def refresh_typography(self) -> None:
        self._sync_capsule_width()
        self.update()
        if self.popup.isVisible():
            self.show_popup()

    def hide_popup(self):
        # 任何一次收起都撤销「钉住」，否则下一次悬停离开会被残留的钉住状态挡住。
        self._pinned = False
        self._disarm_click_away()
        rect = self.popup.geometry()
        self.popup.hide()
        parent = self.popup.parentWidget()
        if parent is not None:
            parent.update(rect)

    def pin_popup(self) -> None:
        """点一下圆环 = 钉住卡片；再点一下收起。

        结算放在**松开**而不是按下：连点两下时系统把第二下发成
        ``MouseButtonDblClick``（没有配对的 press），按 release 结算才不会漏掉
        那一下，也不会出现"按下收起、松开又打开"的抖动。
        """
        if self._pinned:
            self.hide_popup()
            return
        self._pinned = True
        self.show_popup()

    def is_pinned(self) -> bool:
        return self._pinned

    def _arm_click_away(self) -> None:
        if self._click_away:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._click_away = True

    def _disarm_click_away(self) -> None:
        if not self._click_away:
            return
        self._click_away = False
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def _owns_press(self, watched, event) -> bool:
        """这一下按压算不算「点在圆环或卡片自己身上」。

        圆环不接管按下（`mousePressEvent` 走默认实现 = 忽略），事件会继续冒泡
        给 composer，于是应用级过滤器**同一次按下要看好几遍**：第一遍
        ``watched`` 就是圆环，之后换成 composer。所以除了认祖先链，还要按落点
        认一次——否则「再点一下收起」会在按下那一刻就被当成点外面收掉。

        卡片现在会接住鼠标（文字要能圈选），祖先链已经能认出它；落点再兜一层，
        避免任何穿透式派发的按压被误判成外部点击，把正在看/选字的卡片收掉。
        """
        widget = watched if isinstance(watched, QWidget) else None
        while widget is not None:
            if widget is self or widget is self.popup:
                return True
            widget = widget.parentWidget()
        position = getattr(event, "globalPosition", None)
        if not callable(position):
            return False
        point = position().toPoint()
        if self.rect().contains(self.mapFromGlobal(point)):
            return True
        popup = self.popup
        return popup.isVisible() and popup.rect().contains(popup.mapFromGlobal(point))

    def eventFilter(self, watched, event):
        """钉住期间的收卡手势：点别处、按 Esc、滚走都算"看完了"。"""
        etype = event.type()
        if etype in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            if not self._owns_press(watched, event):
                self.hide_popup()
        elif etype == QEvent.Type.Wheel:
            # 面板不会跟着内容滚动，用户一滚就已经在看别处了。
            if not self._owns_press(watched, event):
                self.hide_popup()
        elif etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            # 不吞这一下：Esc 该继续被输入框之类的控件处理。
            self.hide_popup()
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.pin_popup()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def enterEvent(self, event):
        # 悬停只高亮胶囊本身，不自动弹出卡片；只有点击才打开交互式弹窗。
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        # 卡片仅由点击打开，指针移出胶囊只还原悬停态，不收起已打开的弹窗。
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.hide_popup()
        super().hideEvent(event)

    def moveEvent(self, event):
        # 胶囊宽度变化（如 refresh 后从圆环变宽成百分比胶囊）或窗口缩放会触发
        # 布局重排并派发 moveEvent：弹窗若正开着应重新对齐锚点，而不是把它藏掉。
        if self.popup.isVisible():
            self.popup.show_at(self.mapTo(self.app_window, QPoint(self.width() // 2, 0)))
        super().moveEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            from codepulse.desktop.theme.desktop_tooltip import hide_active_tooltip
            hide_active_tooltip()
            return True
        return super().event(event)


# ── 设置对话框 ────────────────────────────────────────────────

class WallpaperEditor:
    """A themed crop editor; changes stay local until the user applies them."""

    def __init__(self, parent, window, picture, zoom=1., focus_x=.5, focus_y=.5):
        ui = _ui()
        self.dialog = ui.GlassDialog(parent, acrylic=False)
        self.dialog.setWindowTitle("CodePulse · 调整壁纸")
        layout = QVBoxLayout(self.dialog)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)
        header = QHBoxLayout()
        header.addWidget(row_label("调整壁纸", size=20))
        header.addStretch()
        header.addWidget(ui.button("×", self.dialog.reject, width=32))
        layout.addLayout(header)
        layout.addWidget(row_label("拖动图片调整位置，滚轮或滑块缩放", muted=True, size=13))
        self.canvas = WallpaperCanvas(picture, window.size(), zoom, focus_x, focus_y)
        self.canvas.setObjectName("wallpaperCanvas")
        layout.addWidget(self.canvas, 1)
        controls = QHBoxLayout()
        controls.addWidget(row_label("缩放", size=13))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setObjectName("wallpaperZoom")
        self.slider.setRange(100, 400)
        self.slider.setValue(round(self.canvas.zoom*100))
        theme.style_widget(
            self.slider,
            "QSlider::groove:horizontal { height:3px; background:@border; border-radius:1px; }"
            "QSlider::sub-page:horizontal { background:@accent; border-radius:1px; }"
            "QSlider::handle:horizontal { width:12px; margin:-5px 0; background:@sheet;"
            " border:1px solid @accent; border-radius:6px; }"
        )
        controls.addWidget(self.slider, 1)
        self.zoom_label = row_label(f"{self.slider.value()}%", muted=True, size=13)
        self.zoom_label.setFixedWidth(48)
        controls.addWidget(self.zoom_label)
        layout.addLayout(controls)
        layout.addWidget(row_label("100% 为铺满窗口的最小尺寸，拖动不会露出空白", muted=True, size=12))
        actions = QHBoxLayout()
        actions.addWidget(ui.button("一键铺满", lambda: self.canvas.set_transform(1., .5, .5)))
        actions.addWidget(ui.button("居中", lambda: self.canvas.set_transform(self.canvas.zoom, .5, .5)))
        actions.addStretch()
        actions.addWidget(ui.button("取消", self.dialog.reject, "settingsGhost"))
        actions.addWidget(ui.button("应用", self.dialog.accept, "settingsPrimary"))
        layout.addLayout(actions)
        self.slider.valueChanged.connect(lambda value: self.canvas.set_zoom(value/100))
        self.canvas.changed.connect(self._changed)
        # The wallpaper editor follows the same palette as the settings page.
        from codepulse.desktop.settings.desktop_settings_style import finish_surface
        finish_surface(self.dialog, sheet=True)
        self.dialog.set_responsive_size(860, 640, scale_ui_px=False, min_floor_w=340, min_floor_h=280)

    def _changed(self, zoom, focus_x, focus_y):
        self.slider.blockSignals(True)
        self.slider.setValue(round(zoom*100))
        self.slider.blockSignals(False)
        self.zoom_label.setText(f"{zoom*100:.0f}%")

    def exec(self):
        return self.dialog.exec()

    def result_transform(self):
        return self.canvas.zoom, self.canvas.focus_x, self.canvas.focus_y


class SettingsPage(FloatingSettingsWindow):
    """Floating shell retaining the existing accept/reject settings contract."""

    def accept(self):
        self.done(QDialog.DialogCode.Accepted)

    def done(self, result):
        flush = getattr(self, "flush_pending_edits", None)
        if flush is not None and flush() is False:
            return
        if result == QDialog.DialogCode.Accepted:
            commit = getattr(self, "commit_preferences", None)
            if commit is not None and not commit():
                return
        super().done(result)

class SettingsDialog:
    """Build the category navigation and the existing settings controls."""

    def __init__(self, window):
        self.app_window = window
        self._collect = None
        self._models_page = None
        self._background_selection = window.background_image_path
        self._background_fit = window.background_fit
        self._background_position = window.background_position
        self._background_zoom = window.background_zoom
        self._background_focus_x = window.background_focus_x
        self._background_focus_y = window.background_focus_y
        self._appearance = replace(window.preferences)
        self._baseline = replace(window.preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        self._appearance_controls = {}
        self._synced_appearance = None
        self._preview_flush = None
        self._theme_choices = []
        self._theme_preview_update = lambda: None
        self._background_preview_update = lambda: None

    def _stop_preview(self):
        """设置页收尾：摘掉回调，免得页面已经关掉还被引用着。"""
        self._preview_flush = None

    def reset_for_reopen(self):
        """Refresh baselines when a cached settings window is shown again.

        设置项即改即存，基线只在每次打开时对齐一次；缓存复用旧窗口时若不
        重置，上一轮已保存的值会被当成"草稿改动"，主题/壁纸预览也会带着
        上一次的初始背景比较。
        """
        window = self.app_window
        self._background_selection = window.background_image_path
        self._background_fit = window.background_fit
        self._background_position = window.background_position
        self._background_zoom = window.background_zoom
        self._background_focus_x = window.background_focus_x
        self._background_focus_y = window.background_focus_y
        self._appearance = replace(window.preferences)
        self._baseline = replace(window.preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        self._synced_appearance = None
        self._preview_flush = None
        self._models_page = None

    def build(self):
        from codepulse.desktop.settings.desktop_settings_web import (
            build_web_settings,
            web_settings_available,
        )
        if web_settings_available():
            return build_web_settings(self)
        from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout
        dialog = QDialog(self.window)
        dialog.setWindowTitle("偏好设置")
        dialog.resize(460, 180)
        layout = QVBoxLayout(dialog)
        cfg_path = self.window._model_config_path()
        msg = QLabel(
            "桌面端设置面板需要 PySide6-WebEngine 组件。\n"
            f"请安装 PySide6-WebEngine，或直接编辑配置文件：\n{cfg_path}"
        )
        msg.setWordWrap(True)
        layout.addWidget(msg)
        close_btn = QPushButton("关闭", dialog)
        close_btn.clicked.connect(dialog.reject)
        layout.addWidget(close_btn)
        return dialog

    def appearance_changed_fields(self):
        return {name for name in APPEARANCE_FIELDS
                if getattr(self._appearance, name) != getattr(self._baseline, name)}

    def sync_saved_appearance(self, preferences):
        """Follow newer commits in controls that the user has not edited."""
        dirty = self.appearance_changed_fields()
        for name in APPEARANCE_FIELDS:
            value = getattr(preferences, name)
            # The save baseline is always the latest commit. An edited draft
            # remains visible, but choosing a previous value afterwards is a
            # new edit when another window has committed a different value.
            setattr(self._baseline, name, value)
            if name in dirty:
                continue
            setattr(self._appearance, name, value)
            control = self._appearance_controls.get(name)
            if control is not None:
                with QSignalBlocker(control):
                    if name == "theme":
                        control.setCurrentIndex(control.findData(value))
                    elif name == "chat_font_family":
                        control.setCurrentText(value)
                    else:
                        control.setValue(value)
            if name == "theme":
                for choice in self._theme_choices:
                    choice.setChecked(choice.value == value)
        sync_note = getattr(self, "_sync_theme_note", None)
        if callable(sync_note):
            sync_note()
        web_bridge = getattr(self, "_web_bridge", None)
        if web_bridge is not None:
            web_bridge.push_external_appearance(preferences)
        self._synced_appearance = replace(preferences)

    def result_changed_fields(self):
        result = self.result()
        return {name for name in PREFERENCE_FIELDS
                if getattr(result, name) != getattr(self._baseline, name)} if result else set()

    def background_changed(self):
        return self._background_selection != self._initial_background

    def background_layout_changed(self):
        return self.result_background_layout() != self._initial_background_layout

    def result(self) -> Preferences | None:
        """The edited preferences; called only after the dialog was accepted."""
        return self._collect() if self._collect is not None else None

    def result_providers(self):
        """「模型」页里的草稿 provider 列表；没有这一页时返回 None。"""
        page = self._models_page
        return page.providers() if page is not None else None

    def providers_changed(self) -> bool:
        """模型配置有没有被改动过——决定保存后要不要重载配置、重建模型下拉。"""
        page = self._models_page
        return bool(page is not None and page.providers_changed())

    def result_background(self) -> str:
        return self._background_selection

    def result_background_layout(self) -> tuple[str, str, float, float, float]:
        return (self._background_fit, self._background_position, self._background_zoom,
                self._background_focus_x, self._background_focus_y)

    def mark_committed(self, preferences) -> None:
        """一次成功落盘后推进基线：下一次比较只看新的改动。

        设置项即改即存，没有「确定」这个统一收集点；不推进基线的话，每次
        改动都会被判成"整份草稿都变了"，既多写盘也多触发一次整窗重排。
        """
        self._baseline = replace(preferences)
        self._initial_background = self._background_selection
        self._initial_background_layout = self.result_background_layout()
        page = self._models_page
        saved = getattr(page, "mark_saved", None)
        if callable(saved):
            saved()

def _check_style() -> str:
    # 这里只产出"浅色档模板"，套用与登记交给 theme.style_widget()。
    #
    # 指示器必须显式画：只给 `QCheckBox` 上色时，Qt 在样式表接管后不再画那个
    # 方框，只剩一个光秃秃的"✓"（未勾选时干脆什么都没有），在白面板上根本
    # 认不出是复选框。
    return (
        f"QCheckBox {{ color: {typography.LIGHT_INK}; font-size:14px; background: transparent; spacing: 7px; }}"
        "QCheckBox::indicator { width: 15px; height: 15px; border: 1px solid #c3cbd6;"
        " border-radius: 3px; background: #ffffff; }"
        "QCheckBox::indicator:hover { border-color: @border_strong; }"
        "QCheckBox::indicator:checked { background: @checked; border-color: @checked;"
        f' image: url("{_ASSETS}/field-check.svg"); }}'
        "QCheckBox::indicator:checked:hover { background: @checked; border-color: @checked; }"
        "QCheckBox::indicator:disabled { background: #f1f3f6; border-color: #e1e5ea; }"
    )


# ── 实体表单的浅色模板，由设置配色统一转换 ────────────────────
#
# 输入类控件原来那套"白玻璃"（半透明白底 + 白描边）压在白卡上等于隐形，只剩一行字。
# 这里统一成实体白面 + 可见的浅灰描边，四个控件（下拉 / 微调 / 单行 / 数值）共用
# 同一个 `light_field_sheet()`——免得各写一份、各自漂移。
# 玻璃档（默认）留给主窗口里那些压在壁纸上的控件。
LIGHT_FIELD_FILL = "#ffffff"
LIGHT_FIELD_HOVER_BG = "#f7f7f7"
LIGHT_FIELD_INK = typography.LIGHT_INK
LIGHT_FIELD_BORDER = "#dcdcdc"
LIGHT_FIELD_BORDER_HOVER = "@border_strong"
LIGHT_FIELD_BORDER_FOCUS = "@border"
# 箭头复用滚动条那对三角（同一套视觉语言）。样式表里一写 `::drop-down`，
# Qt 就不再画默认箭头了，必须自己给 `::down-arrow` 指图，否则白面板上的
# 下拉/微调框看起来就是个纯文本框。
_ASSETS = ASSETS.as_posix()


def light_field_sheet(selector: str, *, radius: int = 6, padding: str = "4px 10px",
                      extra: str = "") -> str:
    """Canonical field template, recolored by the settings surface palette."""
    return (
        f"{selector} {{ background: {LIGHT_FIELD_FILL}; border: 1px solid {LIGHT_FIELD_BORDER};"
        f" border-radius: {radius}px; padding: {padding}; color: {LIGHT_FIELD_INK};"
        " font-size:14px; min-height: 22px; }"
        f"{selector}:hover {{ border-color: {LIGHT_FIELD_BORDER_HOVER};"
        f" background: {LIGHT_FIELD_HOVER_BG}; }}"
        f"{selector}:focus {{ border-color: {LIGHT_FIELD_BORDER_FOCUS}; }}"
        f"{extra}"
    )


# 下拉弹出列表的样式。**必须单独写**：`QComboBox` 那一条只作用于闭合态，
# 弹层是独立顶层窗口（QComboBoxPrivateContainer），不写这一条就整块保持 Qt 默认的
# 浅色底，而字色又继承了深档 —— 深色面板上一拉就是白底浅字，几乎读不出来。
# 容器自己的那圈边（弹层四周 4px）打不中任何选择器，由
# `desktop_settings_style.style_combo_popups()` 单独贴。
_COMBO_POPUP = (
    "QComboBox QAbstractItemView {{ background: {fill}; color: {ink}; border: none;"
    " outline: none; padding: 4px; selection-background-color: {selected};"
    " selection-color: {ink}; }}"
    "QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 3px 8px; border: none; }}"
    "QComboBox QAbstractItemView::item:hover {{ background: {hover}; }}"
)


def _combo_style(light: bool = False) -> str:
    if light:
        return light_field_sheet(
            "QComboBox",
            extra=(
                "QComboBox::drop-down { subcontrol-origin: padding; subcontrol-position: center right;"
                " border: none; background: transparent; width: 24px; }"
                f'QComboBox::down-arrow {{ image: url("{_ASSETS}/scroll-down.svg");'
                " width: 9px; height: 7px; }"
            ),
        ) + _COMBO_POPUP.format(
            fill=LIGHT_FIELD_FILL, ink=LIGHT_FIELD_INK, selected="@selected", hover="@hover"
        )
    return (
        "QComboBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        f" border-radius: 9px; padding: 4px 10px; color: {typography.LIGHT_INK}; font-size:14px; min-height: 22px; }}"
        "QComboBox:hover { background: rgba(255,255,255,175); }"
        "QComboBox::drop-down { border: none; background: transparent; width: 22px; }"
    ) + _COMBO_POPUP.format(
        fill="@sheet", ink="@ink", selected="@selected", hover="@hover"
    )


def _spin_style(light: bool = False) -> str:
    if light:
        return light_field_sheet(
            "QSpinBox", padding="4px 8px",
            extra=(
                "QSpinBox::up-button, QSpinBox::down-button { width: 20px; border: none;"
                " background: transparent; }"
                "QSpinBox::up-button { subcontrol-origin: border; subcontrol-position: top right; }"
                "QSpinBox::down-button { subcontrol-origin: border; subcontrol-position: bottom right; }"
                f'QSpinBox::up-arrow {{ image: url("{_ASSETS}/scroll-up.svg"); width: 8px; height: 6px; }}'
                f'QSpinBox::down-arrow {{ image: url("{_ASSETS}/scroll-down.svg"); width: 8px; height: 6px; }}'
            ),
        )
    return (
        "QSpinBox { background: rgba(255,255,255,130); border: 1px solid rgba(255,255,255,185);"
        f" border-radius: 9px; padding: 4px 8px; color: {typography.LIGHT_INK}; font-size:14px; min-height: 22px; }}"
        "QSpinBox::up-button, QSpinBox::down-button { width: 18px; border: none; background: transparent; }"
    )


def resolve_window_info(cfg) -> ContextWindowInfo:
    """The window the agent actually uses together with its resolution source."""
    return resolve_context_window_info(
        getattr(cfg, "context_window", None),
        getattr(cfg, "model", ""),
        getattr(cfg, "protocol", ""),
    )


def resolve_window_tokens(cfg) -> int:
    """The window the agent actually uses, from the provider configuration."""
    return int(resolve_window_info(cfg).tokens)


def preferences_path(project: Path) -> Path:
    return Path(project) / ".codepulse" / "settings.yaml"


def load_window_preferences(project: Path, provider_count: int, default_permission: str = "default", *,
                            settings=None, persist: bool = True) -> Preferences:
    source = preferences_path(project)
    # Permission mode is user-level intent. A repository-controlled
    # `settings.yaml` must never seed (or override) the application profile.
    preferences = load_preferences(source, provider_count, default_permission_mode=default_permission,
                                   allow_permission_mode=False)
    if settings is None:
        return preferences
    # 只有**真的存在一份项目设置文件**时才允许把它迁移成应用级偏好。
    # 项目里没有 settings.yaml 时 `load_preferences` 返回的是一整套默认值——那不是
    # 用户意图，拿它去填应用级存储会把用户真正的偏好（主题 / 权限 / 工具开关）整份
    # 抹成默认。这个坑真实发生过：一个没有 settings.yaml 的临时项目把用户的深色主题
    # 冲成了「跟随系统」，权限从「完全访问」掉回「请求批准」。
    return _apply_stored_preferences(preferences, settings, provider_count,
                                     persist=persist, seed=source.exists())


def save_window_preferences(project: Path, preferences: Preferences, *, settings=None,
                            appearance: bool = True, changed_fields=None) -> None:
    """Commit user intent while preserving newer values outside that intent.

    ``changed_fields`` names exactly the controls the user changed. Other fields
    come from the latest application profile, including in the compatibility
    YAML file. Omitting it preserves the original complete-save API. Runtime
    saves additionally exclude appearance fields even when explicitly listed.
    """
    from codepulse.preferences import APPEARANCE_FIELDS

    fields = PREFERENCE_FIELDS
    if changed_fields is not None:
        selected = set(changed_fields)
        unknown = selected.difference(PREFERENCE_FIELDS)
        if unknown:
            raise ValueError(f"未知偏好字段：{', '.join(sorted(unknown))}")
        fields = tuple(name for name in PREFERENCE_FIELDS if name in selected)
    if not appearance:
        fields = tuple(name for name in fields if name not in APPEARANCE_FIELDS)
    if settings is not None and "enabled_tools" in fields:
        _tool_markers = (
            "network_tools_version", "automation_tools_version", "document_tools_version",
            "reliability_tools_version", "ui_tools_version", "terminal_tools_version",
            "git_tools_version",
        )
        missing_markers = tuple(
            m for m in _tool_markers
            if m not in fields and not settings.contains(_preference_key(m))
        )
        if missing_markers:
            fields = (*fields, *missing_markers)

    target = preferences_path(project)
    if changed_fields is not None or (settings is not None and not appearance):
        # A stale window can have an older provider index too. Determine the
        # validation bound from both snapshots, so a font-only save cannot
        # inadvertently clamp the newer committed model back to index zero.
        provider_count = max(1, preferences.provider_index + 1)
        if settings is not None:
            settings.sync()
            index = _normalise_stored(settings.value("preferences/provider_index", 0), 0)
            provider_count = max(provider_count, index + 1)
        # 已有应用级主题时，_apply_stored_preferences 只使用应用档案和默认值。
        # 切色时跳过这次 YAML 解析，仍在下方保留原始字节以便失败时回滚。
        theme_in_profile = (
            fields == ("theme",) and settings is not None and committed_theme(settings) is not None
        )
        committed = preferences
        if changed_fields is not None and not theme_in_profile and target.exists():
            # No provider catalogue is available here. Keep the saved index even
            # when the incoming snapshot has an older, smaller provider list.
            committed = load_preferences(target, max(provider_count, 2**31), allow_permission_mode=False)
        if settings is not None:
            committed = _apply_stored_preferences(
                committed, settings, provider_count, persist=False, seed=False)
            if not settings.contains(_preference_key("permission_mode")):
                # The app profile has never stored a mode. Keep the caller's
                # current choice instead of letting the project file (now
                # ignored) or bare defaults reset it.
                committed = replace(committed, permission_mode=preferences.permission_mode)
        else:
            committed = replace(committed, permission_mode=preferences.permission_mode)
        merged_fields = (PREFERENCE_FIELDS if changed_fields is not None
                         else APPEARANCE_FIELDS)
        preferences = replace(preferences, **{
            name: getattr(committed, name) for name in merged_fields if name not in fields
        })

    if settings is None:
        save_preferences(target, preferences, include_permission_mode=False)
        return
    previous = target.read_bytes() if target.exists() else None
    # 权限模式是用户级意图，归应用档案；项目里的 settings.yaml 受仓库控制，写进去
    # 等于让仓库有机会携带（进而在别的机器上影响）用户的安全设置。读取侧早已忽略
    # 它（见 load_window_preferences 的 allow_permission_mode=False），写入侧也一
    # 并不写，否则文件和读取语义会各说各话。TUI 的保存路径本来就是这么做的。
    save_preferences(target, preferences, include_permission_mode=False)
    try:
        if fields:
            _store_preferences(settings, preferences, fields=fields)
    except OSError:
        # Do not leave a project file claiming that an application commit which
        # failed actually succeeded. Restore the exact previous YAML bytes.
        if previous is None:
            target.unlink(missing_ok=True)
        else:
            temporary = target.with_suffix(target.suffix + ".rollback.tmp")
            temporary.write_bytes(previous)
            temporary.replace(target)
        raise


def _preference_key(name: str) -> str:
    return "preferences/" + name


# 主题提交键与 `committed_theme` 的唯一实现在 `desktop_theme_prefs`（启动路径
# 要在导入本模块之前读到已提交的主题），文件头只再导出，键名与语义不分叉。


def _sync_settings(settings) -> None:
    """QSettings.sync() has no success result; check status after flushing."""
    from PySide6.QtCore import QSettings

    settings.sync()
    status = settings.status()
    if status != QSettings.Status.NoError:
        reason = getattr(status, "name", str(status))
        raise OSError(f"无法保存应用设置（{reason}）")


def _settings_for_write(settings):
    """Retry a real QSettings backend without its sticky historical status.

    Qt retains the first error on a QSettings instance even after the backend
    becomes writable again. A fresh writer distinguishes a new I/O failure
    from that old error. Keep injected wrappers intact so their own storage
    contracts and error reporting continue to apply.
    """
    from PySide6.QtCore import QSettings

    if type(settings) is not QSettings or settings.status() == QSettings.Status.NoError:
        return settings
    writer = QSettings(settings.fileName(), settings.format())
    writer.setAtomicSyncRequired(settings.isAtomicSyncRequired())
    writer.setFallbacksEnabled(settings.fallbacksEnabled())
    return writer


def _store_preferences(settings, preferences: Preferences, *, fields=PREFERENCE_FIELDS,
                       source="preferences-save") -> None:
    """Commit only the requested keys; restore those keys on a failed sync."""
    original = settings
    settings = _settings_for_write(settings)
    settings.sync()
    previous = {
        _preference_key(name): (settings.contains(_preference_key(name)),
                                settings.value(_preference_key(name), None))
        for name in fields
    }
    from codepulse.desktop.settings.desktop_appearance_audit import record_appearance_event
    from codepulse.preferences import APPEARANCE_FIELDS
    appearance = {name: getattr(preferences, name) for name in fields if name in APPEARANCE_FIELDS}
    before = {name: previous[_preference_key(name)][1] for name in appearance}
    if "theme" in fields:
        previous[THEME_COMMIT_KEY] = (
            settings.contains(THEME_COMMIT_KEY), settings.value(THEME_COMMIT_KEY, None)
        )
    font_version_key = _preference_key("font_family_version")
    if "chat_font_family" in fields:
        previous[font_version_key] = (settings.contains(font_version_key), settings.value(font_version_key, None))
    for name in fields:
        raw_value = getattr(preferences, name)
        if isinstance(raw_value, dict):
            import json

            raw_value = json.dumps(raw_value, ensure_ascii=False, sort_keys=True)
        settings.setValue(_preference_key(name), raw_value)
    if "theme" in fields:
        settings.setValue(THEME_COMMIT_KEY, preferences.theme)
    if "chat_font_family" in fields:
        settings.setValue(font_version_key, 5)
    try:
        _sync_settings(settings)
    except OSError as exc:
        for key, (present, raw) in previous.items():
            if present:
                settings.setValue(key, raw)
            else:
                settings.remove(key)
        # QSettings.status() retains the first error. A second sync flushes the
        # restored values; that sticky status is not a new rollback failure.
        settings.sync()
        if appearance:
            record_appearance_event(settings, "preferences-save-failed", source=source,
                                    before=before, requested=appearance, error=str(exc))
        raise
    else:
        if appearance:
            record_appearance_event(settings, "preferences-saved", source=source,
                                    before=before, after=appearance)
    finally:
        if settings is not original:
            # Import values written (or rolled back) through the fresh backend.
            # The original status deliberately stays sticky; future writes
            # will use another fresh writer rather than misreporting success.
            original.sync()


def _normalise_stored(raw, current):
    """QSettings 往返会把 bool / int 变成字符串、把单元素列表变成标量，这里还原。"""
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        value = str(raw).strip().lower()
        if value in {"1", "true", "yes"}:
            return True
        if value in {"0", "false", "no"}:
            return False
        return current
    if isinstance(current, int):
        if isinstance(raw, bool):
            return current
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            return current
    if isinstance(current, dict):
        if isinstance(raw, dict):
            return dict(raw)
        if isinstance(raw, str):
            import json

            try:
                parsed = json.loads(raw)
            except ValueError:
                return dict(current)
            if isinstance(parsed, dict):
                return parsed
        return dict(current)
    if isinstance(current, tuple):
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return list(raw)
        return current
    return raw


def _stored_value_matches(raw, value) -> bool:
    """Compare semantic INI values without rewriting valid stringified numbers."""
    if isinstance(value, bool):
        if isinstance(raw, bool):
            return raw == value
        word = str(raw).strip().lower()
        return word in ({"1", "true", "yes"} if value else {"0", "false", "no"})
    if isinstance(value, int):
        if isinstance(raw, bool):
            return False
        try:
            return int(raw) == value
        except (TypeError, ValueError, OverflowError):
            return False
    if isinstance(value, dict):
        return _normalise_stored(raw, value) == value
    if isinstance(value, tuple):
        if isinstance(raw, str):
            raw = [raw]
        return isinstance(raw, (tuple, list)) and tuple(raw) == value
    return raw == value


def _apply_stored_preferences(preferences: Preferences, settings, provider_count: int,
                              *, persist: bool = True, seed: bool = True) -> Preferences:
    """偏好跟着应用走，不跟着项目 / 会话走。

    桌面端把 ``Preferences`` 存在 QSettings（应用级）里，和壁纸、窗口几何同级。
    项目目录里的 `.codepulse/settings.yaml` 仍然写（兼容 TUI 与旧文件），但**读的时候
    应用级优先**——否则新建或切换到别的会话时，模型 / 权限 / 工具开关 / 主题会跟着
    那个项目的文件一起变，而用户只是换了个会话。

    第一次（还没存过）时把当前项目里的偏好迁移过来，之后保持一致。``seed=False``
    表示"当前项目根本没有设置文件，手上这份是默认值"——那就**不要**写进应用级存储。
    """
    from codepulse.preferences import APPEARANCE_FIELDS

    # Import changes made by another window / process before consulting the
    # profile. Reading remains usable on a read-only settings backend.
    settings.sync()
    present = {}
    for name in PREFERENCE_FIELDS:
        key = _preference_key(name)
        if settings.contains(key):
            present[name] = settings.value(key, None)
        elif name in APPEARANCE_FIELDS and settings.contains("appearance/" + name):
            # Upgrade the earlier appearance-only profile without letting the
            # current project's old theme overwrite it.
            present[name] = settings.value("appearance/" + name, None)
    # The explicit commit is authoritative even when a legacy instance has
    # subsequently written a different value to the old key.
    if settings.contains(THEME_COMMIT_KEY):
        present["theme"] = committed_theme(settings)
    base = Preferences() if present else preferences
    if present and present.get("theme") is None:
        # A model / permission save can predate the first theme migration.
        # Those runtime keys do not establish an appearance profile. Preserve
        # the saved project appearance once, rather than seeding system / 40%.
        base = replace(base, **{
            name: getattr(preferences, name) for name in APPEARANCE_FIELDS
        })
    values = {}
    for name in PREFERENCE_FIELDS:
        current = getattr(base, name)
        raw = present.get(name, current)
        normalised = _normalise_stored(raw, current)
        # Validate each field separately: one malformed numeric field must not
        # reset a valid dark theme or any of the other committed settings.
        # `network_tools_version` 是工具迁移（补 web_search / get_weather）的记账本，
        # "只迁一次"全靠它。按字段构造映射时必须带上存储里的版本号，否则每次加载
        # 都满足 `version < N` 的条件，把用户明确关掉的工具反复加回来。
        candidate = preferences_from_mapping(
            {"version": settings.value(_preference_key("font_family_version"), 3), "network_tools_version":
                settings.value(_preference_key("network_tools_version"), 0),
             "automation_tools_version": settings.value(_preference_key("automation_tools_version"), 0),
             "document_tools_version": settings.value(_preference_key("document_tools_version"), 0),
             "reliability_tools_version": settings.value(_preference_key("reliability_tools_version"), 0),
             "ui_tools_version": settings.value(_preference_key("ui_tools_version"), 0),
             "terminal_tools_version": settings.value(_preference_key("terminal_tools_version"), 0),
             "git_tools_version": settings.value(_preference_key("git_tools_version"), 0),
             name: normalised}, provider_count, fallback=base)
        values[name] = getattr(candidate, name)
    from codepulse.runtime_policy import AUTO_EXPAND_ARTIFACTS, MAX_AGENT_ITERATIONS
    applied = replace(preferences, **values, max_iterations=MAX_AGENT_ITERATIONS,
                      auto_expand_artifacts=AUTO_EXPAND_ARTIFACTS)
    migrated_quota = False
    if "provider_quota_enabled" not in present:
        from codepulse.quota_feature import has_legacy_quota_data
        if has_legacy_quota_data():
            migrated_quota = True
            applied = replace(applied, provider_quota_enabled=True)
    migration_fields = tuple(
        name for name in PREFERENCE_FIELDS if
        not settings.contains(_preference_key(name)) or
        not _stored_value_matches(settings.value(_preference_key(name), None), values[name]) or
        (name == "provider_quota_enabled" and migrated_quota)
    )
    # `present` 为空 = 应用级存储从没被配置过。这种情况下**只有**手上这份偏好确实来自
    # 一份项目设置文件（`seed`）才允许把它写进去当初始值；否则那就是一整套默认值，
    # 写进去等于把用户真正的偏好抹掉。若仅有老版本额度数据迁移，也只落盘该单字段。
    persist_fields = (
        migration_fields
        if (present or seed)
        else (("provider_quota_enabled",) if migrated_quota else ())
    )
    if persist and persist_fields:
        try:
            # Repair only missing / invalid fields. Do not rewrite a valid
            # theme when normalising an unrelated setting from an old reader.
            _store_preferences(settings, applied, fields=persist_fields,
                               source="preferences-migration")
        except OSError:
            import logging

            logging.getLogger(__name__).warning(
                "应用设置只读，保留已读取的主题与偏好，未能保存规范化配置", exc_info=True)
    return applied
