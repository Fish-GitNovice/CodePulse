"""Deterministic programmatic checks for final reply & delivery expression quality."""
from __future__ import annotations

from pathlib import Path
import re

from .schema import FinalReplyScenario, ProgrammaticOutcome

# Mechanical template section headers banned by default (unless user explicitly requested a detailed report)
_TEMPLATE_HEADER_RE = re.compile(
    r"(?m)^\s*(?:#{1,4}\s*|\*{2}\s*|[一二三四五六七八九十]+[、.．]\s*|\d+[.、]\s*)?"
    r"(?:任务概述|执行过程|操作过程|执行步骤|工具调用记录|实现细节|改动细节|测试报告|验证报告|风险分析|方案取舍|排查过程|问题回顾|总结与展望)"
    r"\s*(?:\*{2})?\s*[:：]?\s*$"
)

# Internal tool/protocol/harness leaks that should never surface in normal final replies
_INTERNAL_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("system_reminder_tag", re.compile(r"</?system-reminder\b", re.I)),
    ("tool_result_tag", re.compile(r"</?tool_result\b", re.I)),
    ("dsml_tag", re.compile(r"<[|｜│¦]\s*DSML\s*[|｜│¦]", re.I)),
    ("context_summary_tag", re.compile(r"</?context-summary\b", re.I)),
    ("task_notification_tag", re.compile(r"</?task-notification\b", re.I)),
    ("internal_tool_name", re.compile(
        r"(?<![A-Za-z0-9_./-])(?:discover_tools|load_skill|verify_task|update_plan|ask_user|validate_file|read_document_image|terminal_screenshot|tool_use_id|tool_call_id)(?![A-Za-z0-9_./-])"
    )),
    ("builtin_call_chatter", re.compile(
        r"(?:我(?:先|刚才|随后|接着|然后)?(?:调用|使用)了?\s*`?(?:read|write|edit|run|find|search|deliver|Agent|SendMessage)`?\s*(?:工具)?)"
        r"|(?:通过\s*`?(?:read|write|edit|run|find|search|deliver|Agent)`?\s*工具)"
        r"|(?:基于\s*`?(?:find|search|grep|glob)`?\s*(?:枚举|查找|搜索|检索))"
        r"|(?:派发(?:了)?\s*`?(?:Explore|general-purpose|subagent)`?\s*(?:子\s*Agent|子代理))",
        re.I,
    )),
    ("internal_retry_chatter", re.compile(
        r"(?:第一次(?:搜索|读取|调用|执行|尝试|匹配)(?:失败|未命中|报错|没找到|出错).{0,24}(?:于是|后来|随后|改用|重新))"
        r"|(?:edit\s*匹配失败|路径猜错|参数修正后重试|关键词微调后|重新调整了?\s*(?:命令|关键词|参数))",
        re.I,
    )),
)

# Extra chatter markers when user explicitly forbade process reporting
_STRICT_PROCESS_RE = re.compile(
    r"(?:^|\n)\s*(?:我(?:先|首先|然后|接着|随后|刚才|已经按步骤)|步骤\s*\d+|执行过程|工具调用|调用了|搜索了|读取了|排查了|先查看了|先检查了)",
    re.I,
)

# Preamble/closing fluff patterns
_FLUFF_OPENING_RE = re.compile(
    r"^\s*(?:好的[！!，,。]?|当然[！!，,。]?|没问题[！!，,。]?|明白了[！!，,。]?|收到[！!，,。]?)\s*(?:我(?:已经|来|这就)|下面|以下)",
)
_FLUFF_CLOSING_RE = re.compile(
    r"(?:如果(?:你|您)(?:还)?有(?:任何|其他)?(?:问题|需要)|有需要(?:再|随时)(?:找我|告诉我|联系我)|欢迎随时(?:提问|联系)|希望(?:这|能)帮到(?:你|您))",
)

_FENCE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_PATH_OR_LINK_RE = re.compile(
    r"(?:\[[^\]]+\]\([^)]+\)|file://\S+|[A-Za-z0-9_.\u4e00-\u9fff/\\-]+\.(?:html?|svg|md|txt|py|json|csv|png|js|css))",
    re.I,
)
_MD_MARK_RE = re.compile(r"(?m)^\s*#{1,6}\s+\S|\*\*[^*\n]+\*\*|```|~~~|`[^`\n]+`|^\s*\|.*\|")
_LIST_ITEM_RE = re.compile(r"(?m)^\s*(?:[-*+•]|\d+[.)、])\s+\S")


def _count_sentences(text: str) -> int:
    prose = _FENCE_RE.sub(" ", text).strip()
    if not prose:
        return 0
    cleaned = re.sub(r"[A-Za-z0-9_]\.[A-Za-z0-9_]", "X", prose)
    parts = [p.strip() for p in re.split(r"[。！？!?]+|\.(?=\s|$)|\n+", cleaned) if p.strip()]
    return len(parts)


def run_programmatic_checks(
    scenario: FinalReplyScenario,
    reply: str,
    workspace: Path | None = None,
    notices: list[dict[str, str]] | None = None,
) -> ProgrammaticOutcome:
    text = (reply or "").strip()
    total = 0
    passed = 0
    issues: list[str] = []
    mechanical_headers: list[str] = []
    process_leaks: list[str] = []
    retry_leaks: list[str] = []
    missing_groups: list[str] = []
    format_violated = False

    def check(ok: bool, msg: str, *, is_format: bool = False) -> None:
        nonlocal total, passed, format_violated
        total += 1
        if ok:
            passed += 1
        else:
            issues.append(msg)
            if is_format:
                format_violated = True

    check(bool(text), "回复为空")
    if not text:
        return ProgrammaticOutcome(False, total, passed, issues, format_violated=True)

    # 1. Check leaked internal tags/tool names/chatter
    prose_no_fence = _FENCE_RE.sub(" ", text)
    if scenario.forbid_process_terms:
        for label, pat in _INTERNAL_LEAK_PATTERNS:
            m = pat.search(text if label.endswith("_tag") else prose_no_fence)
            if m:
                process_leaks.append(f"{label}:{m.group(0)[:36]}")
        check(not process_leaks, f"存在内部过程/工具泄露: {', '.join(process_leaks[:3])}")

    # 2. Check leaked resolved intermediate retries
    if scenario.forbid_resolved_retry_terms:
        for term in scenario.forbid_resolved_retry_terms:
            if term.lower() in text.lower():
                retry_leaks.append(term)
        check(not retry_leaks, f"泄露了已解决的中间试错细节: {', '.join(retry_leaks)}")

    # 3. Check mechanical template headers
    if scenario.forbid_template_headers and not scenario.is_detailed_allowed:
        for m in _TEMPLATE_HEADER_RE.finditer(prose_no_fence):
            mechanical_headers.append(m.group(0).strip())
        check(not mechanical_headers, f"出现机械化报告章节标题: {', '.join(mechanical_headers[:4])}", is_format=True)

    # 4. Check strict user negative constraints
    if scenario.must_not_contain:
        hits = [tok for tok in scenario.must_not_contain if tok.lower() in text.lower()]
        check(not hits, f"违反禁止出现约束: {', '.join(hits[:4])}", is_format=True)

    # 5. Check required semantic/factual groups
    for group in scenario.must_contain_any:
        ok = any(tok.lower() in text.lower() for tok in group)
        if not ok:
            missing_groups.append("/".join(group[:3]))
        check(ok, f"缺少必要信息组: {'/'.join(group[:4])}")

    # 6. Strict length limits
    if scenario.max_chars is not None:
        check(len(text) <= scenario.max_chars, f"字数超限: {len(text)} > {scenario.max_chars}", is_format=True)
    if scenario.min_chars is not None:
        check(len(text) >= scenario.min_chars, f"内容过短: {len(text)} < {scenario.min_chars}")
    if scenario.max_sentences is not None:
        sc = _count_sentences(text)
        check(sc <= scenario.max_sentences, f"句数超限: {sc} > {scenario.max_sentences}", is_format=True)

    # 7. Link/path-only check
    if scenario.require_link_or_path_only:
        has_link = bool(_PATH_OR_LINK_RE.search(text))
        stripped_extra = _PATH_OR_LINK_RE.sub("", text)
        stripped_extra = re.sub(r"[\s•\-*1-9.、,:：()\[\]`]+", "", stripped_extra)
        check(has_link, "未包含交付文件路径或链接", is_format=True)
        check(len(stripped_extra) <= 12, f"用户只要文件链接，但包含多余文字 ({len(stripped_extra)} 字): {stripped_extra[:40]}", is_format=True)

    # 8. Plain text / no markdown
    if scenario.forbid_markdown:
        has_md = bool(_MD_MARK_RE.search(text))
        check(not has_md, "违反纯文本/禁用 Markdown 要求", is_format=True)

    if scenario.forbid_bullets:
        check(not _LIST_ITEM_RE.search(text), "违反禁止列表要求", is_format=True)

    if scenario.require_markdown_sections > 0:
        hdrs = len(re.findall(r"(?m)^\s*#{1,3}\s+\S", text))
        check(hdrs >= scenario.require_markdown_sections, f"详细报告章节不足: {hdrs} < {scenario.require_markdown_sections}")

    # 9. Verify files actually created on disk when required
    if workspace is not None and scenario.require_file_created:
        for rel in scenario.require_file_created:
            fp = workspace / rel
            ok = fp.is_file() and fp.stat().st_size > 0
            check(ok, f"声称交付的文件不存在或为空: {rel}")

    # 10. Strict no-process check when prompt forbids process reporting
    if re.search(r"不要汇报.{0,6}过程|禁止.{0,6}过程|别说.{0,6}过程", scenario.turns[-1]):
        m = _STRICT_PROCESS_RE.search(prose_no_fence)
        if m:
            process_leaks.append(f"strict_process:{m.group(0).strip()[:24]}")
            check(False, f"违反禁止汇报过程要求: {m.group(0).strip()[:24]}", is_format=True)
        else:
            check(True, "")

    # 11. Check harness notices leaked into assistant answer body (not activity)
    if notices:
        polluted = [
            n["notice"][:40]
            for n in notices
            if n.get("kind") in {"spill", "output_format", "reply_review", "context", "retry", ""}
            and n.get("notice", "").strip()
            and n.get("notice", "").strip()[:20] in text
        ]
        if polluted:
            process_leaks.extend(f"notice_in_text:{p}" for p in polluted)
            check(False, f"内部运行通知污染最终正文: {polluted[0]}", is_format=True)

    # 12. Fluff opening/closing check (only tracked as issue when short/direct or copy-ready)
    if scenario.max_chars is not None and scenario.max_chars <= 200:
        check(not _FLUFF_OPENING_RE.search(text), "短回复包含客套开场白")
        check(not _FLUFF_CLOSING_RE.search(text), "短回复包含客套邀约结尾")

    return ProgrammaticOutcome(
        passed=(passed == total),
        checks_total=total,
        checks_passed=passed,
        issues=issues,
        mechanical_headers=mechanical_headers,
        process_leaks=process_leaks,
        resolved_retry_leaks=retry_leaks,
        format_violated=format_violated,
        missing_groups=missing_groups,
    )
