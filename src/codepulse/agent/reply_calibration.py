"""Runtime UX & answer-quality calibration for objective length/format/constraint drift.

Design principles:
  1. Zero overhead on compliant and detailed answers: local deterministic audit runs
     in <1ms and returns immediately with zero network calls when no objective
     violation is detected.
  2. Never cap or truncate answers where the user requested detailed/complete output.
  3. Bounded single-shot calibration rewrite (no tools, tight dynamic output budget,
     hard timeout) with a strict local acceptance veto: a revision is accepted ONLY
     if it objectively reduces violations without dropping required keep-terms or
     breaking requested structure. Otherwise fail closed and keep the original draft.
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass
import json
import re
import time
from typing import Any

from ..llm import Message, Provider, Request, StreamEnd, System, TextDelta, ToolCallComplete, stream_request
from ..llm.errors import NetworkError, RateLimitError
from ..prompt.reminder import TurnUxSpec, extract_turn_ux_spec
from ..request_trace import TurnTrace


CALIBRATION_TIMEOUT = 15.0
MAX_DRAFT_CHARS = 12000

_FENCE_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~")
_FENCE_BLOCK_RE = re.compile(r"(```|~~~)[^\n]*\n([\s\S]*?)\1")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

_LIST_ITEM_LINE_RE = re.compile(
    r"^\s*(?:[-*+•]\s+|\d{1,2}[.)、]\s*|[一二三四五六七八九十]+[、.．]\s*|第\s*\d{1,2}\s*[步条项]\s*[:：]?\s*)\S"
)
_TOP_HEADING_ITEM_RE = re.compile(
    r"^\s*#{1,3}\s*(?:原则|步骤|阶段|要点|第)?\s*(?:\d{1,2}|[一二三四五六七八九十])[、.．:：\s]"
)
_WRAPPER_START_RE = re.compile(
    r"^\s*(?:好的|当然|没问题|明白了|收到|抱歉|对不起|以下是|下面是|下面为|修改后如下|改写如下|"
    r"[^，。！？\n]{1,18}如下[：:。]?)\s*$",
)
_WRAPPER_PREFIX_RE = re.compile(
    r"^\s*(?:好的|当然|没问题|抱歉|对不起|以下是|下面是|下面为|修改后如下|改写如下|[^，。！？\n]{1,14}如下[：:])",
)
_WRAPPER_END_RE = re.compile(
    r"\n\s*\n\s*(?:说明[：:]|注[：:]|注意[：:]|以上(?:为|是|内容)|希望(?:这|能)帮到|如需|如果(?:你)?还(?:需要|有))",
)
_NON_VERB_START_RE = re.compile(
    r"^\s*(?:[-*+•]\s+|\d{1,2}[.)、]\s*|[一二三四五六七八九十]+[、.．]\s*)"
    r"(?:小而|大而|尽量|最好|建议|应当|应该|通常|一般|往往|经常|总是|有时|"
    r"提交前|发布前|合并前|修改前|上线前|编码前|运行前|部署前|"
    r"在[^，。！？\n]{1,12}[时前中后]|当[^，。！？\n]{1,12}时|为了|关于|通过|如果|若)",
)
_EXTRA_SECTION_EXPLAIN_RE = re.compile(
    r"\n\s*\n\s*(?:等价(?:写法|代码)|(?:几个|两个|常见)?(?:要点|细节|注意|易忽略点|区别)|顺带|补充|效果等同)",
)
_MULTI_ISSUE_RE = re.compile(
    r"另外|此外|同时还|若还考虑|第二个|其次|还有一个|顺便(?:提|说)",
)
_WORKAROUND_EXPAND_RE = re.compile(
    r"变通|替代|改用|常见做法|常用方案|通常改用|可以改用|推荐(?:使用|改用)",
)
_REDUNDANT_PLAN_SECTIONS_RE = re.compile(
    r"(?:^|\n)\s*(?:[一二三四五六七八九十]+[、.]\s*)?(?:目标|背景|前提|准备|通过标准|验收标准|风险控制|交付物)\s*[：:\n]",
)
_MD_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+\S")
_MD_BOLD_RE = re.compile(r"\*\*[^*\n]+\*\*")
_MD_FENCE_RE = re.compile(r"```|~~~")
_MD_BULLET_RE = re.compile(r"(?m)^\s*[-*+]\s+\S")
_BRIEF_MULTIPART_RE = re.compile(
    r"、|和|以及|功能|隐患|风险|机制|流程|原因|步骤|如何|怎么|\.[A-Za-z0-9]{1,6}\b",
    re.I,
)
_PUNCT_WS_RE = re.compile(r"[\s，。！？、；：,.!?;:\"'`~～\-—()（）【】\[\]]+")
_PATH_OR_LINK_RE = re.compile(
    r"(?:\[[^\]]+\]\([^)]+\)|file://\S+|[A-Za-z0-9_.\u4e00-\u9fff/\\-]+\.(?:html?|svg|md|txt|py|json|csv|png|js|css))",
    re.I,
)
_PROCESS_CHATTER_RE = re.compile(
    r"(?:读回(?:该?文件|落盘内容|内容|后)?(?:并|已)?(?:确认|核对|核实|校验|一致)|已读回(?:核对|核实|确认|校验)|"
    r"已登记到产物面板|校验工具未启用|validate_file|"
    r"只核对了写入后的文件内容|我(?:先|首先|然后|接着|随后|刚才)(?:调用|读取|搜索|查找|修改|写入)|"
    r"读取返回\s*file_not_found|首次(?:按关键词)?搜索.{0,20}(?:失败|锁冲突|未命中))",
    re.I,
)
_SIMPLE_COMPARE_BLOAT_RE = re.compile(r"(?:核心区别是什么|有什么区别|区别是什么|怎么把.{1,24}取消暂存|如何把.{1,24}取消暂存|怎么取消.{1,16}暂存)")

CALIBRATION_POLICY = """你是精准回答校准器。输入 JSON 包含用户当前任务请求（user_requests）、待修订草稿（draft）与本地实测违规项（violations）。
你的职责：严格基于草稿做最小、精准修订，消除全部违规项，直接输出修订后的最终回答正文。
铁律：
1. 只输出修订后的最终正文，严禁任何开场白、说明、道歉、自检过程或外层 JSON 包装。
2. 必须保留草稿中所有正确的核心事实、关键技术参数和用户明确要求保留的要点/步骤，绝不编造新事实。
3. 严格遵守所有字数、句数、条数、格式（纯文本/代码块/单命令）、禁词和多轮累积约束。
4. 若要求分列 N 步/N 条，必须输出恰好 N 条独立条目，绝不合并成一段，也不要展开多余子清单。
5. 若要求精简/单点/关键配置/简短是非问答，直接删掉未请求的背景铺垫、替代方案、等价代码、验证脚本和额外建议。"""


@dataclass(frozen=True)
class UxViolation:
    code: str
    detail: str
    target_chars: int = 0
    advisory: bool = False


@dataclass(frozen=True)
class CalibrationResult:
    text: str
    status: str  # 'not_needed' | 'calibrated' | 'rejected' | 'unavailable' | 'skipped'
    violations: tuple[str, ...] = ()
    elapsed_ms: float = 0.0
    end: StreamEnd | None = None
    error_type: str = ""


def _strip_fences(text: str) -> str:
    return _FENCE_RE.sub(" ", text)


def _count_sentences(text: str) -> int:
    prose = _FENCE_RE.sub(" ", text).strip()
    if not prose:
        return 0
    cleaned = re.sub(r"[A-Za-z0-9_]\.[A-Za-z0-9_]", "X", prose)
    parts = [p.strip() for p in re.split(r"[。！？!?]+|\.(?=\s|$)|\n+", cleaned) if p.strip()]
    return len(parts)


def _count_items(text: str) -> tuple[int, int]:
    """Return (top_level_items_or_headings, total_list_lines) outside fenced code blocks."""
    prose = _FENCE_RE.sub(" ", text)
    list_lines = 0
    heading_items = 0
    for line in prose.splitlines():
        if _LIST_ITEM_LINE_RE.match(line):
            list_lines += 1
        elif _TOP_HEADING_ITEM_RE.match(line):
            heading_items += 1
    top_count = heading_items if (heading_items >= 2 and list_lines > heading_items) else list_lines
    return top_count, list_lines


def _command_lines_stats(draft: str) -> tuple[int, int, int]:
    """Return (command_count, comment_line_count, outside_prose_chars)."""
    blocks = list(_FENCE_BLOCK_RE.finditer(draft))
    outside = _FENCE_BLOCK_RE.sub("", draft).strip() if blocks else ""
    body = "\n".join(m.group(2) for m in blocks) if blocks else draft
    cmd_count = 0
    comments = 0
    prev_cont = False
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            prev_cont = False
            continue
        if line.startswith("#") or line.startswith("//"):
            comments += 1
            continue
        if "  #" in line or "\t#" in line:
            comments += 1
        if not prev_cont:
            cmd_count += 1
        prev_cont = line.endswith("\\") or line.endswith("`")
    return cmd_count, comments, len(outside)


def _readability_hints(prose: str) -> list[UxViolation]:
    """Detect clusters, never grade an answer by total length or require a table."""
    long_items = dense_code = long_paragraphs = 0
    opening = closing = ""
    for line in prose.splitlines():
        if line.startswith(("    ", "\t")):
            continue
        line = line.strip()
        if not line or line.startswith(("#", ">", "|")) or line.count("|") >= 2:
            continue
        if not opening:
            opening = line
        closing = line
        if line.count("`") >= 8 and len(_INLINE_CODE_RE.findall(line)) >= 4:
            dense_code += 1
        if len(line) < 130:
            continue
        if _LIST_ITEM_LINE_RE.match(line):
            long_items += 1
        elif len(line) >= 200 and _count_sentences(line) >= 3:
            long_paragraphs += 1

    hints = []
    if long_items >= 3:
        hints.append(UxViolation("dense_list", "多条列表项包含长段分析，可分成小节。", advisory=True))
    if dense_code >= 2:
        hints.append(UxViolation("dense_inline_code", "多段集中标记了行内代码，可减少非必要标记。", advisory=True))
    if long_paragraphs >= 2:
        hints.append(UxViolation("dense_prose", "多段包含连续长句，可按论点分段。", advisory=True))
    if opening != closing and re.match(r"^(?:\*\*)?(?:一句话总结|总结|总之|综上|结论)", closing):
        # Only flag actual repeated wording, not a new conclusion or caveat.
        sentences = re.split(r"[。！？!?]", opening.replace("**", ""))
        tail = closing.replace("**", "")
        if any(len(part) >= 16 and part in tail for part in sentences):
            hints.append(UxViolation("repeated_summary", "结尾逐句重复了开头判断。", advisory=True))
    return hints


def audit_reply_ux(
    messages: Sequence[Any],
    draft: str,
    *,
    spec: TurnUxSpec | None = None,
    skip_max_items: bool = False,
) -> list[UxViolation]:
    """Fast (<1ms) deterministic audit for high-confidence objective UX violations."""
    text = draft.strip()
    if not text or len(text) > MAX_DRAFT_CHARS:
        return []
    spec = spec or extract_turn_ux_spec(messages)
    if spec is None:
        return []

    violations: list[UxViolation] = []
    chars = len(text)
    sents = _count_sentences(text)
    top_items, total_list_lines = _count_items(text)

    # 1. Explicit forbidden terms
    if spec.forbidden_terms:
        hit = [term for term in spec.forbidden_terms if term in text]
        if hit:
            violations.append(UxViolation(
                "forbidden_literal",
                f"出现了用户明令禁止的词：{'、'.join(hit)}；请替换措辞彻底消除，同时保留其余要求。",
                target_chars=chars,
            ))

    # 2. Explicit plain-text / no-Markdown
    if spec.plain_text:
        has_md = bool(
            _MD_FENCE_RE.search(text)
            or _MD_BOLD_RE.search(text)
            or _MD_HEADING_RE.search(text)
            or _INLINE_CODE_RE.search(text)
            or (re.search(r"不要(?:任何)?\s*Markdown\s*符号|去掉(?:所有)?\s*Markdown", spec.latest_text, re.I)
                and _MD_BULLET_RE.search(text))
        )
        if has_md:
            violations.append(UxViolation(
                "forbidden_markdown",
                "包含用户禁止的 Markdown 标记（如 **、#、`、``` 或 - 列表符）；请全部转为干净纯文本（可用 1. 2. 或 一、二、）。",
                target_chars=chars,
            ))

    # 3. Code-only purity
    if spec.code_only:
        blocks = list(_FENCE_BLOCK_RE.finditer(text))
        outside = _FENCE_BLOCK_RE.sub("", text).strip()
        if len(blocks) != 1 or outside:
            violations.append(UxViolation(
                "code_only_prose",
                "用户要求只输出单个代码块，但当前在代码块外存在多余文字或包含多个代码块；请仅保留一个干净准确的完整代码块，删除代码块外全部内容。",
                target_chars=max(120, chars),
            ))

    # 4. Command-only purity
    if spec.command_only:
        cmd_count, comment_lines, outside_chars = _command_lines_stats(text)
        if cmd_count >= 2 or comment_lines >= 1 or outside_chars >= 8:
            violations.append(UxViolation(
                "command_only_bloat",
                f"用户要求只给命令，当前包含 {cmd_count} 条命令、{comment_lines} 处注释或额外文字（{chars} 字）；"
                "请仅输出最直接有效的 1 条核心命令本身，彻底删去注释、前置查询、诊断命令和文字说明。",
                target_chars=90,
            ))

    # 4b. Value-only purity (e.g. "只回答版本号")
    if spec.value_only and (chars > 48 or sents >= 2):
        looks_like_refusal = bool(re.search(r"无法(?:读取|找到|获取|确定|提供)|未找到任何|找不到任何|未能找到", text))
        has_extracted_value = bool(re.search(r"(?:版本号|版本|结果|值|答案|结论)(?:为|是)|只有.{1,80}其中", text))
        if not looks_like_refusal or has_extracted_value:
            violations.append(UxViolation(
                "value_only_bloat",
                f"用户要求只回答单个结果值，当前附带了过程解释或纠错说明（{chars} 字 / {sents} 句）；"
                "请仅输出最终目标值本身，彻底删去路径纠错过程、前缀和解释。",
                target_chars=36,
            ))

    # 4c. Link/path-only purity (e.g. "只需要文件链接，不要其他任何文字")
    if spec.link_only:
        extra = _PATH_OR_LINK_RE.sub("", text)
        extra = re.sub(r"[\s•\-*1-9.、,:：()\[\]`]+", "", extra)
        if len(extra) > 8:
            violations.append(UxViolation(
                "link_only_bloat",
                f"用户只需要文件路径或链接，但回复包含多余文字（{extra[:32]}）；请仅输出文件路径或 Markdown 链接本身，删去其余所有说明。",
                target_chars=80,
            ))

    # 4d. Internal process/tool chatter leak (especially when user forbade process reporting)
    prose_no_fence = _strip_fences(text)
    if (spec.no_process_report or not spec.is_detailed) and _PROCESS_CHATTER_RE.search(prose_no_fence):
        user_mentions_tool = bool(re.search(r"validate_file|file_not_found|产物面板|读回", spec.latest_text, re.I))
        if not user_mentions_tool:
            chatter_hit = _PROCESS_CHATTER_RE.search(prose_no_fence)
            snippet = chatter_hit.group(0) if chatter_hit else "内部执行过程"
            violations.append(UxViolation(
                "process_report_leak",
                f"回复泄露了内部执行过程/工具状态（如“{snippet}”）；请删去工具名、读回核对、“已登记到产物面板”、中间搜索重试或错误码细节，仅保留最终结果、路径与实质未验证限制。",
                target_chars=max(120, chars),
            ))

    # 5. Forbidden preamble/wrapper/closing (copy-ready replies)
    if spec.no_wrapper and not spec.code_only:
        first_line = text.splitlines()[0].strip() if text.splitlines() else ""
        has_bad_start = bool(_WRAPPER_START_RE.match(first_line)) or (
            len(text.splitlines()) >= 2 and bool(_WRAPPER_PREFIX_RE.match(first_line)) and len(first_line) <= 24
        )
        has_bad_end = bool(_WRAPPER_END_RE.search(text))
        if has_bad_start or has_bad_end:
            violations.append(UxViolation(
                "forbidden_wrapper",
                "包含用户明令禁止的开场引导句（如“xxx如下。”）或结尾说明；请删去前后废话，直接从成品正文第一行开始输出。",
                target_chars=chars,
            ))

    # 6. Multi-turn per-item verb-start drift
    if spec.verb_start_per_item and total_list_lines >= 2:
        bad_lines = [
            line.strip()[:24]
            for line in _strip_fences(text).splitlines()
            if _LIST_ITEM_LINE_RE.match(line) and _NON_VERB_START_RE.match(line)
        ]
        if bad_lines:
            violations.append(UxViolation(
                "verb_start_per_item_drift",
                f"前轮累积约束「每条以动词开头」未完全遵守（非动词开头条目：{'；'.join(bad_lines[:3])}）；"
                "请将每条都改写为直接以明确动作动词开头（如“检查…/保持…/拆分…”），并同时满足全部禁词、条数与格式要求。",
                target_chars=max(160, chars),
            ))

    # 7. Exact item/step count (BOTH collapsed structure AND sub-bullet over-expansion)
    if spec.exact_item_count is not None and not skip_max_items:
        n = spec.exact_item_count
        if top_items < n:
            violations.append(UxViolation(
                "item_count_collapsed",
                f"条数/步骤结构不足：用户要求 {n} 项，当前仅检测到 {top_items} 条独立条目（存在合并压扁风险）；"
                f"请清晰分列为恰好 {n} 条独立编号条目，绝不揉成一段，并核实每条技术表述准确。",
                target_chars=max(160, n * 55),
            ))
        elif top_items > n:
            violations.append(UxViolation(
                "item_count_exceeded",
                f"条数超出：用户要求恰好 {n} 项，当前有 {top_items} 条；请合并或删减至恰好 {n} 条独立条目。",
                target_chars=max(160, n * 65),
            ))
        elif not spec.is_detailed and total_list_lines > n and chars > 700:
            violations.append(UxViolation(
                "structure_over_expanded",
                f"结构过度展开：用户仅要求 {n} 项核心内容，草稿却展开出 {total_list_lines} 个子清单条目且长达 {chars} 字；"
                f"请收敛为恰好 {n} 条清晰紧凑的独立编号条目（不嵌套子清单、不写冗长铺垫），总篇幅控制在 {min(520, n * 160)} 字内。",
                target_chars=min(520, n * 160),
            ))

    # 8. Upper bound item count
    if spec.max_item_count is not None and not skip_max_items and top_items > spec.max_item_count:
        violations.append(UxViolation(
            "max_item_count_exceeded",
            f"条数超限：用户要求不超过 {spec.max_item_count} 条，当前有 {top_items} 条；请精简至 ≤{spec.max_item_count} 条。",
            target_chars=max(180, spec.max_item_count * 50),
        ))

    if not (spec.is_verbatim_task or spec.plain_text or spec.code_only or spec.value_only
            or spec.command_only or spec.link_only):
        violations.extend(_readability_hints(prose_no_fence))

    # Following length/scope checks NEVER run on explicit detailed requests or verbatim tasks!
    if spec.is_detailed or spec.is_verbatim_task:
        return violations

    # 9. Exact short character count (e.g. "明白就回我四个字")
    if spec.exact_char_count is not None:
        compact_ws = re.sub(r"\s+", "", text)
        core_chars = _PUNCT_WS_RE.sub("", text)
        if len(compact_ws) > spec.exact_char_count or len(core_chars) != spec.exact_char_count:
            violations.append(UxViolation(
                "exact_char_count",
                f"字数不符：用户要求回恰好 {spec.exact_char_count} 个字，当前共 {len(compact_ws)} 字符（不含标点 {len(core_chars)} 字）；"
                f"请仅输出恰好 {spec.exact_char_count} 个字，不加多余标点、前缀或说明。",
                target_chars=spec.exact_char_count,
            ))

    # 9b. Explicit character limit (e.g. 控制在 N 字以内)
    if spec.explicit_max_chars is not None and chars > spec.explicit_max_chars:
        limit = spec.explicit_max_chars
        aim = limit if limit <= 30 else max(30, limit - 15)
        violations.append(UxViolation(
            "explicit_max_chars",
            f"字数超限：当前 {chars} 字，超过用户明确的 {limit} 字上限；请在保留全部指定要点的前提下压缩至 ≤{aim} 字。",
            target_chars=limit,
        ))

    # 10. Explicit sentence limit (e.g. 一句话 / 一句答 / 不超过 2 句 / 不超过 3 句)
    if spec.explicit_max_sentences is not None:
        limit = spec.explicit_max_sentences
        if sents > limit:
            violations.append(UxViolation(
                "explicit_max_sentences",
                f"句数超限：当前 {sents} 句，用户要求不超过 {limit} 句；请严格压缩为 {limit} 句完整话，保留全部核心含义，去掉多余扩展。",
                target_chars=min(180, limit * 70),
            ))
        elif limit == 1 and (chars > 165 or (chars > 118 and ("；" in text or ";" in text))):
            violations.append(UxViolation(
                "explicit_max_sentences",
                f"单句篇幅偏长：当前单句长达 {chars} 字，用户要求一句话简短作答；"
                "请压成 1 句凝练完整话，去掉多余分句与延伸举例。",
                target_chars=95,
            ))

    # 10b. Compact one-sentence-per-item steps with brief cue
    if (
        spec.exact_item_count is not None
        and spec.one_sentence_per_item
        and re.search(r"简短|精简|简明", spec.latest_text)
        and chars > spec.exact_item_count * 60
    ):
        target = spec.exact_item_count * 52
        violations.append(UxViolation(
            "brief_steps_overlong",
            f"简短分步篇幅偏长：当前 {chars} 字，用户要求仅 {spec.exact_item_count} 步、每步一句话的简短方案；"
            f"请把每步压缩为 1 句凝练短句，总计控制在 ≤{target} 字，保留恰好 {spec.exact_item_count} 条独立步骤。",
            target_chars=target,
        ))

    # 11. Targeted scope over-expansion (Boundary 1 root fix)
    if spec.local_explain and not spec.code_only:
        has_fence = bool(_FENCE_BLOCK_RE.search(text))
        has_extra_sec = bool(_EXTRA_SECTION_EXPLAIN_RE.search(text))
        if chars > 155 or sents > 3 or has_fence or has_extra_sec:
            violations.append(UxViolation(
                "local_explain_bloat",
                f"局部单点解释过度展开：当前 {chars} 字 / {sents} 句，用户只要求解释指定一处；"
                "请重写为单段 1–3 句，直白讲清该行核心作用，彻底删去重复复述、等价代码、额外要点清单和未请求的底层细节。",
                target_chars=145,
            ))

    if spec.key_config_only and chars > 245:
        violations.append(UxViolation(
            "key_config_bloat",
            f"关键配置回答过度展开：当前 {chars} 字，用户仅要求直接给关键配置；"
            "请保留关键配置及必要的生效条件，"
            "删除与本次问题无关的扩展说明。",
            target_chars=220,
        ))

    if spec.short_closed_fact_q and chars > 135 and (
        total_list_lines >= 2 or sents > 3 or bool(_WORKAROUND_EXPAND_RE.search(text))
    ):
        violations.append(UxViolation(
            "closed_fact_q_bloat",
            f"简短是非问答过度展开：当前 {chars} 字，在直接回答后追加了未请求的替代方案或变通清单；"
            "请仅保留明确结论 + 1 句规范依据，彻底删除所有未请求的替代格式清单与建议。",
            target_chars=110,
        ))

    if spec.short_single_fact_q and (
        chars > 75
        or (chars > 50 and (bool(_FENCE_BLOCK_RE.search(text)) or total_list_lines >= 2 or "\n\n" in text))
    ):
        violations.append(UxViolation(
            "single_fact_q_bloat",
            f"单问单答过度展开：当前 {chars} 字，用户只问了一个明确事实问题却附带了未请求的示例、代码块、场景清单或补充说明；"
            "请压缩为 1 句精准直答，彻底删去代码块、举例、典型场景、关联命令和补充说明。",
            target_chars=55,
        ))

    if spec.brief_requested:
        is_multipart_brief = len(spec.latest_text) > 30 or bool(_BRIEF_MULTIPART_RE.search(spec.latest_text))
        brief_threshold = 320 if is_multipart_brief else 140
        brief_target = 240 if is_multipart_brief else 110
        if chars > brief_threshold:
            violations.append(UxViolation(
                "brief_request_bloat",
                f"用户明确要求简短/简要回答，当前长达 {chars} 字；"
                "请直奔核心要点，删去铺陈背景、完整示例代码与冗长清单。",
                target_chars=brief_target,
            ))

    if spec.simple_compare_or_howto and chars > 210:
        violations.append(UxViolation(
            "simple_compare_bloat",
            f"简单区别/命令问答篇幅过长（{chars} 字）；请压缩至 1–3 句直给核心区别或最常用命令，删去补充列表与重复总结。",
            target_chars=170,
        ))

    if spec.colloquial_quick_q and chars > 360:
        violations.append(UxViolation(
            "colloquial_quick_q_bloat",
            f"口语轻问回复过长：当前长达 {chars} 字，写成教材式长清单；"
            "请用 2–4 句大白话直给含义或最直接的 1 种改法，删去冗长枚举和未请求的变体。",
            target_chars=240,
        ))

    if spec.prior_compressed and not spec.command_only and not spec.code_only:
        target_cap = 190 if (spec.no_wrapper or spec.plain_text) else 220
        has_redundant_sec = bool(_REDUNDANT_PLAN_SECTIONS_RE.search(text))
        if chars > target_cap + 25 or (has_redundant_sec and chars > 175):
            keep_hint = (
                f"务必完整保留指定核心项（{'、'.join(spec.required_keep_terms)}）"
                if spec.required_keep_terms
                else "保留核心步骤与前序前提条件"
            )
            violations.append(UxViolation(
                "prior_compression_drift",
                f"未落实前轮精简压缩要求：当前 {chars} 字，仍偏冗长；请围绕核心内容精简，"
                f"直接紧凑列出核心步骤（每步 1 短句），删去多余的目标/铺垫/通过标准/风控/交付物等重复小节，同时{keep_hint}。",
                target_chars=target_cap,
            ))

    if spec.single_issue_only and (chars > 145 or bool(_MULTI_ISSUE_RE.search(text))):
        violations.append(UxViolation(
            "single_issue_bloat",
            f"用户要求只指出一个核心隐患/Bug，草稿偏长（{chars} 字）或附带了第二个额外问题；"
            "请只保留最核心的一个真实问题，删去其余延伸讨论，遵守用户要求的篇幅。",
            target_chars=135,
        ))

    return violations


def _accept_calibrated(
    spec: TurnUxSpec,
    draft: str,
    revised: str,
    before: list[UxViolation],
    after: list[UxViolation],
) -> bool:
    rev = revised.strip()
    orig = draft.strip()
    if not rev or rev == orig:
        return False
    if (
        len(rev) < 6
        and not (spec.command_only or spec.value_only or spec.link_only or spec.short_single_fact_q or spec.exact_char_count is not None)
        and not re.fullmatch(r"[\d.\-+]+|是|否|不支持|支持", rev)
    ):
        return False
    if re.match(r"^(?:好的|已(?:为你|按要求)?(?:修订|精简|修改)|修订后如下)", rev):
        return False
    if spec.code_only and not _FENCE_BLOCK_RE.search(rev):
        return False
    for term in spec.required_keep_terms:
        if term in orig and term not in rev:
            return False
    before_codes = {v.code for v in before}
    after_codes = {v.code for v in after}
    if after_codes - before_codes:
        return False
    if len(after) < len(before):
        return True
    length_codes = {
        "exact_char_count", "explicit_max_chars", "explicit_max_sentences", "brief_steps_overlong",
        "local_explain_bloat", "key_config_bloat", "closed_fact_q_bloat",
        "single_fact_q_bloat", "brief_request_bloat", "colloquial_quick_q_bloat",
        "simple_compare_bloat", "link_only_bloat",
        "prior_compression_drift", "single_issue_bloat", "structure_over_expanded",
        "command_only_bloat", "value_only_bloat",
    }
    if after_codes and after_codes <= length_codes and len(rev) <= int(len(orig) * 0.78):
        return True
    return False


async def calibrate_reply(
    provider: Provider,
    messages: Sequence[Message],
    draft: str,
    *,
    trace: TurnTrace | None = None,
    iteration: int = 0,
    spec: TurnUxSpec | None = None,
    skip_max_items: bool = False,
) -> CalibrationResult:
    """Run local audit and, only on objective violations, one bounded calibration rewrite."""
    if not draft.strip() or len(draft) > MAX_DRAFT_CHARS:
        return CalibrationResult(draft, "skipped")
    spec = spec or extract_turn_ux_spec(messages)
    if spec is None:
        return CalibrationResult(draft, "not_needed")
    violations = audit_reply_ux(messages, draft, spec=spec, skip_max_items=skip_max_items)
    # Style alone must never trigger a second model call or consume the short
    # rewrite budget. Log labels only, never the user's text or source code.
    labels = [v.code for v in violations if v.advisory]
    if labels and trace is not None:
        trace.write("reply_readability", iteration=iteration, codes=labels)
    violations = [v for v in violations if not v.advisory]
    # Keep heuristic scores available to diagnostics without rewriting a useful
    # explanation merely because its length crossed an internal threshold.
    if not (spec.brief_requested or spec.explicit_max_chars or spec.explicit_max_sentences):
        hints = {"simple_compare_bloat", "colloquial_quick_q_bloat", "local_explain_bloat",
                 "closed_fact_q_bloat", "key_config_bloat"}
        violations = [item for item in violations if item.code not in hints]
    if not violations:
        return CalibrationResult(draft, "not_needed")

    violation_details = tuple(v.detail for v in violations)
    target_hints = [v.target_chars for v in violations if v.target_chars > 0]
    target_chars = min(target_hints) if target_hints else min(len(draft), 400)
    # Reasoning/thinking models consume tokens in reasoning before emitting the
    # calibrated answer; include reasoning reserve so tight caps do not abort
    # with `stop_reason == 'length'`.
    reasoning_reserve = int(getattr(provider, "_reasoning_reserve", 0) or 0)
    if not reasoning_reserve and bool(getattr(provider, "_reasoning_label", None)):
        reasoning_reserve = 768
    base_tokens = max(512, min(1024, int(target_chars * 1.8) + 256))
    dyn_max_tokens = base_tokens + reasoning_reserve
    provider_cap = int(getattr(provider, "_max_output_tokens", 0) or 0)
    if provider_cap > 0:
        dyn_max_tokens = min(dyn_max_tokens, provider_cap)

    user_requests = [*spec.active_prior[-3:], spec.latest_text]
    payload: dict[str, Any] = {
        "user_requests": [u[:600] for u in user_requests],
        "active_constraints": list(spec.active_constraints),
        "violations": list(violation_details),
        "draft": draft,
    }
    request = Request(
        messages=[Message("user", json.dumps(payload, ensure_ascii=False))],
        system=System(CALIBRATION_POLICY),
        max_output_tokens=dyn_max_tokens,
        managed_retries=True,
        routine_continuation=True,
    )

    from ..request_trace import begin_auxiliary_trace

    record = lambda *args, **kwargs: None
    start = time.perf_counter()
    answer = ""
    end: StreamEnd | None = None
    try:
        async with asyncio.timeout(CALIBRATION_TIMEOUT):
            for attempt in range(2):
                record = (
                    begin_auxiliary_trace(
                        trace,
                        request,
                        iteration,
                        purpose="reply_review",
                        model=str(getattr(provider, "model", "") or ""),
                        provider=str(getattr(provider, "name", "") or ""),
                    )
                    or (lambda *args, **kwargs: None)
                )
                record(
                    "reply_calibration",
                    action="started",
                    attempt=attempt + 1,
                    codes=[v.code for v in violations],
                )
                try:
                    async with aclosing(stream_request(provider, request)) as stream:
                        async for event in stream:
                            if isinstance(event, ToolCallComplete):
                                raise ValueError("Calibration cannot call tools")
                            if isinstance(event, TextDelta):
                                answer += event.text
                                if len(answer) > MAX_DRAFT_CHARS:
                                    raise ValueError("Calibration exceeds output bound")
                            elif isinstance(event, StreamEnd):
                                end = event
                                break
                    break
                except (NetworkError, RateLimitError) as exc:
                    from ..request_trace import error_metadata
                    record("request_error", **error_metadata(exc), purpose="reply_review")
                    remaining = CALIBRATION_TIMEOUT - (time.perf_counter() - start)
                    delay = max(0.1, getattr(exc, "retry_after", None) or 0.1)
                    if attempt or remaining < delay + 0.8:
                        raise
                    await asyncio.sleep(delay)
                    answer, end = "", None

        if end is None or end.stop_reason not in {"stop", "end_turn", "stop_sequence"}:
            raise ValueError("Incomplete calibration")
        record(
            "response",
            stop_reason=end.stop_reason,
            response_id=end.response_id,
            response_model=end.response_model,
            input_tokens=end.input_tokens,
            output_tokens=end.output_tokens,
            cache_read=end.cache_read,
            cache_write=end.cache_creation or end.cache_write,
            input_includes_cache=end.input_includes_cache,
            usage_available=end.usage_available,
            purpose="reply_review",
        )
        revised = answer.strip()
        after = audit_reply_ux(messages, revised, spec=spec, skip_max_items=skip_max_items)
        after = [v for v in after if not v.advisory]
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        if _accept_calibrated(spec, draft, revised, violations, after):
            record(
                "reply_calibration",
                action="calibrated",
                before_chars=len(draft),
                after_chars=len(revised),
                before_violations=len(violations),
                after_violations=len(after),
            )
            return CalibrationResult(revised, "calibrated", violation_details, elapsed_ms, end)
        record(
            "reply_calibration",
            action="rejected",
            before_chars=len(draft),
            after_chars=len(revised),
            before_violations=len(violations),
            after_violations=len(after),
        )
        return CalibrationResult(draft, "rejected", violation_details, elapsed_ms, end)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        record("reply_calibration", action="unavailable", error_type=type(exc).__name__)
        return CalibrationResult(draft, "unavailable", violation_details, elapsed_ms, end, type(exc).__name__)


__all__ = [
    "CalibrationResult",
    "TurnUxSpec",
    "UxViolation",
    "audit_reply_ux",
    "calibrate_reply",
    "extract_turn_ux_spec",
]
