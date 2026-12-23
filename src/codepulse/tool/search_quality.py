"""Evidence checks and bounded query rewrites, without inferring identities."""
from __future__ import annotations

from collections import Counter
import re
from typing import Any
import unicodedata

from ..entities import mentions

GENERIC = frozenset({'搜索', '查询', '查找', '资料', '介绍', '相关', '最新', '新闻', '官网', '官方',
                     '主播', '网络主播', '网络', '人物', '是谁', '知道', '了解', '信息', 'the', 'a',
                     'about', 'search', 'official', 'information', 'who', 'is', 'what'})

# 中文常把修饰词和名称连写（“少羽主播是谁”）。仅剥离句首礼貌词、句尾语气词与
# 明确位于边界的通用检索词，避免误删词中字符（如“神经网络”“信息技术”“贴吧”）。
_LEADING_PARTICLES = ('请问', '帮我', '搜索一下', '查一下')
_TRAILING_PARTICLES = ('一下', '是谁', '的', '了', '吗', '呢', '啊', '吧')
_BOUNDARY_GENERIC = tuple(sorted((
    '搜索', '查询', '查找', '资料', '介绍', '相关', '最新',
    '官网', '官方', '网络主播', '主播', '人物', '是谁', '知道', '了解',
), key=len, reverse=True))

_LATIN = re.compile(r'[a-z0-9][a-z0-9_+.-]*')
_WORD = re.compile(r'[a-z0-9][a-z0-9_+.-]*|[\u3400-\u9fff]+')
# 日期是约束条件，不是内容词：页面正文很少重复写“2026-10-19”，
# 把它算进覆盖度会把当天正确的天气页判成不相关。
_MONTH = (r'(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|'
          r'jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)')
_DATE = re.compile(
    rf'(?<!\w){_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?(?!\w)'
    rf'|(?<!\w)\d{{1,2}}\s+{_MONTH}\.?(?:\s+\d{{4}})?(?!\w)'
    r'|\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?(?!\d)'
    r'|(?:\d{4}年)?\d{1,2}月\d{1,2}日|\d{1,2}日', re.I)


def is_date_focus(value: str) -> bool:
    """Quoted dates constrain a search; they are not entity names."""
    return bool(_DATE.fullmatch(normalize(value).strip()))
# Model display names often separate family/version with spaces while API IDs
# use hyphens. Keep the decimal version literal; never apply this to identities
# or to arbitrary punctuation in person names.
_VERSIONED_NAME = re.compile(r'[a-z][a-z0-9]*(?:[-_\s]+[a-z][a-z0-9]*)*[-_\s]+[a-z]?\d+(?:\.\d+)+(?:[-_\s]+[a-z][a-z0-9]*)*')


def normalize(text: str) -> str:
    return unicodedata.normalize('NFKC', text).casefold()


def _cjk_term(run: str) -> str:
    changed = True
    while changed and run:
        changed = False
        for word in _LEADING_PARTICLES:
            if run.startswith(word) and len(run) > len(word):
                run = run[len(word):]
                changed = True
                break
        if changed:
            continue
        for word in _TRAILING_PARTICLES:
            min_len = len(word) + (2 if len(word) == 1 else 1)
            if run.endswith(word) and len(run) >= min_len:
                run = run[:-len(word)]
                changed = True
                break
        if changed:
            continue
        for word in _BOUNDARY_GENERIC:
            if run.startswith(word) and len(run) > len(word):
                run = run[len(word):]
                changed = True
                break
            if run.endswith(word) and len(run) > len(word):
                run = run[:-len(word)]
                changed = True
                break
    return run


def terms(query: str) -> list[str]:
    found = []
    for run in _WORD.findall(_DATE.sub(' ', normalize(query))):
        word = run if _LATIN.fullmatch(run) else _cjk_term(run)
        if len(word) > 1 and word not in GENERIC and not word.isdigit() and word not in found:
            found.append(word)
    return found


def focus_from_query(query: str, explicit: str = '') -> str:
    if explicit:
        return explicit.strip()
    quoted: list[str] = re.findall(r'["“「]([^"”」]{2,80})["”」]', query)
    for value in quoted:
        if not is_date_focus(value):
            return value.strip()
    # Repeated non-generic names are strong hints in model-written keyword
    # lists. Don't invent a person/name from arbitrary Chinese substrings.
    counts = Counter(re.findall(r'[a-zA-Z0-9_+.-]+|[\u3400-\u9fff]+', query))
    repeated = [word for word, count in counts.items() if count > 1 and normalize(word) not in GENERIC
                and not word.isdigit() and not is_date_focus(word) and 1 < len(word) <= 80]
    # counts 的键即 repeated 的来源，用下标取值让 max 的 key 有精确类型。
    return max(repeated, key=lambda word: counts[word]) if repeated else ''


def rewrite_queries(query: str, focus: str = '') -> list[str]:
    """Ordered, deduplicated retries. Never invents a name or a domain term.

    With a focus the first variant keeps a discriminator so that a common name
    stays attached to its context; the second drops everything but the exact
    name for maximum recall. Without a focus only duplicated keywords are
    collapsed, because guessing synonyms would silently change the question.
    """
    variants = []
    if focus:
        rest = [word for word in terms(query) if normalize(word) != normalize(focus)]
        if not rest:
            # 名称之外只剩通用词时，保留一个能区分同名对象的上下文词（如“主播”）。
            rest = [word for word in re.split(r'\s+', query)
                    if word and normalize(word) in GENERIC and normalize(word) != normalize(focus)][:1]
        if _VERSIONED_NAME.fullmatch(normalize(focus)):
            spaced = re.sub(r'[-_\s]+', ' ', focus)
            variants.append(' '.join([spaced, *rest[:2]]))
        quoted = f'"{focus}"'
        variants.append(' '.join([quoted, *rest[:2]]))
        variants.append(quoted)
    else:
        tokens = query.split()
        variants.append(' '.join(dict.fromkeys(tokens)))
    seen = {query.strip()}
    ordered = []
    for variant in variants:
        variant = ' '.join(variant.split())
        if variant and variant not in seen:
            seen.add(variant)
            ordered.append(variant)
    return ordered


def _versioned_name_pattern(focus: str) -> str | None:
    if not _VERSIONED_NAME.fullmatch(focus):
        return None
    name = r'[-_\s]+'.join(re.escape(part) for part in re.split(r'[-_\s]+', focus))
    return r'(?<![a-z0-9_.+/-])' + name + r'(?![a-z0-9_.+/-])'


def focus_mention(text: str, focus: str) -> bool:
    text, focus = normalize(text), normalize(focus)
    if not focus:
        return False
    if mentions(text, focus):
        return True
    pattern = _versioned_name_pattern(focus)
    return bool(pattern and re.search(pattern, text))


def excerpt_around(text: str, focus: str, width: int) -> str:
    """Keep the passage that actually names the subject, not just the page head."""
    flat = ' '.join(text.split())
    if focus:
        match = re.search(re.escape(normalize(focus)), normalize(flat))
        if match is None:
            pattern = _versioned_name_pattern(normalize(focus))
            match = re.search(pattern, normalize(flat)) if pattern else None
        if match:
            start = max(0, match.start() - width // 3)
            return flat[start:start + width]
    return flat[:width]


def select_relevant(results: list[dict[str, Any]], query: str, focus: str = '') -> tuple[list[dict[str, Any]], int]:
    keywords = terms(query)
    # 没有核心名称时，只命中一个词就收货等于把“OpenAI 招生页”当成
    # “OpenAI 最新模型发布说明”。内容词多于两个时至少要求命中两个。
    content = [word for word in keywords if not _DATE.fullmatch(word)]
    needed = 1 if len(content) <= 2 else 2
    ranked = []
    for position, item in enumerate(results):
        text = normalize(' '.join(str(item.get(k) or '') for k in ('title', 'snippet', 'content')))
        if focus and not focus_mention(text, focus):
            continue
        matches = sum(focus_mention(text, word) for word in keywords)
        if not focus and keywords and matches < needed:
            continue
        title = normalize(str(item.get('title') or ''))
        score = (4 if focus and focus_mention(title, focus) else 0) + matches
        ranked.append((score, position, item))
    ranked.sort(key=lambda row: (-row[0], row[1]))
    return [item for _, _, item in ranked], len(results) - len(ranked)
