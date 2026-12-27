"""LLM 错误分类：SDK 异常 → 业务异常，上层据此决定提示/重试策略。

分类在适配器的 except 块里完成，三个协议的异常统一归到这一组，
上层不需要区分错误来自哪家 SDK。
"""


from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import StreamEnd


class LLMError(Exception):
    """LLM 调用错误的基类。"""

    retries: int | None = None
    status_code: int | None = None
    error_code: str = ""
    is_timeout: bool = False

    def __init__(
        self,
        message: str = "",
        *,
        status_code: int | None = None,
        error_code: str = "",
        is_timeout: bool = False,
    ) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = int(status_code)
        if error_code:
            self.error_code = str(error_code)
        if is_timeout:
            self.is_timeout = True


class AuthenticationError(LLMError):
    """401 / API key 无效。上层应提示检查配置。"""

    error_code = "authentication_error"


class RateLimitError(LLMError):
    """429 / 限流。retry_after 来自响应头（单位秒），可能为 None。"""

    error_code = "rate_limit"

    def __init__(
        self,
        message: str,
        retry_after: float | None = None,
        *,
        status_code: int | None = 429,
        error_code: str = "",
    ) -> None:
        super().__init__(message, status_code=status_code, error_code=error_code or "rate_limit")
        self.retry_after = retry_after


class NetworkError(LLMError):
    """连接失败 / 网络异常（代理挂掉、DNS 失败等）。"""

    error_code = "network_error"


class RequestTimeoutError(NetworkError):
    """请求连接/读取/流式响应超时。

    继承 NetworkError，既有重试与错误处理分支保持兼容；诊断追踪与指标层据此
    区分超时与 DNS/断连等普通网络异常。
    """

    error_code = "timeout"
    is_timeout = True


class UpstreamError(NetworkError):
    """上游 5xx / 529 overloading：服务端暂时故障，与本地网络无关。

    继承 NetworkError，所以既有的 ``except (RateLimitError, NetworkError)``
    重试分支不用改；上层需要区分措辞时（"网络错误" vs "上游不可用"）
    再单独判它。把 503 说成"网络错误"会把用户带去查代理/DNS，方向是错的。
    """

    error_code = "upstream_error"

    @property
    def retry_after(self) -> float | None:
        return parse_retry_after(self.__cause__)


class PromptTooLongError(LLMError):
    """Provider rejected a request because it exceeded the context window."""

    error_code = "prompt_too_long"


class ResponseIncompleteError(LLMError):
    """响应被输出上限或内容过滤截断，正文不完整。

    与 ``PromptTooLongError`` 正好相对：那个是**输入**放不下，这个是**输出**写不完。
    分开的意义在于上层能做出不同反应——输入超限只能缩小输入，输出截断还可以把
    输出预算放大后重试。压缩摘要属于"必须一次写完整"的请求，此前只能把它当成
    普通失败计入熔断，连续三次就把整个会话的自动压缩停掉。
    """

    # 截断原因（"thinking_exhausted" / "tool_args_truncated"，未归类为空串）。
    # 由 agent 层包装终态错误时填上，界面据此给出针对性的重试建议。
    truncation_cause: str = ""
    error_code = "response_incomplete"

    def __init__(
        self, message: str, *, truncation_cause: str = "",
        output_limit: int | None = None, usage: StreamEnd | None = None,
    ) -> None:
        super().__init__(message, error_code="response_incomplete")
        self.truncation_cause = truncation_cause
        self.output_limit = output_limit
        self.usage = usage


# 上下文超限的识别词：三家协议、各家 SDK、以及中转站的措辞都不一样，判定
# 只此一处（三个 provider + 桌面端的失败提示共用），避免某一家改了关键词
# 另一家还停在旧写法上。匹配前统一小写并把下划线换成空格，所以
# `context_length_exceeded` 这类代码式写法也能命中 `context length`。
PROMPT_TOO_LONG_TERMS: tuple[str, ...] = (
    "prompttoolong",
    "prompt is too long",
    "context length",
    "maximum context",
    "context window",
    "too many tokens",
    "conversation is too long",
)


def looks_like_prompt_too_long(detail: object) -> bool:
    """错误文本是否在说"输入超过上下文窗口"。

    宽松兜底与 Anthropic 适配器一致：同时出现 ``context`` 与
    ``length``/``window``/``token`` 也算（``context window exceeded`` 之类）。
    """
    text = str(detail or "").lower().replace("_", " ")
    if not text:
        return False
    if any(term in text for term in PROMPT_TOO_LONG_TERMS):
        return True
    return "context" in text and any(term in text for term in ("length", "window", "token"))


from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


# 瞬时上游故障的状态码：网关/上游 5xx、Anthropic 的 529 overloading，以及
# 408（请求超时）/ 409（并发冲突）——后两个是 OpenAI 与 Anthropic 官方 SDK
# 都视为可重试的，漏掉就会出现"中转站超时一次整轮就失败"。
# 这些统一归入 NetworkError 家族，交给 Agent 的重试循环自动重试；
# 归成基类 LLMError 会被当作终态失败直接抛给用户（中转站抖一下就失败）。
TRANSIENT_STATUS: frozenset[int] = frozenset({408, 409, 500, 502, 503, 504, 529})


def extract_status_and_code(error: object) -> tuple[int | None, str]:
    """Best-effort extraction of HTTP status code and provider error code from an SDK exception."""
    status: int | None = None
    raw_status = getattr(error, "status_code", None)
    if raw_status is None:
        raw_status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(raw_status, int) and not isinstance(raw_status, bool) and 100 <= raw_status <= 599:
        status = raw_status
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        body = {}
    if isinstance(body.get("error"), dict):
        body = body["error"]
    if status is None:
        for candidate in (body.get("status_code"), body.get("status")):
            if isinstance(candidate, int) and not isinstance(candidate, bool) and 100 <= candidate <= 599:
                status = candidate
                break
            if isinstance(candidate, str) and re.fullmatch(r"[1-5]\d\d", candidate.strip()):
                status = int(candidate.strip())
                break
    code = ""
    for candidate in (getattr(error, "code", None), body.get("code"), body.get("type")):
        if isinstance(candidate, str) and candidate.strip():
            code = candidate.strip()[:64]
            break
    return status, code


def stream_failure_kind(error: object) -> str:
    """Classify in-stream API errors with no HTTP exception from the SDK."""
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        body = {}
    if isinstance(body.get("error"), dict):
        body = body["error"]
    for status in (getattr(error, "status_code", None), body.get("status_code"), body.get("status")):
        if re.fullmatch(r"[1-5]\d\d", str(status)):
            code = int(str(status))
            return "rate_limit" if code == 429 else "upstream" if code in TRANSIENT_STATUS else ""
    for value in (getattr(error, "code", None), body.get("code"), body.get("type")):
        code_text = str(value or "").casefold()
        if code_text in {"429", "rate_limit_error", "rate_limit_exceeded", "rate_limited"}:
            return "rate_limit"
        if code_text in {"overloaded_error", "server_error", "internal_server_error", "timeout", "gateway_timeout",
                         "api_error"} or (re.fullmatch(r"\d{3}", code_text) and int(code_text) in TRANSIENT_STATUS):
            return "upstream"
    text = str(body.get("message") or error).strip().casefold()
    status_match = re.search(r"(?:^|\b(?:http(?:/\d(?:\.\d)?)?|status(?:[ _]code)?|error(?: code)?)\s*[:=]?\s*)"
                             r"([45]\d\d)(?=\s|:|$)", text)
    if status_match:
        code = int(status_match.group(1))
        return "rate_limit" if code == 429 else "upstream" if code in TRANSIENT_STATUS else ""
    if re.search(r"\b(?:rate[ _-]limit(?:ed|ing)?(?:[ _-](?:error|exceeded))?|too many requests)\b", text):
        return "rate_limit"
    if re.search(r"\b(?:overloaded(?:_error)?|(?:internal[ _])?server[ _]error|temporarily unavailable"
                 r"|(?:gateway|request|connection)[ _]timeout|timed out|api_error)\b", text) or text == "timeout":
        return "upstream"
    return ""


def parse_retry_after(error: object) -> float | None:
    """Extract retry delay in seconds from ``retry-after-ms`` or ``retry-after`` headers.

    Follows RFC 9110 + Anthropic/OpenAI SDK convention:
    1. ``retry-after-ms`` (milliseconds -> seconds)
    2. numeric ``retry-after`` (seconds)
    3. HTTP-date ``retry-after`` (delta from current UTC time, clamped >= 0)
    """
    try:
        headers = getattr(getattr(error, "response", None), "headers", None)
        if headers is None:
            return None
        ms_value = headers.get("retry-after-ms")
        if ms_value is not None:
            try:
                seconds = float(ms_value) / 1000.0
                if math.isfinite(seconds) and seconds >= 0:
                    return seconds
            except (TypeError, ValueError, OverflowError):
                pass
        value = headers.get("retry-after")
        if value is None:
            return None
        try:
            seconds = float(value)
            if math.isfinite(seconds):
                return max(0.0, seconds)
            return None
        except ValueError:
            parsed = parsedate_to_datetime(str(value).strip())
            if parsed is None:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
