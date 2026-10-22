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
from dataclasses import replace

from ..config import ProviderConfig
from ..reasoning import can_disable_thinking, reasoning_options
from . import Message, Request, StreamEnd, System, new_provider
from .errors import (
    AuthenticationError,
    LLMError,
    NetworkError,
    PromptTooLongError,
    RateLimitError,
    UpstreamError,
)

PROBE_PROMPT = "只回复 OK 两个字母，不要任何其他内容。"
_PROBE_OUTPUT_TOKENS = 32
DEFAULT_PROBE_TIMEOUT = 25.0


async def _probe_async(cfg: ProviderConfig, timeout: float) -> None:
    provider = new_provider(cfg)
    request = Request(messages=[Message(role="user", content=PROBE_PROMPT)])

    async def consume() -> None:
        # 收到 StreamEnd 即算这一轮跑完；正文内容不重要，拿不到也无所谓
        # （有些中转站会吞掉极短回复，但连接与鉴权已经验证过了）。
        async for event in provider.stream(request):
            if isinstance(event, StreamEnd):
                return

    await asyncio.wait_for(consume(), timeout=timeout)


def probe_provider(
    cfg: ProviderConfig, *, timeout: float = DEFAULT_PROBE_TIMEOUT
) -> tuple[bool, str]:
    """跑一次最小请求，返回 ``(是否可用, 面向用户的说明)``。

    阻塞式接口：界面把它放进工作线程里调，避免卡住事件循环。
    所有失败都转成一句人话，绝不把 SDK 异常抛给界面。
    """
    known_switch = bool(reasoning_options(cfg)) or cfg.protocol == 'anthropic'
    probe_cfg = replace(cfg, thinking=False if known_switch and can_disable_thinking(cfg) else None,
                        max_output_tokens=_PROBE_OUTPUT_TOKENS)
    try:
        asyncio.run(_probe_async(probe_cfg, timeout))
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
        return False, str(exc)
    except Exception as exc:  # 兜底：SDK 之外的意外也要变成一句人话
        return False, f"{type(exc).__name__}: {exc}"
    return True, "连接正常，模型已成功响应"


__all__ = ["DEFAULT_PROBE_TIMEOUT", "PROBE_PROMPT", "probe_provider"]
