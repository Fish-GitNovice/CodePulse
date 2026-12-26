"""Unified 360-scenario UX & Answer Quality dataset loader and stratified sampler."""
from __future__ import annotations

from collections import Counter
from typing import Iterable

from . import CATEGORIES
from .dataset_multi import all_multi_category_scenarios
from .dataset_single import all_single_category_scenarios
from .schema import Scenario

# Neutral long-context filler pairs inserted ONLY when `scenario.long_context_filler_turns > 0`
# to test long-context preference retention & temporary-vs-permanent preference isolation.
_LONG_CONTEXT_FILLERS: tuple[tuple[str, str], ...] = (
    ("帮我记个背景：我们会议室 A 位于 3 楼东侧。", "已记下会议室 A 在 3 楼东侧。"),
    ("顺便问下，标准 ASCII 码一共有多少个字符？", "标准 7 位 ASCII 码共有 128 个字符（0-127）。"),
    ("十六进制 `0x10` 转成十进制是多少？", "16。"),
    ("一周有 168 个小时对吧？", "对，7 × 24 = 168 小时。"),
    ("Linux 里根目录符号是什么？", "是斜杠 `/` 。"),
    ("JSON 里的布尔值必须小写吗？", "是的，必须是小写的 `true` 和 `false`。"),
    ("ISO 8601 标准日期格式怎么写？", "通常是 `YYYY-MM-DD`，例如 `2026-12-25`。"),
    ("HTTP 状态码 201 表示什么？", "201 Created 表示请求成功并创建了新资源。"),
    ("UTF-8 兼容 ASCII 吗？", "兼容，所有 ASCII 字符在 UTF-8 中编码完全相同。"),
    ("Python 列表的最后一个元素下标可以怎么写？", "可以用负索引 `-1` 访问。"),
    ("Git 默认创建的主分支常见名字有哪些？", "常见为 `main` 或早期仓库的 `master`。"),
    ("YAML 文件常见扩展名是什么？", "常见为 `.yaml` 或 `.yml`。"),
)


def filler_pairs(count: int) -> list[tuple[str, str]]:
    if count <= 0:
        return []
    out: list[tuple[str, str]] = []
    for i in range(count):
        out.append(_LONG_CONTEXT_FILLERS[i % len(_LONG_CONTEXT_FILLERS)])
    return out


def load_all_scenarios() -> list[Scenario]:
    """Return all 360 scenarios in deterministic order."""
    all_cases = all_single_category_scenarios() + all_multi_category_scenarios()
    return all_cases


def dataset_summary(scenarios: Iterable[Scenario] | None = None) -> dict[str, object]:
    items = list(load_all_scenarios() if scenarios is None else scenarios)
    by_cat = Counter(s.category for s in items)
    return {
        "total": len(items),
        "categories": len(by_cat),
        "by_category": {cat: by_cat.get(cat, 0) for cat in CATEGORIES},
        "multiturn_count": sum(1 for s in items if s.is_multiturn),
        "key_scenario_count": sum(1 for s in items if s.is_key_scenario),
        "correction_count": sum(1 for s in items if s.is_correction_scenario),
        "anonymized_real_count": sum(1 for s in items if s.is_anonymized_real),
        "holdout_count": sum(1 for s in items if s.is_holdout),
        "file_tool_count": sum(1 for s in items if s.enable_file_tools),
        "image_count": sum(1 for s in items if any(t.image_spec for t in s.turns)),
    }


def select_tier(tier: str = "full", *, categories: list[str] | None = None, ids: list[str] | None = None) -> list[Scenario]:
    """Select scenario subsets cleanly across all 12 categories.

    Tiers:
      - `full`:       All 360 scenarios (12 categories, 130 multi-turn).
      - `benchmark`:  60 stratified scenarios (5 per category, prioritizing key + diverse cases).
      - `controlled`: 36 paired scenarios (3 per category, ideal for 4-arm A/B/C/D x 3 repeats).
      - `key`:        All key scenarios (24 critical UX traps, ideal for 10x stability stress).
      - `holdout`:    All 24 holdout scenarios (2 per category, untouched during optimization).
      - `smoke`:      12 scenarios (1 per category) for fast calibration & sanity check.
    """
    pool = load_all_scenarios()
    if ids:
        wanted = set(ids)
        return [s for s in pool if s.id in wanted]
    if categories:
        cat_set = set(categories)
        pool = [s for s in pool if s.category in cat_set]

    if tier == "full":
        return pool
    if tier == "key":
        return [s for s in pool if s.is_key_scenario]
    if tier == "holdout":
        return [s for s in pool if s.is_holdout]

    per_cat = {"smoke": 1, "controlled": 3, "benchmark": 5}.get(tier)
    if per_cat is None:
        raise ValueError(f"Unknown tier: {tier!r}")

    selected: list[Scenario] = []
    for cat in CATEGORIES:
        bucket = [s for s in pool if s.category == cat and not s.is_holdout]
        if not bucket:
            continue
        # Prioritize key scenarios, then anonymized real cases, then deterministic spread.
        key_items = [s for s in bucket if s.is_key_scenario]
        non_key = [s for s in bucket if not s.is_key_scenario]
        chosen: list[Scenario] = list(key_items[:per_cat])
        if len(chosen) < per_cat and non_key:
            need = per_cat - len(chosen)
            # Spread across the non-key bucket evenly for sub-tag diversity
            step = max(1, len(non_key) // max(1, need))
            picked = [non_key[min(i * step, len(non_key) - 1)] for i in range(need)]
            seen = {s.id for s in chosen}
            for item in picked:
                if item.id not in seen:
                    chosen.append(item)
                    seen.add(item.id)
            for item in non_key:
                if len(chosen) >= per_cat:
                    break
                if item.id not in seen:
                    chosen.append(item)
                    seen.add(item.id)
        selected.extend(chosen[:per_cat])
    return selected
