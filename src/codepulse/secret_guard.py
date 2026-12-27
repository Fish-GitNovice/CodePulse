"""把凭据挡在工具输出之外：形态规则 + 本进程实际加载过的密钥值。

两层缺一不可：

- **形态规则**认得出 ``sk-``、``AKIA``、``ghp_``、PEM 头、``user:pass@`` 这类
  有特征的串，但认不出自建网关的随机串；
- **登记值**由配置加载器在解析出密钥后调用 :func:`register_secret` 登记，
  只能覆盖"本进程真的在用"的那几把 key，但不管它长什么样都能匹配。

只用形态规则时 ``api_key: 8f3a9c...`` 这种无前缀串会漏；只用登记值时，
别人的密钥、或经 ``run`` 打印出来的第三方密钥会漏。两个都做才闭环。

输出的掩码是 :data:`MASK`，调用方拿返回值里的命中次数决定要不要追加一行
"[已脱敏]" 提示——静默改写会让模型以为文件内容就是这样。
"""
from __future__ import annotations

import re
import threading
from typing import Any

MASK = "[redacted]"
# 太短的值（"local"、占位串、"true"）登记进来会把正常文本切得满目疮痍。
MIN_REGISTERED_LENGTH = 12

_lock = threading.Lock()
_registered: set[str] = set()
_sorted_registered: tuple[str, ...] = ()


def register_secret(value: object) -> None:
    """登记一个真实密钥值；之后它在任何输出里都会被替换成掩码。"""
    global _sorted_registered
    text = str(value or "").strip()
    if len(text) < MIN_REGISTERED_LENGTH:
        return
    with _lock:
        if text not in _registered:
            _registered.add(text)
            _sorted_registered = tuple(sorted(_registered, key=len, reverse=True))


def reset_registered() -> None:
    """清空登记表（测试与配置重载用）。"""
    global _sorted_registered
    with _lock:
        _registered.clear()
        _sorted_registered = ()


def registered_count() -> int:
    with _lock:
        return len(_registered)


# 形态明确的供应商凭据：命中即整串替换。
# sk- 系列的字符集包含 `.`：自建网关的 key（sk-xxx.YYY 形态）在点号处截断
# 就永远凑不满长度下限，裸串形态会整体漏判（2026-11-18 审计 L-1，本机实测
# 命中）。贪婪会把紧跟的句子句号一并掩进 [redacted]——多掩一个无害，漏掩
# 才是事故。
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])(?:cpa|cpr)_[A-Za-z0-9_-]{16,}"), MASK),
    (re.compile(r"(?im)^([ \t]*(?:set-cookie|cookie|proxy-authorization):[ \t]*)(?!\[redacted\])\S[^\r\n]*"), r"\1" + MASK),
    (re.compile(r"""(?i)(["'](?:set-cookie|cookie|proxy-authorization)["']\s*:\s*["'])(?!\[redacted\])([^"'\r\n]{4,})"""), r"\1" + MASK),
    (re.compile(r"""(?i)((?:^|[\s"'`{,;])(?:set-cookie|cookie|proxy-authorization)\s*:\s*)(?!\[redacted\])(?:[^"'\r\n,}]*(?:=|basic\s+|bearer\s+)[^"'\r\n,}]*)"""), r"\1" + MASK),
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_.\-]{16,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])sk_(?:live|test)_[A-Za-z0-9_.\-]{15,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_\-]{15,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9\-]{10,}"), MASK),
    (re.compile(r"\bhooks\.slack\.com/services/T[A-Za-z0-9]+/B[A-Za-z0-9]+/[A-Za-z0-9]+"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9])"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])ya29\.[A-Za-z0-9_\-]{20,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{20,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{20,}"), MASK),
    # 阿里云 AccessKey ID / 腾讯云 SecretId 前缀。
    (re.compile(r"(?<![A-Za-z0-9])LTAI[A-Za-z0-9]{12,}"), MASK),
    (re.compile(r"(?<![A-Za-z0-9])AKID[A-Za-z0-9]{16,}"), MASK),
    # Azure 共享访问签名。
    (re.compile(r"(?i)[?&]sig=[A-Za-z0-9%\-_.+/]{20,}"), MASK),
    # URL 查询参数凭据（保留 & / # 分隔符，避免误伤后续正常 query 参数）。
    (re.compile(
        r"(?i)([?&][A-Za-z0-9_.\-]*(?:api[_-]?key|apikey|auth[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token"
        r"|client[_-]?secret|token|secret|password|passwd|pass|pwd|credential|key|x-amz-signature)=)"
        r"(?!\[redacted\])([^&\s\"'#]{8,})"
    ), r"\1" + MASK),
    (re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}"), MASK),
    # 兼容完整 PEM 与截断输出（只有 BEGIN 没有 END）的私钥体，同时避免截断正则吞掉后续正常文本。
    (re.compile(r"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----[\s\S]*?-----END (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----"), MASK),
    (re.compile(r"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----[ \t]*(?:\r?\n[ \t]*(?:[A-Za-z0-9+/=]{4,}(?:\.\.\.)?|Proc-Type:[^\r\n]*|DEK-Info:[^\r\n]*|Version:[^\r\n]*|Comment:[^\r\n]*)[ \t]*(?=\r?\n|\Z)|\r?\n[ \t]*(?=\r?\n))*"), MASK),
    # 保留 "Bearer "/"Basic " 前缀，只盖住后面的令牌：模型需要知道这里原本是个认证头。
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._\-+/=]{16,})"), r"\1" + MASK),
    (re.compile(r"(?i)\b(basic\s+)([A-Za-z0-9+/=]{16,})"), r"\1" + MASK),
    (re.compile(r"(?i)\b(authorization\s*:\s*[A-Za-z0-9._\-]+\s+)([^\s\"'\r\n]{8,})"), r"\1" + MASK),
    # URL 里的 user:password@ 同样保留结构。值段不含 `/` 与空白但**允许 `@`**：
    # 正则贪婪回溯会一路吃到路径分隔符前的最后一个 `@`，口令里带 `@` 时
    # 不会像旧版那样只掩一半、把残段留在输出里。
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^/\s:@]+:)([^/\s]+)@"), r"\1" + MASK + "@"),
)

# 键名赋值形态：password = "..."、api_key: xxx、--password=xxx。
#
# 键名本身已是强信号（api_key/password/token/secret），所以值只需"够长"
# 且非空白，不再要求含数字——`Hunter2Hunter2` 这类 12–15 位口令、
# 纯字母口令、带 `!@#` 的口令过去全部漏网。字符集放开到非空白可打印串。
# 键名允许带前后缀（`DB_PASSWORD=`、`OPENAI_API_KEY=`），且允许 `--` 前缀
# （`mysql --password=xxx` 的 lookbehind 不能被 `-` 卡住）。
# Build both checks from the same required literal endings. Keep the full
# case-insensitive regex for Unicode (including special case-fold mappings).
_FIELD_ENDINGS = {
    "key": r"(?:api|access|secret|private|signing|encryption|master)[_-]?",
    "secret": r"(?:(?:client|session)[_-]?)?",
    "token": r"(?:(?:auth|access|refresh)[_-]?)?",
    "authorization": "", "password": "", "passwd": "", "pwd": "", "credential": "",
}
_CN_SECRET_FIELD = r"[\u4e00-\u9fffA-Za-z0-9_.\-]*(?:密码|口令|密钥)"
_SECRET_FIELD = re.compile(
    r"(?:[A-Za-z0-9_.\-]*(?:" + "|".join(prefix + end for end, prefix in _FIELD_ENDINGS.items()) + ")"
    r"(?:[_-](?:v\d+|prod|dev|test|live|staging|primary|secondary|backup))?|" + _CN_SECRET_FIELD + ")",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(
    r"(?i)(?P<head>(?<![A-Za-z0-9_.])" + _SECRET_FIELD.pattern
    + r"(?![A-Za-z])(?P<key_quote>[\"']?)\s*[:=]\s*)"
    r"(?:"
    r"(?P<quote>[\"'])(?P<qvalue>(?:(?!(?P=quote))[^\r\n]){8,})(?P=quote)"
    r"|(?P<value>[^\s\"',{}]{8,})"
    r")"
)


def _mask_assignment(match: re.Match[str]) -> str:
    quote = match.group("quote") or ""
    value = match.group("qvalue") if quote else match.group("value")
    if value == MASK or value.startswith((MASK + "&", MASK + "#")):
        return match.group(0)
    quote = quote or match.group("key_quote")
    return f"{match.group('head')}{quote}{MASK}{quote}"


# A necessary literal per hint lets the common all-ASCII log with no
# credentials use native substring searches. Never split multiline secrets.
_HINTS = {
    "cpa_": "cpa_", "cpr_": "cpr_", "cookie": r"cookie\s*:", "sk-": "sk-", "sk_": "sk_",
    "aki": r"AKI[AD]", "asia": "ASIA", "aiza": "AIza",
    "gh": r"gh[pousr]_", "github_pat_": "github_pat_", "glpat-": "glpat-",
    "xox": r"xox[abprs]-", "hooks.": r"hooks\.slack\.com/services/",
    "ya29.": r"ya29\.", "hf_": "hf_", "npm_": "npm_", "ltai": "LTAI",
    "eyj": "eyJ", "-----begin ": "-----BEGIN ", "://": "://",
    "?": r"\?[^&\s\"'#]{1,96}=", "&": r"&[^&\s\"'#]{1,96}=", "bearer": r"\bbearer\s+",
    "basic": r"\bbasic\s+", "authorization": r"\bauthorization\s*:",
}
_ANY_PATTERN_HINT = re.compile("|".join(_HINTS.values()), re.IGNORECASE)


def redact(text: str) -> tuple[str, int]:
    """返回 ``(脱敏后文本, 命中处数)``；无命中时原样返回且计数为 0。"""
    if not text:
        return text, 0
    hits = 0
    with _lock:
        values = _sorted_registered
    for value in values:
        if value in text:
            hits += text.count(value)
            text = text.replace(value, MASK)
    lower = text.lower() if 4096 <= len(text) <= 4 * 1024 * 1024 and text.isascii() else None
    if (lower is None or any(key in lower for key in _HINTS)) and _ANY_PATTERN_HINT.search(text) is not None:
        for pattern, template in _PATTERNS:
            text, count = pattern.subn(template, text)
            hits += count
            if count:
                lower = None
    # 这里不能用 subn：`_mask_assignment` 对"看着像占位符"的值会原样返回，
    # 而 subn 把它也算作一次替换，于是文本没变却多报一处命中。
    assignment_hits = 0
    if (":" in text or "=" in text) and (lower is None or any(key in lower for key in _FIELD_ENDINGS)):
        def replace(match: re.Match[str]) -> str:
            nonlocal assignment_hits
            masked = _mask_assignment(match)
            if masked != match.group(0):
                assignment_hits += 1
            return masked

        text = _ASSIGNMENT.sub(replace, text)
    return text, hits + assignment_hits


def is_secret_field(key: str) -> bool:
    """Return True when a JSON/mapping key name represents a credential or secret."""
    normalized = str(key or "").strip()
    if not normalized:
        return False
    return normalized.lower() in {"cookie", "set-cookie", "x-amz-signature"} or bool(_SECRET_FIELD.fullmatch(normalized))


def redact_json_value(value: Any, *, key: str = "") -> Any:
    """保留 JSON 值类型与容器结构，单独替换敏感字段。"""
    if key and is_secret_field(key):
        return MASK
    if isinstance(value, dict):
        return {name: redact_json_value(item, key=str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [redact_json_value(item) for item in value]
    if isinstance(value, str):
        return redact(value)[0]
    return value


def redact_with_notice(text: str) -> str:
    """脱敏并在命中时追加一句说明；工具返回值统一走这里。

    静默改写会让模型以为文件本来就这么写，进而把 ``[redacted]`` 当原文去
    ``edit``。但也不能反过来"宁可多报"：hits 只统计真的改写过的地方，
    否则用户会看到"已脱敏 1 处"而正文没有变化。
    """
    masked, hits = redact(text)
    if not hits:
        return text
    return masked + (f"\n[已脱敏] 输出含 {hits} 处疑似凭据，已替换为 {MASK}；"
                     "文件原文未被修改，需要原文请由用户自行查看。")
