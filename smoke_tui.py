"""无头 TUI 端到端冒烟：真实中转站 + 真实界面组件，但不打开终端窗口。

场景：
  1. 纯对话两轮（验证上下文记忆："记住 42"）
  2. 工具调用单轮闭环（模型请求 read → 执行 → 结果回灌 → 最终答复）

用法：.venv/Scripts/python smoke_tui.py
使用临时工作目录，退出时清理测试会话、输入历史和笔记；真实 API 会消耗 token。
"""

import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from codepulse.config import load, user_config_path
from codepulse.memory import MemoryManager
from codepulse.tool import new_default_registry
from codepulse.tui.app import InputArea, CodePulseApp


async def _submit_and_wait(pilot, app, text: str, seconds: int = 180) -> None:
    """提交一条消息并等待本轮结束（stream_task 归 None）。"""
    before = len(app.conversation.messages())
    app.query_one("#input", InputArea).load_text(text)
    await pilot.press("enter")
    await pilot.pause()
    # A fast response may finish before pilot.pause() returns.
    assert len(app.conversation.messages()) > before, "提交后应保存用户消息"
    for _ in range(seconds * 10):
        await pilot.pause(0.1)
        if app.stream_task is None:
            return
    raise AssertionError(f"{seconds} 秒内本轮未结束")


async def main() -> None:
    project_root = Path(__file__).resolve().parent
    project_cfg = project_root / ".codepulse" / "config.yaml"
    cfg_path = user_config_path() if os.environ.get("CODEPULSE_HOME") or not project_cfg.exists() else project_cfg
    cfg = load(cfg_path)
    with TemporaryDirectory(prefix="codepulse-smoke-") as temporary:
        root = Path(temporary)
        (root / "pyproject.toml").write_bytes((project_root / "pyproject.toml").read_bytes())
        # Select the first configured provider explicitly; all runtime state
        # belongs to the temporary workspace, including user-scope memories.
        app = CodePulseApp(cfg.providers[:1], registry=new_default_registry(root))
        app.memory_manager = MemoryManager(root, user_dir=root / ".codepulse" / "user-memory")
        app.instruction_text = ""
        await run_scenarios(app)


async def run_scenarios(app: CodePulseApp) -> None:

    async with app.run_test() as pilot:
        await pilot.pause()
        if app.provider is None:  # 多 provider 配置：在选择屏选第一个
            await pilot.press("enter")
            await pilot.pause()
        assert app.provider is not None, "provider 未就绪"

        # 场景 1：两轮纯对话（上下文记忆）
        await _submit_and_wait(pilot, app, "本次对话的测试数字是 42，下一条消息会询问这个数字。")
        await _submit_and_wait(pilot, app, "上一条消息的测试数字是多少？只回答数字。")
        history = app.conversation.messages()
        assert history[3].role == "assistant" and "42" in history[3].content, \
            f"第二轮未引用前文: {history[3].content!r}"

        # 场景 2：工具调用单轮闭环
        await _submit_and_wait(
            pilot, app,
            "用 read 工具读取 pyproject.toml，然后告诉我项目名叫什么。",
        )
        history = app.conversation.messages()
        tool_round = [m for m in history if getattr(m, "tool_uses", None)]
        assert tool_round, "模型没有发起工具调用"
        last = history[-1]
        assert last.role == "assistant" and "codepulse" in last.content.lower(), \
            f"最终答复未基于工具结果: {last.content!r}"

    print("✅ 无头 TUI 端到端通过（纯对话 ×2 + 工具调用闭环）")
    print(f"   对话消息数: {len(app.conversation.messages())}")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
