"""一次性连通性探测：用最小请求验证一份 provider 配置能不能真正跑通。

设置界面里的「测试连接」按钮走这里。它必须回答的是**用户真正关心的问题**——
"我填的 key、端点、模型名，现在能不能用"——所以是一次真实的 API 调用，
而不是 ping 端点或查 `/models`：中转站的鉴权、模型名拼写、协议是否对得上，
只有真发一轮才能同时验证。

成本控制：输出预算压到 32 token，提示词只要求回两个字。
配置收窄两处——关掉 thinking（Anthropic 的思考预算要求 ``max_tokens > 1024``，
探测不需要它）、固定小输出预算（不沿用用户配置，免得一次探测烧掉 4096 token）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
import time

from ..config import ProviderConfig
from ..reasoning import can_disable_thinking, reasoning_options
from ..runtime_services import close_provider
from . import Message, Request, StreamEnd, new_provider, safe_error_text
from .errors import (
    AuthenticationError,
    LLMError,
    NetworkError,
    PromptTooLongError,
    RateLimitError,
    ResponseIncompleteError,
    UpstreamError,
)

PROBE_PROMPT = "只回复 OK 两个字母，不要任何其他内容。"
_PROBE_OUTPUT_TOKENS = 32
# 强制思考模型（如 o1 / gpt-5-pro / deepseek-reasoner）无法关闭推理，32 token 预算
# 很容易被思考过程吃光撞上 length 截断；抬到 512 既保证成本极低又避免误报失败。
_MANDATORY_REASONING_PROBE_TOKENS = 512
DEFAULT_PROBE_TIMEOUT = 25.0


def _status_of(exc: BaseException) -> int | None:
    """取出 HTTP 状态码。

    适配器抛的是自己的 :class:`LLMError`，状态码留在 ``__cause__`` 指向的 SDK
    异常上；探到这里来取，就不用为了"给探测分个类"去改三个适配器。
    """
    for candidate in (exc, exc.__cause__):
        status = getattr(candidate, "status_code", None)
        if isinstance(status, int):
            return status
    return None


def _describe(exc: LLMError) -> str:
    """把 404 / 403 / 400 翻译成"接下来该改什么"。

    这三种在探测里最常见，而适配器把它们统一成一句"API 错误"：用户看到
    `Error code: 404` 只会去怀疑密钥，实际原因是地址多了一段 `/v1` 或模型名拼错。
    """
    status = _status_of(exc)
    if status == 404:
        return "接口地址或模型不存在（404）：请确认地址里的 /v1 是否多余、模型 ID 是否拼对"
    if status == 403:
        return "无权访问该模型（403）：密钥有效，但当前套餐不包含它"
    if status == 400:
        return f"请求被拒绝（400）：{exc}"
    return str(exc)


async def _probe_async(cfg: ProviderConfig, timeout: float) -> None:
    provider = new_provider(cfg)
    request = Request(messages=[Message(role="user", content=PROBE_PROMPT)])

    async def consume() -> None:
        # 收到 StreamEnd 即算这一轮跑完；正文内容不重要，拿不到也无所谓
        # （有些中转站会吞掉极短回复，但连接与鉴权已经验证过了）。
        stream = provider.stream(request)
        try:
            async for event in stream:
                if isinstance(event, StreamEnd):
                    return
        finally:
            aclose = getattr(stream, "aclose", None)
            if callable(aclose):
                res = aclose()
                if hasattr(res, "__await__"):
                    await res

    try:
        await asyncio.wait_for(consume(), timeout=timeout)
    finally:
        try:
            await close_provider(provider)
        except Exception:
            logging.getLogger(__name__).debug("关闭探测客户端失败", exc_info=True)


def probe_provider(
    cfg: ProviderConfig, *, timeout: float = DEFAULT_PROBE_TIMEOUT
) -> tuple[bool, str]:
    """跑一次最小请求，返回 ``(是否可用, 面向用户的说明)``。

    阻塞式接口：界面把它放进工作线程里调，避免卡住事件循环。
    所有失败都转成一句人话，绝不把 SDK 异常抛给界面。
    """
    known_switch = bool(reasoning_options(cfg)) or cfg.protocol == 'anthropic'
    disableable = can_disable_thinking(cfg)
    probe_tokens = _PROBE_OUTPUT_TOKENS if disableable else _MANDATORY_REASONING_PROBE_TOKENS
    probe_cfg = replace(
        cfg,
        thinking=False if known_switch and disableable else None,
        max_output_tokens=probe_tokens,
    )
    started = time.perf_counter()
    try:
        asyncio.run(_probe_async(probe_cfg, timeout))
    except ResponseIncompleteError:
        # 仅在探测阶段触发输出上限截断（如强制思考模型耗尽探测预算）：鉴权、端点和模型
        # 本身都已正常响应流式输出，不应误判为连接失败。
        elapsed = int((time.perf_counter() - started) * 1000)
        return True, f"连接正常，模型已成功响应 · {elapsed} ms"
    except AuthenticationError as exc:
        return False, f"认证失败，请检查 API Key：{exc}"
    except RateLimitError as exc:
        return False, f"请求被限流，稍后再试：{exc}"
    except PromptTooLongError as exc:
        return False, f"超出上下文窗口：{exc}"
    except UpstreamError as exc:
        return False, f"上游服务暂时不可用：{exc}"
    except NetworkError as exc:
        return False, f"网络不通，请检查接口地址与代理：{exc}"
    except TimeoutError:
        return False, f"超过 {timeout:.0f} 秒没有响应，请检查接口地址"
    except LLMError as exc:
        return False, _describe(exc)
    except Exception as exc:  # 兜底：SDK 之外的意外也要变成一句人话
        return False, f"{type(exc).__name__}: {safe_error_text(exc)}"
    # 延迟一起报出来：同一个模型换两条线路时，"能用"之外最有用的信息就是快慢。
    elapsed = int((time.perf_counter() - started) * 1000)
    return True, f"连接正常，模型已成功响应 · {elapsed} ms"


__all__ = ["DEFAULT_PROBE_TIMEOUT", "PROBE_PROMPT", "probe_provider"]
