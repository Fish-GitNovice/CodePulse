"""用当前配置的真实模型跑一次「你的能力怎么样」，验证提示词改版后的回答形态。

用法（在项目根）：
    .venv/Scripts/python.exe scripts/verify_prompt_voice.py ["你的能力怎么样"]

脚本不打印任何密钥；请求头里的 system 会写到 .codepulse/ui-preview/prompt-voice/。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from codepulse import config  # noqa: E402
from codepulse.agent import Agent, PlanMode  # noqa: E402
from codepulse.conversation import Conversation  # noqa: E402
from codepulse.llm import new_provider  # noqa: E402
from codepulse.tool import new_default_registry  # noqa: E402

QUESTION = sys.argv[1] if len(sys.argv) > 1 else "你的能力怎么样"
# --model=qwen3.6-max 临时覆盖模型名做 A/B 对比，不改动用户配置。
MODEL_OVERRIDE = next((arg.split('=', 1)[1] for arg in sys.argv[2:] if arg.startswith('--model=')), None)


def main() -> int:
    path = config.resolve_config_path(ROOT)
    if path is None:
        print("找不到 .codepulse/config.yaml，先在设置页配一个模型。")
        return 2
    cfg = config.load(path, project_root=ROOT)
    if not cfg.providers:
        print("配置里没有 providers。")
        return 2
    provider_cfg = cfg.providers[0]
    if MODEL_OVERRIDE:
        import dataclasses
        provider_cfg = dataclasses.replace(provider_cfg, model=MODEL_OVERRIDE)
    print(f"provider={provider_cfg.name} model={provider_cfg.model} protocol={provider_cfg.protocol}")

    provider = new_provider(provider_cfg)
    # 桌面端会给主 Agent 配一个尾部审校器（删掉自行添加的邀约/推销尾话），
    # 只验证生成结果会高估残留。这里照 desktop_loop 的方式补上同一路配置。
    reviewer = None
    try:
        from codepulse.desktop.shell.desktop_loop import DesktopProvider
        from codepulse.reasoning import background_config

        review_config = background_config(provider_cfg, max_output_tokens=1024)
        reviewer = DesktopProvider(new_provider(review_config), review_config)
    except Exception as exc:  # 配置不完整时退化为不带审校的验证
        print("尾部审校器未启用:", type(exc).__name__)
    registry = new_default_registry(ROOT)
    conversation = Conversation()
    conversation.add_user(QUESTION)
    agent = Agent(provider, registry, version="verify", reply_review_provider=reviewer)

    async def run():
        return [event async for event in agent.run(conversation, PlanMode.NORMAL)]

    events = asyncio.run(run())
    failures = [event.err for event in events if getattr(event, "err", None)]
    if failures:
        print("请求失败:", failures[0])
        return 1

    reply = conversation.history[-1].content
    print("=" * 70)
    print(reply)
    print("=" * 70)
    print(f"回答长度 {len(reply)} 字符，含列表项 {sum(1 for line in reply.splitlines() if line.lstrip().startswith(('- ', '* ', '• ')))} 条")
    print(f"尾部审校 status={getattr(agent, 'reply_review_status', 'n/a')} "
          f"耗时={getattr(agent, 'reply_review_elapsed_ms', 0):.0f}ms")

    out = ROOT / ".codepulse" / "ui-preview" / "prompt-voice"
    out.mkdir(parents=True, exist_ok=True)
    request = getattr(provider, "requests", None)
    system = getattr(agent, "system", "")
    (out / "system.txt").write_text(system if isinstance(system, str) else str(system), encoding="utf-8")
    (out / "reply.txt").write_text(reply, encoding="utf-8")
    print("已写出", out / "reply.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
