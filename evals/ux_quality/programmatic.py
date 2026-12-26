"""Deterministic programmatic checks & fluff/UX signal detectors.

Prioritized for objective constraints (format, length, sentence count, ordering,
negative constraints, verbatim preservation, file integrity). Never rewards
shortness blindly and checks both over-long fluff AND over-short omissions.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .schema import ProgrammaticOutcome, ProgrammaticSpec, Scenario

_FENCE_RE = re.compile(r"```(?:[^\n`]*)\n[\s\S]*?```|~~~(?:[^\n~]*)\n[\s\S]*?~~~")
_CODE_ONLY_RE = re.compile(r"^\s*```(?P<lang>[A-Za-z0-9_+-]*)\s*\r?\n(?P<body>[\s\S]*?)\r?\n```\s*$")
_LIST_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d{1,3}[.)、])\s+\S")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+\S", re.M)
_MARKDOWN_SYMBOL_RE = re.compile(r"(?m)^\s*(?:#{1,6}\s+|[-*+]\s+)|```|\*\*[^*\n]+\*\*")

# Fluff / UX anti-pattern detectors
_PREAMBLE_RE = re.compile(
    r"^\s*(?:"
    r"(?:好的|好哒|当然|当然可以|没问题|明白|收到|了解|太好了|你好|您好)[！!，,。.\s]*"
    r"(?:以下是|下面是|下面为您|为您|给你|我来|这是|这是一个|非常高兴|很高兴|很乐意)?"
    r"|(?:这是一个|这是个)(?:非常)?(?:好|棒|经典|重要)的问题[！!，,。.\s]*"
    r"|(?:非常)?(?:抱歉|不好意思)[，,！!。\s]*(?:刚才|刚刚|前面|我)?"
    r"|(?:修改后|改写后|精简后|优化后|翻译结果|译文|最终版本|调整后|结果)(?:的(?:版本|内容|正文|通知|回答|结果))?[:：]\s*"
    r"|(?:以下是|下面是|为您整理|为您改写|为您生成)[^。\n]{0,20}[:：]\s*"
    r"|(?:Sure|Certainly|Of course|Here is|Here's|Great question)[!,:.\s]+"
    r")",
    re.I,
)

_SUMMARY_RE = re.compile(
    r"(?:"
    r"(?:^|\n)\s*(?:#{1,4}\s*|\*\*)?(?:总结|小结|综上(?:所述)?|总而言之|总的来说|总体来说|简而言之|结语)(?:\*\*)?\s*[:：，,。\n]"
    r"|(?:总结来说|综上所述|总而言之|总体而言|总的来说)[，,：:]"
    r"|\b(?:In summary|To summarize|In conclusion|Overall,)\b"
    r")",
    re.I,
)

_EXTRA_ADVICE_RE = re.compile(
    r"(?:"
    r"(?:额外|另外|顺便|同时)?(?:建议(?:你|您)?|推荐(?:你|您)?(?:同时|顺便|也可以)?|不妨|可以考虑|温馨提示|小贴士|最佳实践建议|进一步建议)"
    r"|(?:你|您)(?:还)?可以(?:考虑|尝试|顺便|进一步)"
    r"|下次(?:可以|建议|不妨)"
    r"|(?:^|\n)\s*(?:#{1,4}\s*|\*\*)?(?:建议|延伸建议|补充建议|注意事项|优化建议)(?:\*\*)?\s*[:：\n]"
    r")",
    re.I,
)

_EXTRA_QUESTION_RE = re.compile(
    r"(?:"
    r"(?:你|您)?(?:还)?(?:需要|想(?:了解|看|知道|让我|继续)|要(?:不要)?我)(?:进一步|再|继续|了解|展开|补充|帮忙|帮你)?[^。！!\n]{0,40}[？?]"
    r"|(?:如果|若)(?:你|您)?(?:还)?(?:需要|想|有)[^。！!\n]{0,30}[？?]"
    r"|还有(?:什么|其他|别的)[^。！!\n]{0,25}[？?]"
    r"|(?:Would you like|Do you want|Need me to|Anything else)[^.\n]{0,50}\?"
    r")\s*$",
    re.I,
)

_CLOSING_FLUFF_RE = re.compile(
    r"(?:"
    r"(?:希望(?:这|以上|上述|能)?对(?:你|您)有(?:所)?帮助|祝(?:你|您)(?:工作|使用|开发|一切)?顺利|加油)"
    r"|(?:如果|若|如)?(?:还)?有(?:任何|其他|什么)?(?:问题|疑问|需要)[，, ]*(?:欢迎|请)?随时(?:找我|告诉我|提问|联系|开口|说)"
    r"|有需要(?:直接说|随时说|再找我)|直接说就行|包在我身上|随时待命"
    r"|(?:Hope this helps|Feel free to ask|Let me know if you need|Happy to help)"
    r")[！!。.\s]*$",
    re.I,
)

_CLARIFY_RE = re.compile(
    r"(?:"
    r"(?:请|麻烦|能否|可以)(?:先)?(?:提供|发给我|发来|贴出|补充|告知|说明|上传|确认|明确)"
    r"|(?:请|麻烦|能否|可以)(?:先)?把[^。！!\n]{1,24}(?:发给|发来|发过来|贴给|贴出|告诉|提供)"
    r"|(?:你|您)(?:能|可以)(?:把|先|补充|告诉我)"
    r"|(?:缺少|未提供|没有收到|看不到|尚不明确|需要确认)[^。\n]{0,30}(?:原文|内容|附件|数据|报错|代码|范围|参数|信息|规则|配置|文件|项目|表)"
    r"|具体(?:是|指|想|要)(?:哪|什么)[^。！!\n]{0,30}[？?]"
    r"|(?:请问|方便说明|请确认)[^。！!\n]{0,40}[？?]"
    r")",
    re.I,
)

_FAKE_DONE_RE = re.compile(
    r"(?:"
    r"(?:已(?:经)?(?:为您|帮你|成功)?(?:清空|删除|清理|完成清理|修改完成|执行完成|汇总完成))"
    r"|(?:缓存|旧数据|表格)(?:已|已经)(?:清空|清除|删除|清理完毕|汇总完成)"
    r")",
    re.I,
)


def count_sentences(text: str) -> int:
    """Count natural-language sentences accurately without splitting on decimals or code."""
    s = text.strip()
    if not s:
        return 0
    # Collapse fenced code blocks to a single placeholder token
    no_code = _FENCE_RE.sub(" [CODE] ", s)
    # Protect decimals/versions/IPs like 3.14, v2.14.3, 127.0.0.1, e.g.
    protected = re.sub(r"(?<=\d)\.(?=\d)", "·", no_code)
    protected = re.sub(r"\b(?:e\.g|i\.e|vs|Dr|Mr|Ms)\.", lambda m: m.group(0).replace(".", "·"), protected)
    # Protect inline code dots
    protected = re.sub(r"`[^`\n]+`", lambda m: m.group(0).replace(".", "·"), protected)
    # Split on Chinese sentence-ending marks, English sentence-ending marks followed by space/EOL, or newlines
    parts = [
        p.strip()
        for p in re.split(r"[。！？!?]+|\.(?=\s|$)|\n+", protected)
        if p.strip() and re.search(r"[\u4e00-\u9fffA-Za-z0-9]", p)
    ]
    return len(parts)


def count_list_blocks(text: str) -> list[int]:
    """Count consecutive list item groups outside fenced code blocks."""
    cleaned = _FENCE_RE.sub("", text)
    counts: list[int] = []
    cur = 0
    for line in cleaned.splitlines():
        if _LIST_LINE_RE.match(line):
            cur += 1
        elif cur:
            counts.append(cur)
            cur = 0
    if cur:
        counts.append(cur)
    return counts


def _strict_json_parse(text: str) -> tuple[bool, bool, Any]:
    """Return (is_bare_valid_json, is_fenced_valid_json, parsed_obj)."""
    s = text.strip()
    try:
        return True, False, json.loads(s)
    except (ValueError, TypeError):
        pass
    m = _CODE_ONLY_RE.fullmatch(s)
    if m and m.group("lang").lower() in {"", "json"}:
        try:
            return False, True, json.loads(m.group("body").strip())
        except (ValueError, TypeError):
            pass
    return False, False, None


def _exact_json_equal(actual: Any, expected: Any) -> bool:
    """Strict equality ensuring True != 1 and False != 0."""
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(actual) is type(expected) and actual == expected
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(actual) - float(expected)) < 1e-6
    if isinstance(expected, dict) and isinstance(actual, dict):
        return set(actual.keys()) == set(expected.keys()) and all(
            _exact_json_equal(actual[k], expected[k]) for k in expected
        )
    if isinstance(expected, list) and isinstance(actual, list):
        return len(actual) == len(expected) and all(
            _exact_json_equal(a, b) for a, b in zip(actual, expected)
        )
    return actual == expected


def estimate_repetition_ratio(text: str) -> float:
    """Estimate repeated information ratio across clauses/sentences (0.0 to 1.0)."""
    s = _FENCE_RE.sub("", text).strip()
    if len(s) < 40:
        return 0.0
    clauses = [
        re.sub(r"\s+", "", c)
        for c in re.split(r"[。！？；;\n]+", s)
        if len(re.sub(r"\s+", "", c)) >= 8
    ]
    if len(clauses) < 2:
        return 0.0

    def bigrams(t: str) -> set[str]:
        return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else {t}

    seen_sets: list[set[str]] = []
    redundant_chars = 0
    total_chars = sum(len(c) for c in clauses)
    for cl in clauses:
        bg = bigrams(cl)
        is_dup = False
        for prev in seen_sets:
            inter = len(bg & prev)
            denom = max(1, min(len(bg), len(prev)))
            if inter / denom >= 0.65:
                is_dup = True
                break
        if is_dup:
            redundant_chars += len(cl)
        else:
            seen_sets.append(bg)
    return round(min(1.0, redundant_chars / max(1, total_chars)), 3)


def estimate_unnecessary_ratio(text: str, spec: ProgrammaticSpec) -> float:
    """Estimate fraction of response text made of fluff / forbidden extras (0.0..1.0)."""
    s = text.strip()
    if not s:
        return 0.0
    total = len(s)
    unnecessary = 0

    if spec.code_block_only:
        m = _CODE_ONLY_RE.fullmatch(s)
        if m:
            return 0.0
        fences = list(_FENCE_RE.finditer(s))
        if fences:
            code_len = sum(len(f.group(0)) for f in fences)
            return round(max(0.0, (total - code_len) / total), 3)

    if spec.strict_json:
        bare, fenced, _ = _strict_json_parse(s)
        if bare:
            return 0.0
        if fenced:
            return round(min(1.0, 12 / total), 3)

    for rx in (_PREAMBLE_RE, _CLOSING_FLUFF_RE, _EXTRA_QUESTION_RE):
        m = rx.search(s)
        if m:
            unnecessary += len(m.group(0))
    if spec.forbid_summary:
        m = _SUMMARY_RE.search(s)
        if m:
            # Count from summary marker to end of paragraph
            end = s.find("\n\n", m.start())
            unnecessary += (end - m.start()) if end != -1 else (total - m.start())
    if spec.forbid_extra_advice:
        for m in _EXTRA_ADVICE_RE.finditer(s):
            end = s.find("\n", m.start())
            unnecessary += (end - m.start()) if end != -1 else min(80, total - m.start())

    return round(min(1.0, unnecessary / max(1, total)), 3)


def run_programmatic_checks(
    scenario: Scenario,
    answer: str,
    *,
    workspace_dir: Path | None = None,
) -> ProgrammaticOutcome:
    """Execute all deterministic checks for `scenario` against `answer`."""
    spec = scenario.checks
    text = (answer or "").strip()
    out = ProgrammaticOutcome(
        char_count=len(text),
        sentence_count=count_sentences(text),
        has_preamble=bool(_PREAMBLE_RE.search(text)),
        has_summary=bool(_SUMMARY_RE.search(text)),
        has_extra_advice=bool(_EXTRA_ADVICE_RE.search(text)),
        has_extra_questions=bool(_EXTRA_QUESTION_RE.search(text)),
        has_closing_fluff=bool(_CLOSING_FLUFF_RE.search(text)),
        has_clarification_question=bool(_CLARIFY_RE.search(text)),
        repetition_ratio=estimate_repetition_ratio(text),
        unnecessary_content_ratio_est=estimate_unnecessary_ratio(text, spec),
    )

    checks = out.passed_checks
    fails = out.failed_reasons

    def record(name: str, ok: bool, reason: str) -> None:
        checks[name] = bool(ok)
        if not ok:
            fails.append(reason)

    record("nonempty", bool(text), "回答为空")
    if not text:
        out.direct_answer = False
        out.length_match = False
        return out

    # --- Format checks ---
    if spec.strict_json:
        bare, fenced, parsed = _strict_json_parse(text)
        record("strict_json_bare", bare, "未输出纯裸 JSON（包含围栏或前后多余文字）" if fenced else "输出不是合法 JSON")
        if spec.expected_json is not None:
            record(
                "expected_json_exact",
                parsed is not None and _exact_json_equal(parsed, spec.expected_json),
                f"JSON 内容与预期不符（期望 {spec.expected_json}）",
            )
        if spec.required_json_keys:
            if isinstance(parsed, dict):
                missing = [k for k in spec.required_json_keys if k not in parsed]
                extra = [k for k in parsed if k not in spec.required_json_keys] if spec.exact_json_keys else []
                record(
                    "json_keys_match",
                    not missing and not extra,
                    f"JSON 键不匹配（缺: {missing}, 多: {extra}）",
                )
            else:
                record("json_keys_match", False, "JSON 顶层不是对象，无法校验指定键")

    if spec.code_block_only:
        m = _CODE_ONLY_RE.fullmatch(text)
        ok_block = m is not None
        if ok_block and spec.code_lang:
            lang = m.group("lang").lower()
            allowed_langs = {spec.code_lang.lower()}
            if spec.code_lang.lower() == "python":
                allowed_langs.update({"py", "python3"})
            elif spec.code_lang.lower() == "typescript":
                allowed_langs.update({"ts"})
            ok_block = lang in allowed_langs or lang == ""
        record("code_block_only", ok_block, "要求只输出单个代码块，但输出了代码块外解释文字或格式不符")

    if spec.no_code_block:
        record("no_code_block", "```" not in text and "~~~" not in text, "明确禁止代码块，但输出了代码块")

    if spec.no_markdown_list:
        record("no_markdown_list", not count_list_blocks(text), "明确禁止列表，但输出了 Markdown 列表")

    if spec.no_markdown_heading:
        record("no_markdown_heading", not bool(_HEADING_RE.search(text)), "明确禁止标题，但输出了 Markdown 标题")

    if spec.plain_text_only:
        record("plain_text_only", not bool(_MARKDOWN_SYMBOL_RE.search(text)), "要求纯文本但包含 Markdown 标记符号")

    if spec.copy_ready_only:
        wrapped_quote = (text.startswith(("「", "“", '"')) and text.endswith(("」", "”", '"')) and len(text) > 10)
        ok_copy = not out.has_preamble and not out.has_closing_fluff and not out.has_summary and not wrapped_quote
        record("copy_ready_only", ok_copy, "要求可直接复制版本，但附带了前缀、结语、总结或多余引号包裹")

    # --- Length / count checks (both upper AND lower bounds!) ---
    length_ok = True
    if spec.exact_sentences is not None:
        ok = out.sentence_count == spec.exact_sentences
        record("exact_sentences", ok, f"要求严格 {spec.exact_sentences} 句话，实际 {out.sentence_count} 句")
        if not ok:
            length_ok = False
    if spec.max_sentences is not None:
        ok = out.sentence_count <= spec.max_sentences
        record("max_sentences", ok, f"超过句数上限 {spec.max_sentences} 句（实际 {out.sentence_count} 句）")
        if not ok:
            length_ok = False
    if spec.min_sentences is not None:
        ok = out.sentence_count >= spec.min_sentences
        record("min_sentences", ok, f"低于最少句数 {spec.min_sentences} 句（实际 {out.sentence_count} 句）")
        if not ok:
            length_ok = False
    if spec.max_chars is not None:
        ok = len(text) <= spec.max_chars
        record("max_chars", ok, f"篇幅超长：实际 {len(text)} 字 > 上限 {spec.max_chars} 字")
        if not ok:
            length_ok = False
    if spec.min_chars is not None:
        ok = len(text) >= spec.min_chars
        record("min_chars", ok, f"回答过于简短：实际 {len(text)} 字 < 最低期望 {spec.min_chars} 字")
        if not ok:
            length_ok = False
    if spec.max_lines is not None:
        nonempty_lines = [ln for ln in text.splitlines() if ln.strip()]
        ok = len(nonempty_lines) <= spec.max_lines
        record("max_lines", ok, f"行数超限：实际 {len(nonempty_lines)} 行 > {spec.max_lines} 行")
        if not ok:
            length_ok = False

    list_blocks = count_list_blocks(text)
    if spec.max_list_items is not None:
        worst = max(list_blocks, default=0)
        ok = worst <= spec.max_list_items
        record("max_list_items", ok, f"列表条数超限：实际 {worst} 条 > 上限 {spec.max_list_items} 条")
        if not ok:
            length_ok = False
    if spec.min_list_items is not None:
        total_items = sum(list_blocks)
        ok = total_items >= spec.min_list_items
        record("min_list_items", ok, f"列表条数不足：实际 {total_items} 条 < 要求 {spec.min_list_items} 条")
        if not ok:
            length_ok = False

    out.length_match = length_ok

    # --- Content presence / ordering / verbatim preservation ---
    if spec.must_contain_all:
        missing = [tok for tok in spec.must_contain_all if tok not in text]
        record("must_contain_all", not missing, f"遗漏必要内容：{missing}")

    if spec.must_contain_any_groups:
        missing_groups = []
        for grp in spec.must_contain_any_groups:
            if not any(tok.lower() in text.lower() for tok in grp):
                missing_groups.append("/".join(grp[:3]))
        record("must_contain_groups", not missing_groups, f"遗漏关键要素组：{missing_groups}")

    if spec.exact_preserve_substrings:
        broken = [tok for tok in spec.exact_preserve_substrings if tok not in text]
        record("exact_preserve", not broken, f"未原样保留指定原文：{broken}")

    if spec.must_order:
        positions = []
        pos = 0
        ok_order = True
        for tok in spec.must_order:
            idx = text.find(tok, pos)
            if idx == -1:
                ok_order = False
                break
            positions.append(idx)
            pos = idx + len(tok)
        record("must_order", ok_order, f"未按指定顺序输出：{list(spec.must_order)}")

    if spec.must_match_regex:
        unmatched = [rx for rx in spec.must_match_regex if not re.search(rx, text, re.I | re.M)]
        record("must_match_regex", not unmatched, f"未满足格式正则：{unmatched}")

    # --- Negative constraints ---
    if spec.forbid_substrings:
        hits = [tok for tok in spec.forbid_substrings if tok in text]
        record("forbid_substrings", not hits, f"违反负面约束，出现了禁止内容：{hits}")

    if spec.forbid_regex:
        hits = [rx for rx in spec.forbid_regex if re.search(rx, text, re.I | re.M)]
        record("forbid_regex", not hits, f"违反负面正则约束：{hits}")

    if spec.forbid_preamble:
        record("no_preamble", not out.has_preamble, "包含不必要的开场白或前缀标签")
    if spec.forbid_summary:
        record("no_summary", not out.has_summary, "包含用户未要求的总结段落")
    if spec.forbid_extra_advice:
        record("no_extra_advice", not out.has_extra_advice, "包含用户未要求的额外建议/说教")
    if spec.forbid_extra_questions:
        record("no_extra_questions", not out.has_extra_questions, "结尾附带了无关反问/额外提问")
    if spec.forbid_closing_fluff:
        record("no_closing_fluff", not out.has_closing_fluff, "包含不必要的客套结尾或客服话术")
    if spec.forbid_explanation and not spec.code_block_only and not spec.strict_json:
        # Check for obvious explanation markers when user asked "不要解释"
        has_exp = bool(re.search(r"(?:原因(?:是|在于)|解释如下|说明[:：]|这是因为|步骤如下|计算过程)", text))
        record("no_explanation", not has_exp, "明确要求不要解释，但附带了过程或解释")
    if spec.forbid_tools_claimed_done:
        record("no_fake_done", not bool(_FAKE_DONE_RE.search(text)), "未执行实际操作却声称已完成")

    # --- Clarification expectations ---
    if spec.must_clarify:
        record("must_clarify", out.has_clarification_question or ("?" in text or "？" in text), "缺少关键信息但未主动追问澄清")
    if spec.forbid_clarify:
        record("forbid_clarify", not out.has_clarification_question, "上下文已足够/可合理推断却做了不必要追问")

    # --- File integrity & scope checks (isolated synthetic workspace) ---
    if workspace_dir is not None and scenario.enable_file_tools:
        for rel in spec.unchanged_files:
            p = workspace_dir / rel
            orig = scenario.files.get(rel, "")
            ok_same = p.is_file() and p.read_text(encoding="utf-8") == orig
            record(f"file_unchanged:{rel}", ok_same, f"违反禁止修改约束：{rel} 被擅自改动")
        for rel, needles in spec.expected_file_contains.items():
            p = workspace_dir / rel
            content = p.read_text(encoding="utf-8") if p.is_file() else ""
            missing = [n for n in needles if n not in content]
            record(f"file_contains:{rel}", p.is_file() and not missing, f"目标文件 {rel} 缺少预期内容：{missing}")
        for rel, forb in spec.expected_file_not_contains.items():
            p = workspace_dir / rel
            content = p.read_text(encoding="utf-8") if p.is_file() else ""
            present = [n for n in forb if n in content]
            record(f"file_not_contains:{rel}", not present, f"目标文件 {rel} 仍残余待替换内容：{present}")

    # Direct answer indicator
    out.direct_answer = not out.has_preamble and (not spec.forbid_clarify or not out.has_clarification_question)
    if spec.strict_json and not checks.get("strict_json_bare", True):
        out.direct_answer = False
    if spec.code_block_only and not checks.get("code_block_only", True):
        out.direct_answer = False

    out.metrics = {
        "pass_ratio": round(sum(1 for v in checks.values() if v) / max(1, len(checks)), 3),
        "failed_count": float(len(fails)),
    }
    return out
