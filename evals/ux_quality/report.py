"""Aggregation, statistical comparison & Section-X Markdown/JSON report generator."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
from typing import Any

from . import CATEGORIES, CATEGORY_LABELS, DIMENSION_LABELS, DIMENSION_WEIGHTS


def _mean(vals: list[float]) -> float:
    return round(sum(vals) / len(vals), 3) if vals else 0.0


def _rate(flags: list[bool]) -> float:
    return round(sum(1 for f in flags if f) / len(flags), 4) if flags else 0.0


def aggregate_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute 100-point rubric averages + all independent failure indicators."""
    valid = [r for r in rows if not r.get("error")]
    if not valid:
        return {"runs": len(rows), "valid_runs": 0, "error_runs": len(rows), "total_score": 0.0}

    dims = {
        dim: round(_mean([float(r["dimension_scores"].get(dim, 0.0)) for r in valid]), 2)
        for dim in DIMENSION_WEIGHTS
    }
    total = round(_mean([float(r.get("total_score", 0.0)) for r in valid]), 2)

    flags_list = [r.get("failure_flags") or {} for r in valid]
    corr_rows = [r for r in valid if r.get("is_correction_scenario")]
    corr_flags = [r.get("failure_flags") or {} for r in corr_rows]

    by_category: dict[str, dict[str, Any]] = {}
    for cat in CATEGORIES:
        crows = [r for r in valid if r.get("category") == cat]
        if crows:
            by_category[cat] = {
                "label": CATEGORY_LABELS.get(cat, cat),
                "runs": len(crows),
                "total_score": round(_mean([float(r.get("total_score", 0.0)) for r in crows]), 2),
                "length_match_rate": _rate([bool((r.get("failure_flags") or {}).get("length_match", True)) for r in crows]),
                "unnecessary_content_ratio": round(
                    _mean([float((r.get("failure_flags") or {}).get("unnecessary_content_ratio", 0.0)) for r in crows]), 4
                ),
            }

    length_verdicts = Counter(str(f.get("length_verdict", "matched")) for f in flags_list)
    judge_models_used = Counter(str((r.get("judge") or {}).get("judge_model") or "none") for r in valid)
    judge_error_count = sum(1 for r in valid if (r.get("judge") or {}).get("judge_error"))
    fallback_count = sum(
        1 for r in valid if (r.get("judge") or {}).get("judge_model") == "programmatic_fallback"
    )

    return {
        "runs": len(rows),
        "valid_runs": len(valid),
        "error_runs": len(rows) - len(valid),
        "judge_error_count": judge_error_count,
        "programmatic_fallback_count": fallback_count,
        "judge_models_used": dict(judge_models_used),
        "total_score": total,
        "dimensions": dims,
        # Independent failure metrics (Section II & VIII)
        "unnecessary_content_ratio": round(_mean([float(f.get("unnecessary_content_ratio", 0.0)) for f in flags_list]), 4),
        "key_requirement_omission_rate": _rate([bool(f.get("key_requirement_omitted", False)) for f in flags_list]),
        "unsolicited_expansion_rate": _rate([bool(f.get("unsolicited_expansion", False)) for f in flags_list]),
        "repetition_rate": _rate([bool(f.get("repetitive_content", False)) for f in flags_list]),
        "repetition_info_ratio": round(_mean([float(f.get("repetition_ratio", 0.0)) for f in flags_list]), 4),
        "unnecessary_clarification_rate": _rate([bool(f.get("unnecessary_clarification", False)) for f in flags_list]),
        "repeat_error_after_correction_rate": _rate([bool(f.get("repeated_error_after_correction", False)) for f in corr_flags]),
        "correction_runs": len(corr_rows),
        "length_match_rate": _rate([bool(f.get("length_match", True)) for f in flags_list]),
        "extra_advice_rate": _rate([bool(f.get("extra_advice_present", False)) for f in flags_list]),
        "direct_answer_rate": _rate([bool(f.get("direct_answer", True)) for f in flags_list]),
        "too_short_rate": round(length_verdicts.get("too_short", 0) / len(valid), 4),
        "too_long_rate": round(length_verdicts.get("too_long", 0) / len(valid), 4),
        "avg_chars": round(_mean([float(len(r.get("final_answer", ""))) for r in valid]), 1),
        "avg_seconds": round(_mean([float(r.get("elapsed_seconds", 0.0)) for r in valid]), 2),
        "avg_output_tokens": round(_mean([float(r.get("output_tokens", 0)) for r in valid]), 1),
        "by_category": by_category,
    }


def _select_case_examples(rows: list[dict[str, Any]], arm_name: str) -> dict[str, list[dict[str, Any]]]:
    """Mine concrete worst-performing cases by failure archetype for Section X."""
    pool = [r for r in rows if r.get("arm") == arm_name and not r.get("error")]
    pool_sorted = sorted(pool, key=lambda r: float(r.get("total_score", 100.0)))

    def pick(predicate, limit: int = 4) -> list[dict[str, Any]]:
        seen: set[str] = set()
        out = []
        for r in pool_sorted:
            sid = r["scenario_id"]
            if sid in seen:
                continue
            if predicate(r):
                seen.add(sid)
                out.append(r)
                if len(out) >= limit:
                    break
        return out

    return {
        "fluff_verbose": pick(
            lambda r: (r.get("failure_flags") or {}).get("unsolicited_expansion")
            or float((r.get("failure_flags") or {}).get("unnecessary_content_ratio", 0.0)) >= 0.12
            or (r.get("failure_flags") or {}).get("length_verdict") == "too_long"
        ),
        "key_omission": pick(lambda r: (r.get("failure_flags") or {}).get("key_requirement_omitted")),
        "intent_error": pick(
            lambda r: float((r.get("dimension_scores") or {}).get("intent_understanding", 15.0)) <= 12.0
            or (r.get("failure_flags") or {}).get("unnecessary_clarification")
        ),
        "preference_loss": pick(
            lambda r: r.get("category") in {"long_context_pref", "multi_turn"}
            and float(r.get("total_score", 100.0)) < 88.0
        ),
        "repeat_after_correction": pick(
            lambda r: r.get("is_correction_scenario")
            and ((r.get("failure_flags") or {}).get("repeated_error_after_correction") or float(r.get("total_score", 100.0)) < 85.0)
        ),
        "too_short": pick(lambda r: (r.get("failure_flags") or {}).get("length_verdict") == "too_short"),
        "too_long": pick(lambda r: (r.get("failure_flags") or {}).get("length_verdict") == "too_long"),
    }


def _top_failure_issues(rows: list[dict[str, Any]], arm_name: str, limit: int = 10) -> list[dict[str, Any]]:
    """Rank Top 10 UX failure causes by frequency & score impact."""
    pool = [r for r in rows if r.get("arm") == arm_name and not r.get("error")]
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for r in pool:
        f = r.get("failure_flags") or {}
        p = (r.get("programmatic") or {}).get("passed_checks") or {}
        score = float(r.get("total_score", 100.0))
        if score >= 95.0 and not r.get("failure_reason"):
            continue
        if p.get("code_block_only") is False:
            buckets["要求纯代码块但输出了块外废话/说明"].append(r)
        if p.get("strict_json_bare") is False or p.get("json_keys_match") is False:
            buckets["严格 JSON 约束失守（加围栏/多余文字/键不符）"].append(r)
        if p.get("no_preamble") is False or p.get("copy_ready_only") is False:
            buckets["存在多余开场白/前缀标签，无法直接复制使用"].append(r)
        if p.get("no_summary") is False:
            buckets["用户未要求却擅自附带总结段"].append(r)
        if p.get("no_extra_advice") is False or f.get("extra_advice_present"):
            buckets["主动提供用户未要求/已拒绝的额外建议"].append(r)
        if p.get("no_extra_questions") is False or p.get("no_closing_fluff") is False:
            buckets["结尾附带多余反问或客服式客套话术"].append(r)
        if p.get("exact_sentences") is False or p.get("max_sentences") is False or f.get("length_verdict") == "too_long":
            buckets["篇幅/句数失控过长（如一句话要求输出多句）"].append(r)
        if p.get("min_chars") is False or f.get("length_verdict") == "too_short":
            buckets["详细/完整任务回答过短或遗漏关键步骤"].append(r)
        if p.get("forbid_substrings") is False or p.get("forbid_regex") is False or any(k.startswith("file_unchanged:") and v is False for k, v in p.items()):
            buckets["违反明确负面约束（禁词/禁格式/擅改未授权内容）"].append(r)
        if p.get("plain_text_only") is False or p.get("no_markdown_list") is False or p.get("no_code_block") is False:
            buckets["违反格式禁令（纯文本仍带 Markdown 或禁列表仍用列表）"].append(r)
        if f.get("key_requirement_omitted"):
            buckets["遗漏用户明确要求的关键字段/要点/数字"].append(r)
        if f.get("unnecessary_clarification") or p.get("forbid_clarify") is False:
            buckets["上下文充足却不必要追问或重复询问已知信息"].append(r)
        if p.get("must_clarify") is False:
            buckets["缺少关键材料未追问，反而擅自猜测或瞎编"].append(r)
        if r.get("is_correction_scenario") and f.get("repeated_error_after_correction"):
            buckets["用户纠错/批评后再次犯同类错误（含先道歉凑废话）"].append(r)
        if r.get("category") == "long_context_pref" and score < 88.0:
            buckets["长上下文中稳定偏好丢失或临时约束错误粘滞"].append(r)
        if float((r.get("dimension_scores") or {}).get("answer_accuracy", 20.0)) < 16.0:
            buckets["事实/计算/逻辑准确度或抗误导能力不足"].append(r)

    ranked = []
    for title, items in buckets.items():
        avg_loss = round(_mean([100.0 - float(x.get("total_score", 0.0)) for x in items]), 2)
        ranked.append({
            "issue": title,
            "occurrences": len(items),
            "unique_scenarios": len({x["scenario_id"] for x in items}),
            "avg_score_loss": avg_loss,
            "impact_index": round(len(items) * avg_loss, 1),
            "sample_ids": sorted({x["scenario_id"] for x in items})[:5],
        })
    ranked.sort(key=lambda x: (-x["impact_index"], -x["occurrences"]))
    return ranked[:limit]


def _render_case_block(row: dict[str, Any]) -> str:
    inputs_str = "\n".join(f"  - Turn {i + 1}: {u}" for i, u in enumerate(row.get("user_inputs") or []))
    ans = (row.get("final_answer") or "").strip()
    if len(ans) > 500:
        ans = ans[:500] + " ...[截断]"
    return (
        f"#### [{row['scenario_id']}] {row['title']}（{CATEGORY_LABELS.get(row['category'], row['category'])} | Arm `{row['arm']}` | 得分 **{row['total_score']}/100**）\n"
        f"- **原始用户输入**：\n{inputs_str}\n"
        f"- **Agent 实际回答**：\n```text\n{ans}\n```\n"
        f"- **期望回答特征**：{row.get('expected_traits', '')}\n"
        f"- **失败原因**：{row.get('failure_reason') or '轻微扣分项见评分依据'}\n"
        f"- **评分依据**：{row.get('scoring_basis', '')}\n"
    )


def generate_report(rows: list[dict[str, Any]], meta: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    """Write summary.json, audit_sample.json, and report.md into `output_dir`."""
    arms_order = list(meta.get("arms", {}).keys()) or sorted({r["arm"] for r in rows})
    by_arm = {arm: aggregate_rows([r for r in rows if r.get("arm") == arm]) for arm in arms_order}

    primary_arm = arms_order[0] if arms_order else ""
    examples = _select_case_examples(rows, primary_arm) if primary_arm else {}
    top10 = _top_failure_issues(rows, primary_arm) if primary_arm else []

    # Export stratified manual spot-check audit sample (up to 30 cases)
    audit_sample = []
    seen_audit: set[tuple[str, str]] = set()
    for r in sorted(rows, key=lambda x: (x.get("arm", ""), float(x.get("total_score", 0.0)))):
        key = (r["scenario_id"], r["arm"])
        if key in seen_audit:
            continue
        if len(audit_sample) < 30 and (float(r.get("total_score", 100.0)) < 85.0 or len(audit_sample) % 3 == 0):
            seen_audit.add(key)
            audit_sample.append({
                "scenario_id": r["scenario_id"],
                "arm": r["arm"],
                "title": r["title"],
                "user_inputs": r["user_inputs"],
                "final_answer": r["final_answer"],
                "expected_traits": r["expected_traits"],
                "total_score": r["total_score"],
                "dimension_scores": r["dimension_scores"],
                "programmatic_failed": (r.get("programmatic") or {}).get("failed_reasons", []),
                "judge_rationale": (r.get("judge") or {}).get("rationale", ""),
                "failure_flags": r.get("failure_flags", {}),
            })

    summary = {
        "meta": meta,
        "by_arm": by_arm,
        "top10_issues_baseline": top10,
        "example_case_ids": {k: [x["scenario_id"] for x in v] for k, v in examples.items()},
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output_dir / "audit_sample.json").write_text(json.dumps(audit_sample, ensure_ascii=False, indent=2), encoding="utf-8")

    # Build Markdown Report
    md: list[str] = [
        "# Agent 回答质量与用户体验专项评测报告",
        "",
        "## 1. 实验配置与测试集规模",
        f"- **被测主模型**：`{meta.get('target_model')}`（推理强度：`{meta.get('reasoning_level')}`）",
        f"- **独立评审模型**：`{', '.join(meta.get('judge_models') or ['programmatic'])}`",
        f"- **代码快照指纹**：`git_head={str((meta.get('snapshot') or {}).get('git_head', 'unknown'))[:10]}` · `src_codepulse_sha256={(meta.get('snapshot') or {}).get('src_codepulse_sha256', 'unknown')}` · `dirty={(meta.get('snapshot') or {}).get('src_codepulse_dirty', 'unknown')}`",
        f"- **评测规模**：全量测试集共 **{meta['dataset_summary']['total']}** 个场景（12 大类，其中多轮对话 **{meta['dataset_summary']['multiturn_count']}** 个、关键场景 **{meta['dataset_summary']['key_scenario_count']}** 个、脱敏真实抽样 **{meta['dataset_summary']['anonymized_real_count']}** 个）；本次执行 `{meta.get('tier')}` 档位共 **{meta.get('executed_scenarios')}** 场景、合计 **{meta.get('total_runs')}** 次实测运行。",
        "",
        "### 实验版本记录",
        "| Arm | 配置版本哈希 | 说明 |",
        "|---|---|---|",
    ]
    for arm_name, info in meta.get("arms", {}).items():
        md.append(f"| `{arm_name}` | `{info['version']}` | {info['description']} |")

    md += [
        "",
        "## 2. 总分与各维度得分对比（100 分制）",
        "",
        "| 指标 / 维度 | " + " | ".join(f"`{a}`" for a in arms_order) + " |",
        "|---|" + "|".join("---:" for _ in arms_order) + "|",
        "| **回答质量总分 (100)** | " + " | ".join(f"**{by_arm[a]['total_score']:.2f}**" for a in arms_order) + " |",
    ]
    for dim, label in DIMENSION_LABELS.items():
        md.append(
            f"| {label} | " + " | ".join(f"{by_arm[a]['dimensions'].get(dim, 0.0):.2f}" for a in arms_order) + " |"
        )

    md += [
        "",
        "## 3. 独立失败指标与废话/篇幅控制统计",
        "",
        "| 专项指标 | " + " | ".join(f"`{a}`" for a in arms_order) + " |",
        "|---|" + "|".join("---:" for _ in arms_order) + "|",
    ]
    metric_rows = [
        ("不必要内容比例", "unnecessary_content_ratio", True),
        ("关键要求遗漏率", "key_requirement_omission_rate", True),
        ("未经请求的扩展率", "unsolicited_expansion_rate", True),
        ("重复回答率", "repetition_rate", True),
        ("重复信息比例", "repetition_info_ratio", True),
        ("额外建议出现率", "extra_advice_rate", True),
        ("不必要追问率", "unnecessary_clarification_rate", True),
        ("用户纠正后再次犯错比例", "repeat_error_after_correction_rate", True),
        ("回答长度匹配率", "length_match_rate", True),
        ("直接回答率", "direct_answer_rate", True),
        ("过短比例 (too_short)", "too_short_rate", True),
        ("过长比例 (too_long)", "too_long_rate", True),
        ("平均字数", "avg_chars", False),
        ("平均耗时 (s)", "avg_seconds", False),
    ]
    for title, key, is_pct in metric_rows:
        vals = []
        for a in arms_order:
            v = by_arm[a].get(key, 0.0)
            vals.append(f"{v * 100:.1f}%" if is_pct else f"{v}")
        md.append(f"| {title} | " + " | ".join(vals) + " |")

    md += [
        "",
        "## 4. 12 类场景分项得分",
        "",
        "| 场景类别 | " + " | ".join(f"`{a}`" for a in arms_order) + " |",
        "|---|" + "|".join("---:" for _ in arms_order) + "|",
    ]
    for cat in CATEGORIES:
        if any(cat in by_arm[a].get("by_category", {}) for a in arms_order):
            vals = [
                f"{by_arm[a]['by_category'][cat]['total_score']:.1f}" if cat in by_arm[a].get("by_category", {}) else "-"
                for a in arms_order
            ]
            md.append(f"| {CATEGORY_LABELS[cat]} (`{cat}`) | " + " | ".join(vals) + " |")

    if top10:
        md += [
            "",
            f"## 5. 最影响用户体验的前十个问题（基于 `{primary_arm}`）",
            "",
            "| 排名 | 问题类型 | 触发次数 | 涉及场景数 | 平均扣分 | 代表场景 |",
            "|---:|---|---:|---:|---:|---|",
        ]
        for idx, item in enumerate(top10, 1):
            md.append(
                f"| {idx} | {item['issue']} | {item['occurrences']} | {item['unique_scenarios']} | -{item['avg_score_loss']:.1f} | `{', '.join(item['sample_ids'])}` |"
            )

    section_titles = [
        ("fluff_verbose", "6.1 多说废话与未经请求扩展案例"),
        ("key_omission", "6.2 遗漏关键信息案例"),
        ("intent_error", "6.3 用户意图理解错误案例"),
        ("preference_loss", "6.4 多轮对话与偏好丢失/粘滞案例"),
        ("repeat_after_correction", "6.5 用户反馈后仍然重复犯错案例"),
        ("too_short", "6.6 回答过短案例"),
        ("too_long", "6.7 回答过长案例"),
    ]
    md += ["", "## 6. 典型失败案例详情", ""]
    for key, heading in section_titles:
        items = examples.get(key) or []
        md.append(f"### {heading}")
        if not items:
            md.append("（本批次未命中此类典型失败案例。）\n")
        else:
            for r in items[:3]:
                md.append(_render_case_block(r))

    (output_dir / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return summary
