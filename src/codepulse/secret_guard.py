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

MASK = "[redacted]"
# 太短的值（"local"、占位串、"true"）登记进来会把正常文本切得满目疮痍。
MIN_REGISTERED_LENGTH = 12

_lock = threading.Lock()
_registered: set[str] = set()


def register_secret(value: object) -> None:
    """登记一个真实密钥值；之后它在任何输出里都会被替换成掩码。"""
    text = str(value or "").strip()
    if len(text) < MIN_REGISTERED_LENGTH:
        return
    with _lock:
        _registered.add(text)


def reset_registered() -> None:
    """清空登记表（测试与配置重载用）。"""
    with _lock:
        _registered.clear()


def registered_count() -> int:
    with _lock:
        return len(_registered)


# 形态明确的供应商凭据：命中即整串替换。
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), MASK),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MASK),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), MASK),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"), MASK),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), MASK),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}"), MASK),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), MASK),
    # 保留 "Bearer " 前缀，只盖住后面的令牌：模型需要知道这里原本是个认证头。
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._\-+/=]{16,})"), r"\1" + MASK),
    # URL 里的 user:password@ 同样保留结构。
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^/\s:@]+:)([^/\s@]+)@"), r"\1" + MASK + "@"),
)

# 键名赋值形态：password = "..."、api_key: xxx。值必须同时满足"够长"和
# "含数字"，否则代码里的 password = "please_change_me" 也会被涂掉。
#
# 键名允许带前后缀：`DB_PASSWORD=`、`OPENAI_API_KEY=`、`MYSQL_ROOT_PASSWORD=`
# 才是真正会出现在 .env 里的写法。只认裸 `password` 的话，`run cat .env`
# 就是一条绕过 `read` 拒绝的现成通道（文件侧拦得住，内容侧认不出）。
_ASSIGNMENT = re.compile(
    r"(?i)(?P<head>(?<![A-Za-z0-9_.\-])[A-Za-z0-9_.\-]*"
    r"(?:api[_-]?key|apikey|access[_-]?key|secret[_-]?key|client[_-]?secret"
    r"|auth[_-]?token|access[_-]?token|refresh[_-]?token|password|passwd)"
    r"[A-Za-z0-9_.\-]*\s*[:=]\s*)"
    r"(?P<quote>[\"']?)(?P<value>[A-Za-z0-9_\-+/=.]{16,})(?P=quote)"
)


def _mask_assignment(match: re.Match[str]) -> str:
    value = match.group("value")
    if not any(char.isdigit() for char in value):
        return match.group(0)
    quote = match.group("quote")
    return f"{match.group('head')}{quote}{MASK}{quote}"


def redact(text: str) -> tuple[str, int]:
    """返回 ``(脱敏后文本, 命中处数)``；无命中时原样返回且计数为 0。"""
    if not text:
        return text, 0
    hits = 0
    with _lock:
        # 长值优先：一把密钥包含另一把的子串时，先替换长的才不会留下残渣。
        values = sorted(_registered, key=len, reverse=True)
    for value in values:
        if value in text:
            hits += text.count(value)
            text = text.replace(value, MASK)
    for pattern, template in _PATTERNS:
        text, count = pattern.subn(template, text)
        hits += count
    # 这里不能用 subn：`_mask_assignment` 对"看着像占位符"的值会原样返回，
    # 而 subn 把它也算作一次替换，于是文本没变却多报一处命中。
    assignment_hits = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal assignment_hits
        masked = _mask_assignment(match)
        if masked != match.group(0):
            assignment_hits += 1
        return masked

    text = _ASSIGNMENT.sub(replace, text)
    return text, hits + assignment_hits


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
