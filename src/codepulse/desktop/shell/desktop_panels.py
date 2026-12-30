"""Desktop context meter and settings.

The glass widget kit lives in :mod:`codepulse.desktop.desktop_glass`, so the settings dialog
imports it lazily — desktop_glass builds these components, and a module-level
import would be circular.
"""
from __future__ import annotations

import math
import sys
import threading
import weakref
from pathlib import Path

from codepulse.token_display import compact_count as tokens_text

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer, Signal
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
    QDialog as QDialog,
    QFileDialog as QFileDialog,
    QWidget,
)

from codepulse.compact.budget import (
    ContextPressure,
    compaction_threshold,
    evaluate_context_pressure,
)
from codepulse.desktop.desktop_tools import BUILTIN_TOOLS as BUILTIN_TOOLS, tool_label as tool_label
from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme import desktop_typography as typography
from codepulse.desktop.theme.desktop_theme_prefs import (  # noqa: F401
    THEME_COMMIT_KEY as THEME_COMMIT_KEY,
    committed_theme as committed_theme,
)
from codepulse.desktop.theme.desktop_typography import text_font
from codepulse.llm.validator import (
    ContextWindowInfo,
    DEFAULT_CONTEXT_WINDOW,
    resolve_context_window_info,
)
from codepulse.preferences import (
    Preferences,
    load_preferences,
    save_preferences as save_preferences,
)

# Keep existing import paths for callers of the original module.
from codepulse.desktop.shell.panel_controls import (  # noqa: F401
    _CountPill, PERMISSION_TITLES, row_label, _SegmentedBar, _Swatch, _ui, window_source_label,
    _WINDOW_SOURCES,
)
from codepulse.desktop.shell.context_budget import (  # noqa: F401
    _allocate_largest_remainder, _compute_overhead_from_snapshot, _context_breakdown,
    _context_breakdown_grouped, _default_tool_definition_map,
    _effective_history, _effective_unit_breakdown, _estimate_overhead_parts,
    _extra_tool_definitions, _has_prompt_context_source, _history_tool_names, _json_tools_tokens,
    _LRU_MISS, _lru_window_cache_get, _lru_window_cache_put, _merge_default_tool_definitions,
    _overhead_snapshot, _REAL_DEFAULT_TOOL_DEF_MAP, _REAL_ESTIMATE_OVERHEAD_PARTS,
    _resolve_tool_definitions, _select_effective_tools, _step_cache_numbers, _utf8_tokens,
)
from codepulse.desktop.shell.context_popup import (  # noqa: F401
    ContextPopup,
)
from codepulse.desktop.shell.settings_dialog import (  # noqa: F401
    SettingsDialog, SettingsPage, WallpaperEditor,
)
from codepulse.desktop.shell.settings_styles import (  # noqa: F401
    _ASSETS, _check_style, _COMBO_POPUP, _combo_style, LIGHT_FIELD_BORDER, LIGHT_FIELD_BORDER_FOCUS,
    LIGHT_FIELD_BORDER_HOVER, LIGHT_FIELD_FILL, LIGHT_FIELD_HOVER_BG, LIGHT_FIELD_INK,
    light_field_sheet, _spin_style,
)
from codepulse.desktop.shell.window_preferences import (  # noqa: F401
    _apply_stored_preferences, _normalise_stored, _preference_key, preferences_path,
    save_window_preferences, _settings_for_write, _store_preferences, _stored_value_matches,
    _sync_settings,
)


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


def __getattr__(name):
    if name == "_DEFAULT_TOOL_DEF_MAP":
        from codepulse.desktop.shell import context_budget
        return context_budget._DEFAULT_TOOL_DEF_MAP
    raise AttributeError(name)
