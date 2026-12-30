"""Standalone leaf module for extracting verifiable user constraints.

Extracted from ``codepulse.agent.spec_check`` so ``codepulse.compact`` and
``codepulse.agent`` can both parse user constraints without creating a
runtime import cycle between ``agent`` and ``compact``.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import re

# 一次交付最多核对这么多条：再多也不是"限制"，是需求文档，逐条回查没有意义。
MAX_CONSTRAINTS = 8
# 字面量要求超过这个长度就不再视为可核对的字面量（多半是整句描述）。
MAX_LITERAL_CHARS = 40

_FENCE = re.compile(r'```[\s\S]*?```|~~~[\s\S]*?~~~')
_SENTENCE = re.compile(r'[^。；;\n]+')
_QUOTED = re.compile(r'`([^`\n]{1,120})`|「([^」\n]{1,120})」|“([^”\n]{1,120})”|"([^"\n]{1,120})"')

# 数量上限。单位本身就限定了可测量的对象，所以不必再猜句子主语。
_LIMIT_CN = re.compile(
    r'(?:不超过|最多|至多|不多于|不要超过|控制在|只写|只列)\s*(\d{1,3})\s*'
    r'(条|项|个|点|要点|行|页|句|段|张|列|步)')
_LIMIT_SYMBOL = re.compile(r'(?:≤|<=|小于等于)\s*(\d{1,3})\s*(条|项|个|点|行|页|句|段|张|列|步)')
_LIMIT_EN = re.compile(
    r'\b(?:at most|no more than|up to|max(?:imum)?(?:\s+of)?)\s*(\d{1,3})\s*'
    r'(bullets?|items?|points?|lines?|pages?|rows?|slides?|paragraphs?|steps?)', re.I)
# 整篇回复的硬字数/字符上限；显式排除“每条/单条/每行”等局部限长。
_PER_ITEM_CHAR_PREFIX = re.compile(
    r'(?:每|单)(?:个|条|行|步|项|段|句|页|款|列)(?:要点|条目|标题|摘要|描述|字段|选项)?\s*(?:长度|字数)?\s*$'
)
_CHAR_LIMIT_RE = re.compile(
    r'(?:不超过|最多|至多|不多于|不要超过|控制在|限制在|压到|限|≤|<=|小于等于)\s*(\d{2,4})\s*(?:个)?(?:字|字符)(?:以内)?'
    r'|(\d{2,4})\s*(?:个)?(?:字|字符)以内'
    r'|\b(?:at\s+most|no\s+more\s+than|max(?:imum)?(?:\s+of)?|within|under|<=)\s*(\d{2,4})\s*(?:chars?|characters?)\b',
    re.I,
)

# 必须有。动词表要收得紧：只认"交付内容里必须出现某物"的写法。
_REQUIRE_CN = re.compile(
    r'(?:必须|务必|一定要|需要|确保|须)(?:包含|含有|包括|写明|列出|注明|标注|保留|带上|出现)')
_REQUIRE_EN = re.compile(r'\bmust\s+(?:include|contain|mention|keep|have)\b', re.I)

_FILE_REDIRECT = re.compile(
    r'(?:(?:输出|目标|结果|交付|成品)文件|文件名)\s*(?:改|换)(?:成|为|到)'
    r'|(?:改|重)(?:保存|存储|输出|写|命名)(?:为|到|成|进)'
    r'|\b(?:change|switch|rename)\s+(?:the\s+)?(?:output\s+file|filename|target\s+file|file\s+name)\s+to\b',
    re.I,
)
_FILE_WORDS = re.compile(
    r'(?:保存(?:为|到)?|另存为|存(?:为|入|到)|输出(?:为|到|至)?|写(?:出|到|入|进)(?:到|为)?|落盘(?:到|为|至)?'
    r'|(?:(?:输出|目标|结果|交付|成品)文件|文件名)\s*(?:改|换)(?:成|为|到)'
    r'|(?:改|重)(?:保存|存储|输出|写|命名)(?:为|到|成|进)'
    r'|文件名(?:为|是|叫)|命名(?:为|成)|生成'
    r'|\b(?:write|save|output|store)\s+(?:to|into|as|in)'
    r'|\b(?:change|switch|rename)\s+(?:the\s+)?(?:output\s+file|filename|target\s+file|file\s+name)\s+to)\s*'
    r'(?:(?:当前|工作区|项目|根|目标|输出)?目录(?:下|里)?(?:的)?\s*)?'
    r'[`「“"]?([\w\-.\\/\u4e00-\u9fff]{1,80}?\.(?:md|txt|docx|xlsx|pptx|csv|json|ya?ml|toml|html?|py|sql))',
    re.I)
_NEGATION_BEFORE = re.compile(
    r"(?:不(?:要|许|得|能|可|用|需|必)?|禁止|无需|无须|切勿|勿|避免|without|never|(?:do|must|should)\s+not|don't)\s*$",
    re.I,
)
_FORBID_LEFTOVER = re.compile(
    r'(?:禁止|不要|不得|不允许|不能|不可|切勿|勿|do\s+not|must\s+not|never)[^\n。；;]*?'
    r'(?:遗留|留下|残余|残留|保留(?:任何|临时|辅助)|leave(?:\s+(?:behind|any))?)',
    re.I,
)
_EXT_TOKEN = re.compile(r'\.[A-Za-z0-9]{1,8}\b')
_JSON_KEYS_SPEC = re.compile(
    r'(?:(?:JSON\s*)?(?:顶层键|顶层字段|顶层属性|top[- ]?level\s+keys?)\s*'
    r'(?:必须|须|应|应当)?\s*(?P<exact1>仅|只|严格|恰好)?\s*'
    r'(?:包含|包括|含有|有|为|是|include|contain|consist\s+of)\s*(?P<exact2>仅|only|strictly)?'
    r'|\b[\w./\\-]+\.json[`\'"]?\s*(?:必须|须|应)?\s*(?P<exact3>仅|只|严格|恰好)?\s*(?:包含|包括|含有|include|contain)\s*(?P<exact4>仅|only)?)'
    r'\s*(?:(?:以下\s*)?\d+\s*个(?:顶层)?(?:键|字段|属性)?\s*)?[:：]?\s*(?P<tail>[^\n。；;]+)',
    re.I,
)
_JSON_KEY_TOKEN = re.compile(r'[`"\'「“]?([A-Za-z_][A-Za-z0-9_]*)[`"\'」”]?')
_JSON_KEY_STOPWORDS = frozenset({
    'json', 'key', 'keys', 'field', 'fields', 'string', 'str', 'int', 'integer', 'float',
    'number', 'bool', 'boolean', 'list', 'dict', 'array', 'object', 'null', 'true', 'false',
    'and', 'or', 'the', 'only', 'with', 'top', 'level', 'required', 'optional', 'utf', 'csv', 'tsv',
})
_PAGE_SCOPE = re.compile(r'每(?:页|张|屏|条记录)|each\s+(?:page|slide)')
_TABLE_SCOPE = re.compile(r'表格|表里|每行|rows?')

# 判据型补充：用户对成品的质量判断（"造型不对""比例失调""还是老样子"）。
_CRITERION_NOUN = re.compile(
    r'造型|轮廓|比例|头身比|体块|衔接|分界|明暗|配色|构图|留白|质感|剪影|'
    r'画风|层次|主次|头|颈|脖子|喙|嘴|眼|翼|翅膀|腿|尾|身体|主体|角色|画面|场景|细节'
)
_CRITERION_JUDGE = re.compile(
    r'不像|不好看|不对|走形|失调|还是|没变|一样|重画|重做|推翻|'
    r'太(?=[^。；;]{0,6}(?:大|小|粗|细|长|短|高|低|扁|圆|窄|宽|挤|空|平|直))|'
    r'不够|差|糊|乱|缺'
)
_LITERAL_HAS_CONTENT = re.compile(r'[A-Za-z0-9\u4e00-\u9fff]')


@dataclass(frozen=True)
class Constraint:
    kind: str                  # 'limit' | 'require' | 'file' | 'forbid_ext' | 'json_keys' | 'criterion'
    text: str                  # 用户原句（截断，供核对时回指）
    limit: int = 0             # kind == 'limit'
    unit: str = ''             # kind == 'limit'：条/行/页…
    scope: str = 'list'        # 'list' | 'page' | 'table' | 'chars'
    literal: str = ''          # kind == 'require'
    path: str = ''             # kind == 'file' | 'json_keys'
    extensions: tuple[str, ...] = ()   # kind == 'forbid_ext'
    keys: tuple[str, ...] = ()         # kind == 'json_keys'
    exact: bool = False                # kind == 'json_keys'
    artifacts: tuple[str, ...] = field(default=(), compare=False)


def strip_code_fences(text: str, *, preserve_offsets: bool = True) -> str:
    """Mask code as data. Only callers locating constraints need original offsets."""
    if preserve_offsets:
        return _FENCE.sub(lambda match: ' ' * len(match[0]), text)
    return _FENCE.sub(' ', text)


def describes_input_length(prefix: str) -> bool:
    """A length qualifying supplied material is not a reply budget."""
    return bool(re.search(
        r'(?:审查|检查|评估|分析|点评|阅读|审核|审阅|校对|翻译|针对|根据|以下|下面|这段|这篇)'
        r'(?:一下|这段|这篇|下列|以下|下面|给出|提供|了|的|一段|一篇|一份|约|\s)*$', prefix,
    ))


def _literal(fragment: str) -> str:
    quoted = _QUOTED.search(fragment)
    if quoted:
        token = next(group for group in quoted.groups() if group).strip()[:MAX_LITERAL_CHARS]
        return token if _LITERAL_HAS_CONTENT.search(token) else ''
    token = re.split(r'[，。；;,\n（）()]', fragment, maxsplit=1)[0].strip()
    token = re.sub(r'^(?:的|为|是|了|：|:)\s*', '', token).strip(' 。，,、：:')
    if (2 <= len(token) <= MAX_LITERAL_CHARS
            and ' ' not in token
            and not re.search(r'[\u3400-\u9fff]', token)
            and _LITERAL_HAS_CONTENT.search(token)):
        return token
    return ''


def _scope(sentence: str) -> str:
    if _PAGE_SCOPE.search(sentence):
        return 'page'
    if _TABLE_SCOPE.search(sentence):
        return 'table'
    return 'list'


def _extract_json_keys_constraint(
    sentence: str,
    original: str,
    snippet: str,
    last_json_path: str,
) -> Constraint | None:
    json_match = _JSON_KEYS_SPEC.search(sentence)
    if not json_match:
        return None
    exact = bool(
        json_match.group('exact1') or json_match.group('exact2')
        or json_match.group('exact3') or json_match.group('exact4')
    )
    tail = json_match.group('tail')
    for _ in range(2):
        tail = re.sub(r'（[^（）]*）|\([^()]*\)', '', tail)
    tail = re.sub(r'\b[\w.-]+\.(?:csv|json|ya?ml|toml|md|py|txt|log|tsv)\b', ' ', tail, flags=re.I)
    local_json = re.search(r'[`"\'「“]?([\w./\\-]+\.json)[`"\'」”]?', sentence, re.I)
    target_json = local_json.group(1) if local_json else last_json_path
    if not target_json:
        return None
    backticked = [
        tok for tok in re.findall(r'`([A-Za-z_][A-Za-z0-9_]*)`', tail)
        if tok.lower() not in _JSON_KEY_STOPWORDS
    ]
    raw_tokens = (
        backticked if len(backticked) >= 2
        else [tok for tok in _JSON_KEY_TOKEN.findall(tail) if tok.lower() not in _JSON_KEY_STOPWORDS]
    )
    has_backtick = bool(backticked) or '`' in original[json_match.start():]
    has_list_sep = bool(re.search(r'[、,，]|\b(?:and|与|和)\b', tail))
    snake_or_camel = [tok for tok in raw_tokens if '_' in tok or any(c.isupper() for c in tok[1:])]
    if raw_tokens and (has_backtick or len(snake_or_camel) >= 1 or (has_list_sep and len(raw_tokens) >= 2)):
        return Constraint(
            'json_keys',
            snippet,
            path=target_json,
            keys=tuple(dict.fromkeys(raw_tokens[:12])),
            exact=exact,
        )
    return None


def extract_constraints(text: str, *, limit: int = MAX_CONSTRAINTS) -> list[Constraint]:
    """从用户原话抽取可核对的限制型约束，保持出现顺序。"""
    if not text:
        return []
    found: list[Constraint] = []
    seen: set[Constraint] = set()

    def add(item: Constraint) -> None:
        if item in seen or len(found) >= limit:
            return
        seen.add(item)
        found.append(item)

    cleaned = strip_code_fences(text)
    last_json_path = ''
    for match in _SENTENCE.finditer(cleaned):
        sentence = match.group().strip()
        original = text[match.start():match.end()].strip()
        if not sentence or len(sentence) > 400:
            continue
        snippet = sentence[:160]
        for pattern, scale in ((_LIMIT_CN, 1), (_LIMIT_SYMBOL, 1), (_LIMIT_EN, 1)):
            limit_match = pattern.search(sentence)
            if limit_match:
                count = int(limit_match.group(1)) * scale
                if 0 < count <= 200:
                    add(Constraint('limit', snippet, limit=count, unit=limit_match.group(2).lower(), scope=_scope(sentence)))
                break
        plain_sentence = re.sub(r'\*{1,2}|`', '', sentence)
        for char_match in _CHAR_LIMIT_RE.finditer(plain_sentence):
            if describes_input_length(plain_sentence[:char_match.start()]):
                continue
            prefix = plain_sentence[:char_match.start()]
            if not _PER_ITEM_CHAR_PREFIX.search(prefix) and not _NEGATION_BEFORE.search(prefix):
                raw_n = char_match.group(1) or char_match.group(2) or char_match.group(3)
                if raw_n:
                    char_count = int(raw_n)
                    if 15 <= char_count <= 5000:
                        add(Constraint('limit', snippet, limit=char_count, unit='字', scope='chars'))
        for pattern in (_REQUIRE_CN, _REQUIRE_EN):
            require_match = pattern.search(sentence)
            if require_match and not _NEGATION_BEFORE.search(sentence[:require_match.start()]):
                verb = require_match.group(0)
                position = original.find(verb)
                tail = original[position + len(verb):] if position >= 0 else sentence[require_match.end():]
                literal = _literal(tail)
                if literal:
                    add(Constraint('require', snippet, literal=literal))
                break
        for file_match in _FILE_WORDS.finditer(sentence):
            if not _NEGATION_BEFORE.search(sentence[:file_match.start()]):
                target_path = file_match.group(1)
                add(Constraint('file', snippet, path=target_path))
                if target_path.lower().endswith('.json'):
                    last_json_path = target_path
        leftover_match = _FORBID_LEFTOVER.search(sentence)
        if leftover_match:
            exts = tuple(dict.fromkeys(ext.lower() for ext in _EXT_TOKEN.findall(sentence[leftover_match.start():])))
            if exts:
                add(Constraint('forbid_ext', snippet, extensions=exts))
        if _CRITERION_NOUN.search(sentence) and _CRITERION_JUDGE.search(sentence):
            add(Constraint('criterion', snippet))
        json_constraint = _extract_json_keys_constraint(sentence, original, snippet, last_json_path)
        if json_constraint is not None:
            add(json_constraint)
    return found


def extract_turn_constraints(goal: str, updates: Sequence[str] = (), *, limit: int = MAX_CONSTRAINTS) -> list[Constraint]:
    """合并首轮目标与插话更新的限制，插话改换目标文件时淘汰被取代的旧文件要求。"""
    items = list(extract_constraints(goal, limit=limit))
    for update in updates:
        if not update:
            continue
        incoming = extract_constraints(update, limit=limit)
        kept: list[Constraint] = []
        replace_files = any(item.kind == 'file' for item in incoming) and bool(_FILE_REDIRECT.search(update))
        for existing in items:
            if existing.kind == 'file':
                if replace_files:
                    continue
                if existing.path and re.search(
                    rf'(?:不要|不用|别|取消|放弃|不保存|不写|instead\s+of|drop|skip|without)\s*[^\n。；;]*?{re.escape(existing.path)}',
                    update, re.I,
                ):
                    continue
            kept.append(existing)
        seen = set(kept)
        for item in incoming:
            if item not in seen and len(kept) < limit:
                seen.add(item)
                kept.append(item)
        items = kept[:limit]
    return items


__all__ = [
    'Constraint',
    'MAX_CONSTRAINTS',
    'MAX_LITERAL_CHARS',
    'extract_constraints',
    'extract_turn_constraints',
    'strip_code_fences',
]
