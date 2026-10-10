"""LLM 错误分类：SDK 异常 → 业务异常，上层据此决定提示/重试策略。

分类在适配器的 except 块里完成，三个协议的异常统一归到这一组，
上层不需要区分错误来自哪家 SDK。
"""


class LLMError(Exception):
    """LLM 调用错误的基类。"""


class AuthenticationError(LLMError):
    """401 / API key 无效。上层应提示检查配置。"""


class RateLimitError(LLMError):
    """429 / 限流。retry_after 来自响应头（单位秒），可能为 None。"""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class NetworkError(LLMError):
    """连接失败 / 网络异常（代理挂掉、DNS 失败等）。"""


class UpstreamError(NetworkError):
    """上游 5xx / 529 overloading：服务端暂时故障，与本地网络无关。

    继承 NetworkError，所以既有的 ``except (RateLimitError, NetworkError)``
    重试分支不用改；上层需要区分措辞时（"网络错误" vs "上游不可用"）
    再单独判它。把 503 说成"网络错误"会把用户带去查代理/DNS，方向是错的。
    """


class PromptTooLongError(LLMError):
    """Provider rejected a request because it exceeded the context window."""


# 瞬时上游故障的状态码：网关/上游 5xx、以及 Anthropic 的 529 overloading。
# 这些统一归入 NetworkError 家族，交给 Agent 的重试循环自动重试；
# 归成基类 LLMError 会被当作终态失败直接抛给用户（中转站抖一下就失败）。
TRANSIENT_STATUS: frozenset[int] = frozenset({500, 502, 503, 504, 529})
