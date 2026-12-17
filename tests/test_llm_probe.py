"""`llm.probe` 单测：一次最小真实请求 → 一句人话。

「测试连接」按钮的可信度全在这里，所以两条都要钉住：
1. 各类失败必须映射成**指向正确排查方向**的中文提示（503 不能说成"网络错误"，
   否则用户会去查代理而不是等上游恢复）；
2. 探测请求本身要**收窄**（关思考、压输出预算），不能拿用户的 4096 token 配置
   去打一发。
"""

from __future__ import annotations

import asyncio

import pytest

from codepulse.config import ProviderConfig
from codepulse.llm import StreamEnd, TextDelta
from codepulse.llm import probe as probe_module
from codepulse.llm.errors import (
    AuthenticationError,
    NetworkError,
    PromptTooLongError,
    RateLimitError,
    UpstreamError,
)
from codepulse.llm.probe import DEFAULT_PROBE_TIMEOUT, PROBE_PROMPT, probe_provider


def make_config(**overrides) -> ProviderConfig:
    base = dict(name="probe", protocol="openai-compat", api_key="sk-test",
                model="test-model", base_url="https://example.test/v1")
    base.update(overrides)
    return ProviderConfig(**base)  # type: ignore[arg-type]


class FakeProvider:
    """最小的 `Provider`：按脚本产出事件或抛异常。"""

    def __init__(self, *, events=(), error: BaseException | None = None, delay: float = 0.0):
        self.events = list(events)
        self.error = error
        self.delay = delay
        self.requests: list[object] = []

    async def stream(self, request):
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        for event in self.events:
            yield event


@pytest.fixture
def install(monkeypatch):
    """装一个假 provider，并把 `probe_provider` 实际传进去的 cfg 记录下来。"""
    captured: dict[str, object] = {}

    def factory(cfg):
        captured["cfg"] = cfg
        return captured["provider"]

    monkeypatch.setattr(probe_module, "new_provider", factory)
    return captured


def test_success_reports_ok(install):
    install["provider"] = FakeProvider(events=[TextDelta("OK"), StreamEnd()])
    ok, message = probe_provider(make_config())
    assert ok is True
    assert "连接正常" in message


def test_success_even_when_body_is_empty(install):
    """有的中转站会吞掉极短回复；只收到 StreamEnd 也算连通。"""
    install["provider"] = FakeProvider(events=[StreamEnd()])
    ok, _ = probe_provider(make_config())
    assert ok is True


def test_probe_narrows_thinking_and_output_budget(install):
    """探测请求必须关掉思考、把输出预算压到 32——不能沿用用户配置。"""
    install["provider"] = FakeProvider(events=[StreamEnd()])
    probe_provider(make_config(model='deepseek-flash', thinking=True, max_output_tokens=4096))
    cfg = install["cfg"]
    assert cfg.thinking is False
    assert cfg.max_output_tokens == 32
    # 其余字段原样带过去，否则验的就不是用户填的东西了。
    assert cfg.model == "deepseek-flash"
    assert cfg.api_key == "sk-test"
    assert cfg.base_url == "https://example.test/v1"


def test_probe_does_not_request_unsupported_none_for_mandatory_reasoning_models(install):
    install['provider'] = FakeProvider(events=[StreamEnd()])
    ok, _ = probe_provider(make_config(protocol='openai', model='gpt-6.1-sol'))
    assert ok
    assert install['cfg'].thinking is None


def test_probe_prompt_asks_for_a_two_letter_reply(install):
    install["provider"] = FakeProvider(events=[StreamEnd()])
    probe_provider(make_config())
    request = install["provider"].requests[0]
    assert request.messages[-1].content == PROBE_PROMPT


# ── 失败映射 ────────────────────────────────────────────────

def test_authentication_failure_points_at_the_key(install):
    install["provider"] = FakeProvider(error=AuthenticationError("401"))
    ok, message = probe_provider(make_config())
    assert ok is False
    assert "API Key" in message


def test_rate_limit_message(install):
    install["provider"] = FakeProvider(error=RateLimitError("429", retry_after=3.0))
    ok, message = probe_provider(make_config())
    assert ok is False
    assert "限流" in message


def test_upstream_failure_is_not_reported_as_a_network_problem(install):
    """`UpstreamError` 是 `NetworkError` 的子类——分支顺序错了就会说成"网络不通"。"""
    install["provider"] = FakeProvider(error=UpstreamError("503"))
    ok, message = probe_provider(make_config())
    assert ok is False
    assert "上游" in message
    assert "网络不通" not in message


def test_network_failure_points_at_endpoint_and_proxy(install):
    install["provider"] = FakeProvider(error=NetworkError("dns"))
    ok, message = probe_provider(make_config())
    assert ok is False
    assert "网络不通" in message


def test_context_overflow_message(install):
    install["provider"] = FakeProvider(error=PromptTooLongError("too long"))
    ok, message = probe_provider(make_config())
    assert ok is False
    assert "上下文窗口" in message


def test_timeout_is_reported_with_the_configured_seconds(install):
    install["provider"] = FakeProvider(delay=5.0)
    ok, message = probe_provider(make_config(), timeout=0.05)
    assert ok is False
    assert "0 秒没有响应" in message


def test_unexpected_exception_becomes_one_line(install):
    """SDK 之外的意外也不能把堆栈甩到界面上。"""
    install["provider"] = FakeProvider(error=ValueError("boom"))
    ok, message = probe_provider(make_config())
    assert ok is False
    assert message == "ValueError: boom"


def test_default_timeout_is_generous_enough_for_a_real_round_trip():
    assert DEFAULT_PROBE_TIMEOUT >= 10.0


# ── 延迟与状态码归类 ────────────────────────────────────────

def test_success_reports_latency(install):
    """同一条线路"能不能用"之外，最有用的信息就是快慢。"""
    install["provider"] = FakeProvider(events=[TextDelta("OK"), StreamEnd()])
    ok, message = probe_provider(make_config())
    assert ok is True and "ms" in message


def _status_error(status: int) -> BaseException:
    """构造"适配器 LLMError + SDK 异常带状态码"的形状。

    适配器把 SDK 异常包成自己的 `LLMError` 并 `raise ... from e`，状态码留在
    `__cause__` 上——探测就是从这里取状态码的，所以测试也要照这个形状造。
    """
    cause = type("SDKError", (Exception,), {"status_code": status})("boom")
    error = probe_module.LLMError(f"OpenAI API 错误：{cause}")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("status,expected", [
    (404, "404"),
    (403, "403"),
    (400, "400"),
])
def test_http_status_is_translated_into_an_actionable_hint(install, status, expected):
    install["provider"] = FakeProvider(error=_status_error(status))
    ok, message = probe_provider(make_config())
    assert ok is False
    assert expected in message
    # 404 不该被说成密钥问题：那会把用户带去重填 Key。
    if status == 404:
        assert "API Key" not in message


def test_mandatory_reasoning_model_uses_generous_probe_budget_and_accepts_incomplete(install):
    """强制思考模型探测不能用 32 token 饿死思考，且撞上 ResponseIncompleteError 应判为已连通。"""
    from codepulse.llm.errors import ResponseIncompleteError

    install["provider"] = FakeProvider(error=ResponseIncompleteError("Chat Completions 响应不完整：length"))
    ok, message = probe_provider(make_config(protocol="openai", model="gpt-6.1-sol"))
    assert ok is True
    assert "连接正常" in message
    assert install["cfg"].max_output_tokens >= 512


def test_openai_compat_auth_error_attributes_actual_endpoint_host():
    """兼容端点 401 必须点名实际请求端点，未配 base_url 时明确提醒默认请求了 OpenAI。"""
    import httpx
    import openai as _openai
    from codepulse.llm import Message, Request
    from codepulse.llm.openai_compat_provider import OpenAICompatProvider

    def _run_with(base_url):
        p = OpenAICompatProvider(make_config(base_url=base_url))

        async def _boom(**_kwargs):
            req = httpx.Request("POST", (base_url or "https://api.openai.com/v1") + "/chat/completions")
            resp = httpx.Response(401, request=req)
            raise _openai.AuthenticationError("Incorrect API key", response=resp, body=None)

        p._client.chat.completions.create = _boom
        async def _consume():
            async for _ in p.stream(Request(messages=[Message(role="user", content="hi")])):
                pass
        with pytest.raises(AuthenticationError) as exc_info:
            asyncio.run(_consume())
        return str(exc_info.value)

    relay_msg = _run_with("https://relay.custom.test/v1")
    assert "relay.custom.test" in relay_msg
    assert "OpenAI 认证失败" not in relay_msg

    default_msg = _run_with(None)
    assert "api.openai.com" in default_msg
    assert "base_url" in default_msg
