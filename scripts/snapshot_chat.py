"""聊天区渲染快照：改样式/布局后用来证明"像素没变"。

    .venv/Scripts/python.exe scripts/snapshot_chat.py out_dir

产出三张图（浅色、深色、长会话底部）与一份 json（尺寸 + md5）。改动前后各跑一次，
对比 md5 即可判断视觉是否等价；数字不同就把两张图叠起来看。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu --no-sandbox")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

MESSAGES = [
    ("user", "帮我把 build 脚本里的路径改成绝对路径"),
    ("assistant", "已经改好了。\n\n改动只有一处：`build.sh` 里 `cd ..` 换成 `cd \"$(dirname \"$0\")/..\"`。\n\n```bash\ncd \"$(dirname \"$0\")/..\"\npython -m build\n```\n\n这样从任何目录调用都对。"),
    ("user", "再跑一遍测试"),
    ("assistant", "17 个用例全过，耗时 2.1 s。"),
]

# 对照组开关：SNAP_NO_HOLD=1 时关掉"批量恢复挂起排版控制器"，用来证明
# 优化前后渲染一致（两张图的 md5 应当相同）。
if os.environ.get("SNAP_NO_HOLD") == "1":
    from codepulse.desktop.theme import desktop_scaling

    desktop_scaling.controller = lambda app=None: None


def _digest(image) -> dict:
    data = bytes(image.constBits())
    return {"w": image.width(), "h": image.height(), "md5": hashlib.md5(data).hexdigest()}


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "output/chat-snapshots")
    out.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix="codepulse-snap-"))
    os.environ["CODEPULSE_HOME"] = str(home)

    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")

    from codepulse.desktop import desktop_glass
    from codepulse.desktop.theme import desktop_theme as theme
    from codepulse.desktop.chat import desktop_chat

    # 消息行的时间戳取 datetime.now()，不钉死的话每次运行都差那三处时间文本，
    # md5 永远对不上、像素对比全是噪声。
    desktop_chat.message_clock = lambda *a, **k: "10月19日 11:05"

    desktop_glass.load = lambda _p: SimpleNamespace(providers=[SimpleNamespace(name="local", model="m")])
    # 项目名来自目录名，随机 mkdtemp 会让整窗截图每次都不同（标题栏与项目行）。
    # 固定在临时 home 下的同一个目录，两次运行的整窗 md5 才可比。
    project = home / "project"
    project.mkdir(parents=True, exist_ok=True)
    window = desktop_glass.SilverDesktopApp(project)
    window.user_config_path = home / "config.yaml"
    window.resize(1080, 760)
    window.show()
    app.processEvents()

    transcript = window.transcript
    with transcript.restore_batch():
        for role, text in MESSAGES:
            transcript.start_message(role, text)
    for _ in range(4):
        app.processEvents()

    report = {}
    shot = window.grab()
    shot.save(str(out / "light.png"))
    report["light"] = _digest(shot.toImage())
    # 聊天区单独抓一张：欢迎页盖在上面时，整窗截图看不到任何消息。
    chat = transcript.viewport().grab()
    chat.save(str(out / "chat-light.png"))
    report["chat_light"] = _digest(chat.toImage())

    # 长会话：塞满可视区，验证滚动与行距在批量构造后仍然一致。
    with transcript.restore_batch():
        for i in range(40):
            transcript.start_message("user", f"第 {i} 条：把这一步的输出贴给我")
            transcript.start_message("assistant", f"第 {i} 条回复：结果见上，命令已跑完。")
    for _ in range(4):
        app.processEvents()
    shot = window.grab()
    shot.save(str(out / "long.png"))
    report["long"] = _digest(shot.toImage())
    chat = transcript.viewport().grab()
    chat.save(str(out / "chat-long.png"))
    report["chat_long"] = _digest(chat.toImage())

    theme.set_theme("dark", app=app)
    for _ in range(4):
        app.processEvents()
    shot = window.grab()
    shot.save(str(out / "dark.png"))
    report["dark"] = _digest(shot.toImage())
    chat = transcript.viewport().grab()
    chat.save(str(out / "chat-dark.png"))
    report["chat_dark"] = _digest(chat.toImage())

    (out / "snapshots.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    for key, value in report.items():
        print(f"{key:6s} {value['w']}x{value['h']}  {value['md5']}")
    print("->", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
