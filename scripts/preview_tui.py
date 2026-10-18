"""终端界面预览：无头渲染 + 导出 SVG，用于改版前后对比。

不打开真实终端窗口，也不发任何网络请求：用一个假的 provider 只做渲染，
把一段有代表性的对话（用户消息 / 思考 + 工具调用 / Markdown 回复 / 代码块）
铺进 transcript，再调用 Textual 的 export_screenshot() 导出 SVG。

用法：
    .venv/Scripts/python scripts/preview_tui.py out.svg [宽] [高]
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from codepulse.config import ProviderConfig  # noqa: E402
from codepulse.memory import MemoryManager  # noqa: E402
from codepulse.tool import new_default_registry  # noqa: E402
from codepulse.tui.app import CodePulseApp  # noqa: E402
from codepulse.tui.view import (  # noqa: E402
    assistant_block,
    status_line,
    tool_line,
    user_block,
)

SAMPLE_REPLY = """我已经分析了当前项目的代码结构，下面是详细说明：

## 项目概述

这是一个基于 Python 的终端 AI Agent 项目，主要实现了 CodePulse 的核心功能，
包括对话、工具调用、插件系统等。

## 目录结构

```text
codepulse/
├── src/            # 源代码目录
│   ├── core/       # 核心模块（对话、模型、工具调用）
│   └── tui/        # 终端界面渲染
└── tools/          # 内置工具
```

## 核心模块

- `agent.py`：连续工具调用循环
- `permission.py`：权限引擎
"""


class FakeProvider:
    """只提供渲染需要的字段，不构造任何网络客户端。"""

    def __init__(self, config: ProviderConfig) -> None:
        self.name = config.name
        self.model = config.model
        self.context_window = 128_000
        self._max_output_tokens = 4096


def _seed(app: CodePulseApp) -> None:
    """铺一段有代表性的对话：用户消息 / 思考 / 工具清单 / 回复。

    刻意不铺工具结果——成功工具只留一行状态，这是当前界面的既定行为
    （失败才会补结果行），预览图要和真实界面一致。
    """
    width = app.size.width
    log = app.query_one("#log")
    log.write(user_block("分析当前项目的代码结构，并给出详细说明"))
    log.write(status_line("⠹", "Thinking", 12))
    for name, arguments, status, duration in (
        ("grep", {"pattern": "src/**/*.py"}, "ok", 2.3),
        ("read_file", {"path": "package.json"}, "ok", 0.8),
        ("glob", {"pattern": "src/"}, "ok", 1.1),
    ):
        log.write(tool_line(name, arguments, status=status, duration=duration, width=width))
    log.write(tool_line("grep", {"pattern": "PermissionEngine"},
                        status="running", frame="⠹", duration=0.6, width=width))
    log.write(assistant_block(SAMPLE_REPLY))


async def render(out: Path, width: int, height: int) -> None:
    with TemporaryDirectory(prefix="codepulse-preview-") as temporary:
        root = Path(temporary)
        (root / "pyproject.toml").write_bytes((ROOT / "pyproject.toml").read_bytes())

        import codepulse.tui.app as tui_app

        tui_app.new_provider = FakeProvider  # type: ignore[assignment]
        app = CodePulseApp(
            [ProviderConfig("demo", "openai", "unused", "gpt-5.6-sol")],
            registry=new_default_registry(root),
            preferences_path=str(root / "settings.yaml"),
        )
        app.memory_manager = MemoryManager(root, user_dir=root / ".codepulse" / "user-memory")
        app.instruction_text = ""

        async with app.run_test(size=(width, height)) as pilot:
            await pilot.pause()
            _seed(app)
            await pilot.pause()
            svg = app.export_screenshot(title="CodePulse")
            # 预览专用，两处修补，都只作用于导出的 SVG，不影响程序输出：
            # 1) 导出的 SVG 只声明 Fira Code，无头浏览器里没有中文字形会全变方块，
            #    补一条 CJK 回退栈；
            # 2) Rich 给每段文本只写了 textLength，没有 lengthAdjust，浏览器默认只
            #    调字距、不压字形，而 CJK 字形宽 1em（20px）远大于单元格（12.2px），
            #    于是中文互相叠在一起。补 spacingAndGlyphs 让字形压进单元格，
            #    预览图才能反映真实终端里的排版。
            svg = svg.replace(
                "Fira Code, monospace",
                '"Fira Code", "NSimSun", "SimSun", Consolas, monospace',
            )
            svg = svg.replace(' textLength="', ' lengthAdjust="spacingAndGlyphs" textLength="')
            out.write_text(svg, encoding="utf-8")


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / ".codepulse" / "ui-preview" / "tui.svg"
    width = int(sys.argv[2]) if len(sys.argv) > 2 else 110
    height = int(sys.argv[3]) if len(sys.argv) > 3 else 36
    out.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(render(out, width, height))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
