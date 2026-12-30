"""Populate usage charts and tables from the current summary."""
from __future__ import annotations

import math

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontMetricsF
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from codepulse.desktop.theme import desktop_theme as theme
from codepulse.desktop.theme.desktop_typography import ui_px
from codepulse.desktop.theme.desktop_ui import ui_font
from codepulse.usage_stats import format_cost_usd, format_tokens_compact, format_tokens_exact, UsageSummary

from codepulse.desktop.shell.usage_surface import _green_accent, _red_accent, _series_color
from codepulse.desktop.shell.usage_metrics import _ColorDot, _ElidedLabel, _ExternalLinkIconButton
from codepulse.desktop.shell.usage_projects import _ProjectRowCard, _TableRowWidget


def render_summary(page) -> None:
    ds = page._dataset
    if ds is None:
        return
    key, summary = page._summarize_cached(ds)
    page._summary = summary
    page._summary_key = key

    if ds.active_days_total > 0:
        page.subtitle.setText(f"已记录 {ds.active_days_total} 活跃天（始于 {ds.first_day}）")
    elif ds.events:
        page.subtitle.setText("已记录请求，暂无产生 Token 用量的活跃天")
    else:
        page.subtitle.setText("暂无本地用量记录，发起对话后将自动统计")
    page.subtitle.setToolTip(
        f"累计用量中有 {summary.undated_tokens:,} 个历史 Token 缺少明细，未计入分日统计和费用估算。"
        if summary.undated_tokens else "有实际 Token 用量的日期计为活跃天。"
    )

    # ── 1. Top 3 KPI Sparkline Cards ──────────────────────────────
    g_hex = _green_accent().name()
    r_hex = _red_accent().name()
    ink_hex = theme.token_color("ink").name()
    muted_hex = theme.token_color("muted").name()
    faint_hex = theme.token_color("faint").name()

    # Card 1: Requests
    page.kpi_requests.value_label.setText(format_tokens_compact(summary.requests))
    page.kpi_requests.value_label.setToolTip(f"{summary.requests:,} 次请求")
    page.kpi_requests.line1_label.setText(
        f'<span style="color:{g_hex}">● {summary.success_requests:,} 成功</span>'
        f'&nbsp;&nbsp;<span style="color:{r_hex}">● {summary.error_requests:,} 错误</span>'
        f'&nbsp;&nbsp;<span style="color:{muted_hex}">● {summary.sessions:,} 会话</span>'
    )
    ok_rate = (summary.success_requests / summary.requests * 100.0) if summary.requests > 0 else 100.0
    avg_s = f"{summary.avg_elapsed_ms / 1000.0:.1f}s" if summary.avg_elapsed_ms > 0 else "—"
    page.kpi_requests.line2_label.setText(
        f'<span style="color:{faint_hex}">成功率 {ok_rate:.1f}% · 均耗时 {avg_s}</span>'
    )
    page.kpi_requests.sparkline.set_series(
        [(r.day, float(r.requests), f"{r.requests:,} 次请求") for r in summary.trend_days]
    )

    # Card 2: Total Tokens
    page.kpi_tokens.value_label.setText(format_tokens_compact(summary.total_tokens))
    page.kpi_tokens.value_label.setToolTip(f"{format_tokens_exact(summary.total_tokens)} tokens")
    total_in_all = summary.input_tokens + summary.cached_tokens
    page.kpi_tokens.line1_label.setText(
        f'<span style="color:{muted_hex}">{format_tokens_compact(total_in_all)} 输入 / '
        f'{format_tokens_compact(summary.output_tokens)} 输出</span>'
    )
    hit_pct = summary.cache_hit_rate * 100.0
    page.kpi_tokens.line2_label.setText(
        f'<span style="color:{faint_hex}">缓存命中 </span>'
        f'<span style="color:{ink_hex}; font-weight:500;">{hit_pct:.1f}%</span>'
        f'<span style="color:{faint_hex}"> ({format_tokens_compact(summary.cached_tokens)})</span>'
    )
    page.kpi_tokens.sparkline.set_series(
        [(r.day, float(r.total_tokens), f"{format_tokens_compact(r.total_tokens)} tokens") for r in summary.trend_days]
    )

    # Card 3: Estimated Cost
    cost_txt = format_cost_usd(summary.total_cost_usd if summary.priced_requests > 0 else None)
    page.kpi_cost.value_label.setText(cost_txt)
    page.kpi_cost.value_label.setToolTip("按公开 API 单价估算")
    avg_cost = (summary.total_cost_usd / summary.priced_requests) if summary.priced_requests > 0 else None
    page.kpi_cost.line1_label.setText(
        f'<span style="color:{muted_hex}">单次均价 {format_cost_usd(avg_cost)}</span>'
    )
    page.kpi_cost.line2_label.setText(
        f'<span style="color:{faint_hex}">已定价 {summary.priced_requests:,} / {summary.requests:,} 次请求</span>'
    )
    page.kpi_cost.sparkline.set_series(
        [(r.day, float(r.cost_usd), format_cost_usd(r.cost_usd if r.cost_usd > 0 else None)) for r in summary.trend_days]
    )

    # ── 2. Blue 29x6 Heatmap ──────────────────────────────────────
    page.heatmap.set_data(summary.heatmap_dates, summary.heatmap_grid, metric=page._heatmap_metric)

    # ── 3. Model Health Timeline ──────────────────────────────────
    page.health_rate_label.setText(f"{int(round(ok_rate))}% 成功")
    page.health_timeline.set_rows(summary.model_health)

    # ── 4. Dual Donut Distributions ───────────────────────────────
    page._render_donuts(summary)

    # ── 5. Project Usage Statistics ───────────────────────────────
    page._render_projects(summary)

    # ── 6. Model Performance Table ────────────────────────────────
    page._render_model_table(summary)


def populate_legend(
    page,
    layout: QVBoxLayout,
    parent_card: QWidget,
    rows: list[tuple[QColor, str, str, str]],
) -> None:
    page._clear_layout(layout)
    if not rows:
        empty = QLabel("暂无分布数据", objectName="usageFaint")
        layout.addWidget(empty)
        empty.show()
        return
    val_fm = QFontMetricsF(ui_font(12.5, 400))
    pct_fm = QFontMetricsF(ui_font(11.5, 400))
    val_w = max(
        ui_px(40),
        max((math.ceil(val_fm.horizontalAdvance(v)) for _, _, v, _ in rows), default=0) + ui_px(6),
    )
    pct_w = max(
        ui_px(32),
        max((math.ceil(pct_fm.horizontalAdvance(p)) for _, _, _, p in rows), default=0) + ui_px(4),
    )
    for col, name, val_txt, pct_txt in rows:
        item = QWidget(parent_card)
        item.setFixedHeight(ui_px(22))
        item.setToolTip(f"{name}\n{val_txt} · {pct_txt}")
        line = QHBoxLayout(item)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(ui_px(5))

        n_lbl = _ElidedLabel(name, objectName="usageCellStrong", parent=item)
        dot = _ColorDot(col, n_lbl, width=9, parent=item)
        line.addWidget(dot)
        line.addWidget(n_lbl, 1)

        v_lbl = QLabel(val_txt, objectName="usageCell")
        v_lbl.setFixedWidth(val_w)
        v_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(v_lbl)

        p_lbl = QLabel(pct_txt, objectName="usageFaint")
        p_lbl.setFixedWidth(pct_w)
        p_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        line.addWidget(p_lbl)

        layout.addWidget(item)
        item.show()


def render_donuts(page, summary: UsageSummary) -> None:
    models = summary.models
    top5 = list(models[:5])
    rest = list(models[5:])

    # Token distribution
    tok_segs: list[tuple[float, QColor, str]] = []
    tok_rows: list[tuple[QColor, str, str, str]] = []
    for idx, m in enumerate(top5):
        col = _series_color(idx)
        tok_segs.append((float(m.total_tokens), col, m.display_name))
        tok_rows.append((col, m.display_name, format_tokens_compact(m.total_tokens), f"{m.share * 100:.1f}%"))
    if rest:
        r_tok = sum(m.total_tokens for m in rest)
        r_share = (r_tok / summary.total_tokens) if summary.total_tokens > 0 else 0.0
        col = _series_color(5)
        tok_segs.append((float(r_tok), col, "其他"))
        tok_rows.append((col, "其他", format_tokens_compact(r_tok), f"{r_share * 100:.1f}%"))
    page.token_donut.set_data(tok_segs, format_tokens_compact(summary.total_tokens), "Token")
    page._populate_legend(page.token_legend, page.token_dist_card, tok_rows)

    # Cost distribution (same model colors for visual continuity!)
    cost_total = summary.total_cost_usd
    cost_segs: list[tuple[float, QColor, str]] = []
    cost_rows: list[tuple[QColor, str, str, str]] = []
    for idx, m in enumerate(top5):
        col = _series_color(idx)
        if m.cost_usd is not None and m.cost_usd > 0 and cost_total > 0:
            cost_segs.append((m.cost_usd, col, m.display_name))
            cost_rows.append((col, m.display_name, format_cost_usd(m.cost_usd), f"{m.cost_usd / cost_total * 100:.1f}%"))
        else:
            cost_rows.append((col, m.display_name, "-", "-"))
    if rest:
        r_cost = sum(m.cost_usd for m in rest if m.cost_usd is not None)
        col = _series_color(5)
        if r_cost > 0 and cost_total > 0:
            cost_segs.append((r_cost, col, "其他"))
            cost_rows.append((col, "其他", format_cost_usd(r_cost), f"{r_cost / cost_total * 100:.1f}%"))
        else:
            cost_rows.append((col, "其他", "-", "-"))
    page.cost_donut.set_data(
        cost_segs,
        format_cost_usd(cost_total if summary.priced_requests > 0 else None),
        "费用 (USD)",
    )
    page._populate_legend(page.cost_legend, page.cost_dist_card, cost_rows)


def render_projects(page, summary: UsageSummary) -> None:
    page._clear_layout(page.project_rows_layout)
    metric = page._project_metric
    projects = list(summary.projects)
    if metric == "requests":
        projects.sort(key=lambda r: (-r.requests, r.project_name))
        total_val = float(sum(p.requests for p in projects))
        center_val = format_tokens_compact(int(total_val))
        center_lbl = "请求"
    elif metric == "cost":
        projects.sort(key=lambda r: (-r.cost_usd, r.project_name))
        total_val = float(sum(p.cost_usd for p in projects))
        center_val = format_cost_usd(total_val if total_val > 0 else None)
        center_lbl = "费用"
    else:
        total_val = float(sum(p.total_tokens for p in projects))
        center_val = format_tokens_compact(int(total_val))
        center_lbl = "Token"

    segs: list[tuple[float, QColor, str]] = []
    for idx, proj in enumerate(projects[:5]):
        col = _series_color(idx)
        val = float(proj.requests if metric == "requests" else (proj.cost_usd if metric == "cost" else proj.total_tokens))
        share = (val / total_val) if total_val > 0 else 0.0
        if val > 0:
            segs.append((val, col, proj.project_name))
        card = _ProjectRowCard(proj, col, summary.heatmap_dates, metric, share, page.project_card)
        card.open_btn.clicked.connect(lambda _=False, p=proj.project_path: page._open_project_space(p))
        page.project_rows_layout.addWidget(card)
        card.show()

    if len(projects) > 5:
        rest_val = float(sum(
            (p.requests if metric == "requests" else (p.cost_usd if metric == "cost" else p.total_tokens))
            for p in projects[5:]
        ))
        if rest_val > 0:
            segs.append((rest_val, _series_color(5), "其他"))

    if not projects:
        empty = QLabel("所选范围内暂无项目空间用量", objectName="usageFaint")
        empty.setContentsMargins(0, ui_px(24), 0, ui_px(24))
        page.project_rows_layout.addWidget(empty)
        empty.show()

    page.project_donut.set_data(segs, center_val, center_lbl)

    dates = summary.heatmap_dates
    if dates:
        def _md(s: str) -> str:
            return f"{s[5:7]}/{s[8:10]}" if len(s) >= 10 else s

        page.proj_axis_left.setText(_md(dates[0]))
        page.proj_axis_mid.setText(_md(dates[len(dates) // 2]))
        page.proj_axis_right.setText(_md(dates[-1]))


def add_model_table_row(
    page,
    columns: tuple[str, ...],
    *,
    header: bool = False,
    dot_color: QColor | None = None,
    model_id: str = "",
    green_col_idx: int = -1,
    tooltip: str = "",
    show_rule: bool = True,
) -> _TableRowWidget:
    num_widths, margin_h, spacing, _ = page._table_metrics()
    rw = _TableRowWidget(page.table_inner, header=header)
    if tooltip:
        rw.setToolTip(tooltip)
    hl = QHBoxLayout(rw)
    hl.setContentsMargins(margin_h, 0, margin_h, 0)
    hl.setSpacing(spacing)
    green_hex = "#5cb874" if theme.is_dark() else "#16a34a"
    for idx, text in enumerate(columns):
        if idx == 0 and dot_color is not None:
            cell_w = QWidget(rw)
            cl = QHBoxLayout(cell_w)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setSpacing(ui_px(6))
            lbl = _ElidedLabel(text, objectName="usageCellStrong", parent=cell_w, compact=True)
            dot = _ColorDot(dot_color, lbl, width=10, parent=cell_w)
            cl.addWidget(dot)
            cl.addWidget(lbl, 0)
            if model_id:
                open_btn = _ExternalLinkIconButton(cell_w)
                open_btn.setToolTip(f"模型设置 · {model_id}")
                open_btn.clicked.connect(lambda _=False: page._open_model_settings())
                cl.addWidget(open_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            cl.addStretch(1)
            hl.addWidget(cell_w, 1)
            continue
        if header:
            role = "usageFaint"
        elif text == "-":
            role = "usageFaint"
        else:
            role = "usageCellStrong"
        if idx == 0:
            lbl = _ElidedLabel(text, objectName=role, parent=rw)
            hl.addWidget(lbl, 1)
        else:
            lbl = QLabel(text, rw)
            lbl.setObjectName(role)
            lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            lbl.setFixedWidth(num_widths[idx])
            if not header and idx == green_col_idx and text != "-":
                theme.style_widget(
                    lbl,
                    f"color:{green_hex}; font-size:13px; font-weight:500; background:transparent;",
                )
            hl.addWidget(lbl, 0)
    page.table_container.addWidget(rw)
    rw.show()

    if show_rule:
        rule = QFrame(page.table_inner)
        rule.setObjectName("usageRowRule")
        rule.setFixedHeight(1)
        page.table_container.addWidget(rule)
        rule.show()
    return rw


def render_model_table(page, summary: UsageSummary) -> None:
    page._last_table_row = None
    page._clear_layout(page.table_container)
    page._add_model_table_row(
        ("模型", "请求次数", "Token", "缓存命中", "费用", "平均耗时", "平均速度", "峰值速度"),
        header=True,
        show_rule=True,
    )
    if not summary.models:
        page._table_row_count = 0
        empty = QLabel("所选时间范围内暂无模型数据", objectName="usageFaint")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setContentsMargins(0, ui_px(24), 0, ui_px(14))
        page.table_container.addWidget(empty)
        empty.show()
        page._sync_table_scroll_height()
        return

    shown = summary.models[:20]
    page._table_row_count = len(shown)
    for idx, m in enumerate(shown):
        avg_s = f"{m.avg_elapsed_ms / 1000.0:.1f}s" if m.avg_elapsed_ms > 0 else "-"
        avg_tps = f"{m.avg_tok_per_sec:.1f} tok/s" if m.avg_tok_per_sec > 0 else "-"
        peak_tps = f"{m.peak_tok_per_sec:.1f} tok/s" if m.peak_tok_per_sec > 0 else "-"
        hit_str = f"{m.cache_hit_rate * 100:.1f}%"
        tip = (
            f"{m.model} · {format_tokens_exact(m.total_tokens)} tokens\n"
            f"输入 {format_tokens_exact(m.input_tokens)} · 输出 {format_tokens_exact(m.output_tokens)} · 缓存 {format_tokens_exact(m.cached_tokens)}\n"
            f"{m.requests:,} 次请求 · 错误 {m.error_requests:,} · {m.sessions} 会话"
        )
        row = page._add_model_table_row(
            (
                m.display_name,
                format_tokens_compact(m.requests),
                format_tokens_compact(m.total_tokens),
                hit_str,
                format_cost_usd(m.cost_usd),
                avg_s,
                avg_tps,
                peak_tps,
            ),
            dot_color=_series_color(idx),
            model_id=m.model,
            green_col_idx=3,
            tooltip=tip,
            show_rule=(idx < len(shown) - 1),
        )
        if idx == len(shown) - 1:
            page._last_table_row = row
    page._sync_table_scroll_height()
