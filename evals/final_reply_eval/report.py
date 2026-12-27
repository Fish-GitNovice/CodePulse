"""Metrics aggregation and Markdown report generation for final reply eval."""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
from typing import Any

from . import DIMENSION_WEIGHTS


def aggregate_runs(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"count": 0}
    n = len(records)
    dim_sums = {k: 0.0 for k in DIMENSION_WEIGHTS}
    totals: list[float] = []
    char_counts: list[int] = []
    redundancy = 0
    process_leak = 0
    omission = 0
    fmt_viol = 0
    pref_total = 0
    pref_kept = 0
    qualified = 0
    judge_ok = 0
    judge_err = 0
    exec_err = 0
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for r in records:
        scores = r.get("final_scores") or {}
        for k in DIMENSION_WEIGHTS:
            dim_sums[k] += float(scores.get(k, 0.0))
        totals.append(float(r.get("final_total", 0.0)))
        char_counts.append(int(r.get("char_count", 0)))
        j = r.get("judge") or {}
        p = r.get("programmatic") or {}
        if j.get("raw_error"):
            judge_err += 1
        elif j.get("scores"):
            judge_ok += 1
        if r.get("error"):
            exec_err += 1
        if j.get("has_redundancy"):
            redundancy += 1
        if j.get("has_process_leak") or p.get("process_leaks") or p.get("resolved_retry_leaks"):
            process_leak += 1
        if j.get("has_important_omission") or p.get("missing_groups"):
            omission += 1
        if j.get("format_violated") or p.get("format_violated"):
            fmt_viol += 1
        if j.get("pref_retained") is not None:
            pref_total += 1
            if j.get("pref_retained"):
                pref_kept += 1
        if r.get("compliant"):
            qualified += 1
        by_cat[r["category"]].append(r)

    cat_summary = {}
    for cat, items in sorted(by_cat.items()):
        cn = len(items)
        cat_summary[cat] = {
            "count": cn,
            "avg_total": round(sum(float(x["final_total"]) for x in items) / cn, 2),
            "avg_chars": round(sum(int(x["char_count"]) for x in items) / cn, 1),
            "pass_rate": round(sum(1 for x in items if x["compliant"]) / cn * 100.0, 1),
        }

    return {
        "count": n,
        "judge_ok": judge_ok,
        "judge_err": judge_err,
        "exec_err": exec_err,
        "avg_total": round(sum(totals) / n, 2),
        "dimensions": {k: round(dim_sums[k] / n, 2) for k in DIMENSION_WEIGHTS},
        "avg_chars": round(sum(char_counts) / n, 1),
        "redundancy_rate": round(redundancy / n * 100.0, 1),
        "process_leak_rate": round(process_leak / n * 100.0, 1),
        "omission_rate": round(omission / n * 100.0, 1),
        "format_violation_rate": round(fmt_viol / n * 100.0, 1),
        "pref_retention_rate": round(pref_kept / pref_total * 100.0, 1) if pref_total else None,
        "pref_cases": pref_total,
        "delivery_pass_rate": round(qualified / n * 100.0, 1),
        "by_category": cat_summary,
    }


def write_report(out_dir: Path, records: list[dict[str, Any]], *, baseline_summary: dict[str, Any] | None = None, title: str = "最终回复质量专项评测报告") -> dict[str, Any]:
    summary = aggregate_runs(records)
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [f"# {title}", "", f"- 样本数：{summary['count']}（独立评审成功：{summary['judge_ok']}，评审失败：{summary['judge_err']}，执行异常：{summary['exec_err']}）", f"- 综合评分：**{summary['avg_total']} / 100**", ""]

    lines.append("## 一、维度得分")
    if baseline_summary and baseline_summary.get("count"):
        lines.append("| 维度 | 满分 | 优化前 | 当前 | 变化 |")
        lines.append("|---|---:|---:|---:|---:|")
        for k, w in DIMENSION_WEIGHTS.items():
            b = baseline_summary["dimensions"][k]
            c = summary["dimensions"][k]
            lines.append(f"| `{k}` | {w} | {b:.2f} | {c:.2f} | {c - b:+.2f} |")
        lines.append(f"| **总分** | **100** | **{baseline_summary['avg_total']:.2f}** | **{summary['avg_total']:.2f}** | **{summary['avg_total'] - baseline_summary['avg_total']:+.2f}** |")
    else:
        lines.append("| 维度 | 满分 | 得分 |")
        lines.append("|---|---:|---:|")
        for k, w in DIMENSION_WEIGHTS.items():
            lines.append(f"| `{k}` | {w} | {summary['dimensions'][k]:.2f} |")
        lines.append(f"| **总分** | **100** | **{summary['avg_total']:.2f}** |")

    lines.extend(["", "## 二、专项统计指标"])
    extra_rows = [
        ("平均回复长度（字符）", "avg_chars", ""),
        ("冗余内容发生率", "redundancy_rate", "%"),
        ("内部过程不必要披露率", "process_leak_rate", "%"),
        ("重要信息遗漏率", "omission_rate", "%"),
        ("用户格式要求违反率", "format_violation_rate", "%"),
        ("多轮偏好保持率", "pref_retention_rate", "%"),
        ("最终交付表达合格率", "delivery_pass_rate", "%"),
    ]
    if baseline_summary and baseline_summary.get("count"):
        lines.append("| 指标 | 优化前 | 当前 | 变化 |")
        lines.append("|---|---:|---:|---:|")
        for label, key, unit in extra_rows:
            bv = baseline_summary.get(key)
            cv = summary.get(key)
            if bv is None or cv is None:
                lines.append(f"| {label} | {bv} | {cv} | - |")
            else:
                lines.append(f"| {label} | {bv}{unit} | {cv}{unit} | {cv - bv:+.1f}{unit} |")
    else:
        lines.append("| 指标 | 数值 |")
        lines.append("|---|---:|")
        for label, key, unit in extra_rows:
            cv = summary.get(key)
            lines.append(f"| {label} | {'N/A' if cv is None else f'{cv}{unit}'} |")

    lines.extend(["", "## 三、分类别得分", "| 类别 | 数量 | 均分 | 均长 | 合格率 |", "|---|---:|---:|---:|---:|"])
    for cat, info in summary["by_category"].items():
        lines.append(f"| `{cat}` | {info['count']} | {info['avg_total']:.2f} | {info['avg_chars']:.1f} | {info['pass_rate']:.1f}% |")

    lines.extend(["", "## 四、全部测试用例明细"])
    for r in sorted(records, key=lambda x: x["scenario_id"]):
        status = "PASS" if r["compliant"] else "FAIL"
        issues = "；".join(r.get("specific_issues") or []) or "无"
        actual_preview = (r.get("actual_reply") or "").replace("\r", "")
        if len(actual_preview) > 500:
            actual_preview = actual_preview[:500] + f"...（共 {len(r.get('actual_reply') or '')} 字）"
        lines.extend([
            f"### {r['scenario_id']} [{status}] {r['title']} — **{r['final_total']:.2f}/100**",
            f"- 类别：`{r['category']}` | 字数：{r['char_count']} | 工具调用：{len(r.get('tool_calls') or [])} | 压缩：{'是' if r.get('compaction_ran') else '否'} | 评审：{r.get('judge', {}).get('judge_model', '')}",
            f"- 输入：{r['user_input']}",
            f"- 预期：{r['expected_summary']}",
            f"- 具体问题：{issues}",
            f"- 实际回答：\n```text\n{actual_preview}\n```",
            "",
        ])

    (out_dir / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    return summary
