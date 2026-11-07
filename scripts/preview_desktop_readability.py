"""对话区可读性预览：用**已保存的外观**（主题 / 壁纸 / 玻璃不透明度 / 字号）渲染真实窗口。

用法：
    .venv/Scripts/python scripts/preview_desktop_readability.py
    .venv/Scripts/python scripts/preview_desktop_readability.py --theme light

输出到 `.codepulse/ui-preview/reading-lane/`。沙箱只**读**用户设置（不写），
项目目录也建在沙箱里，不会碰真实会话。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QPoint, QRect, QThreadPool, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from _desktop_qa import isolate_desktop_settings  # noqa: E402
from codepulse.desktop import desktop_glass
from codepulse.desktop.chat import desktop_scrim  # noqa: E402
from codepulse.agent import ToolPhase, ToolEvent  # noqa: E402
from codepulse.desktop.theme.desktop_typography import load_bundled_fonts, text_font  # noqa: E402
from codepulse.tool import Result  # noqa: E402

WEATHER = ("玉林明天（10月19日）预计有小到中雨，气温约 23~33°C，降水概率 55%。"
           "出门带伞以防万一。\n\n来源：Open-Meteo 天气预报")
SEARCH_REPLY = ("「少羽」这个名字可能对应不止一位主播。我刚才检索到的结果没有找到"
                "能确认具体是哪位的可靠信息。你说的是哪个平台的少羽，或者能给个账号名 / 主页链接吗？")


def build_conversation(window):
    """两轮对话：一轮带工具过程与耗时，一轮纯文本——覆盖截图里的两种行。"""
    window.transcript.start_message("user", "玉林明天天气这什么样")
    reply = window.transcript.start_message("assistant", WEATHER)
    reply.add_activity()
    activity = reply.activity
    activity.tool_event(ToolEvent("t1", "get_weather", {"city": "玉林"}, ToolPhase.END,
                                  Result('{"status":"ok","地点":"广西玉林"}', False)))
    activity.finish(elapsed_seconds=16)
    window.transcript.start_message("user", "你知道网络主播少羽吗")
    reply2 = window.transcript.start_message("assistant", SEARCH_REPLY)
    reply2.add_activity()
    activity2 = reply2.activity
    activity2.tool_event(ToolEvent("t2", "web_search", {"query": "网络主播 少羽"}, ToolPhase.END,
                                   Result('{"provider":"bing","results":[]}', False)))
    activity2.finish(elapsed_seconds=18)
    window._set_chat_mode(True)
    window._set_chat_title("界面可读性预览")


def capture(window, output: Path, name: str):
    frame = window.grab()
    frame.save(str(output / f"{name}.png"))
    # 预览用的小图：整图 2400px 宽在对话框里会被二次缩放，看着像重影；
    # 这里主动缩到 1200 宽，1:1 看细节时仍看上面那张原图。
    frame.scaled(1200, round(1200 * frame.height() / frame.width()),
                 Qt.AspectRatioMode.KeepAspectRatio,
                 Qt.TransformationMode.SmoothTransformation).save(str(output / f"{name}-view.png"))
    scale = frame.devicePixelRatio()
    point = window.chat_panel.mapTo(window, QPoint())
    region = QRect(round(point.x() * scale), round(point.y() * scale),
                   round(window.chat_panel.width() * scale), round(window.chat_panel.height() * scale))
    crop = frame.copy(region)
    crop.save(str(output / f"{name}-chat.png"))
    crop.scaled(860, round(860 * crop.height() / crop.width()),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation).save(str(output / f"{name}-chat-view.png"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", choices=["keep", "light", "dark"], default="keep",
                        help="默认 keep：沿用你已保存的主题与壁纸")
    parser.add_argument("--width", type=int, default=1600)
    parser.add_argument("--height", type=int, default=900)
    args = parser.parse_args()

    sandbox = isolate_desktop_settings(theme=args.theme)
    project = sandbox / "CodePulse"
    project.mkdir(parents=True, exist_ok=True)
    desktop_glass.load = lambda _path: SimpleNamespace(providers=[
        SimpleNamespace(name="local", model="gpt-5.6-sol", protocol="openai", context_window=300_000)])
    desktop_glass.SilverDesktopApp._restore_project_view = lambda self: None
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    load_bundled_fonts()
    app.setFont(text_font(14))
    window = desktop_glass.SilverDesktopApp(project)
    window.user_config_path = sandbox / "unused-config.yaml"
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.resize(args.width, args.height)
    window.show()
    window.navigation_splitter.moveSplitter(round(window.width() * .196), 1)
    build_conversation(window)
    window._layout_stage()
    QTest.qWait(200)
    window._layout_stage()
    output = ROOT / ".codepulse" / "ui-preview" / "reading-lane"
    output.mkdir(parents=True, exist_ok=True)
    name = desktop_scrim.theme.current()
    capture(window, output, name)
    lane = desktop_scrim.reading_lane_stops(window.transcript)
    summary = None if not lane else [(round(p, 3), c.getRgb()) for p, c in lane[::max(1, len(lane)//4)]]
    wallpaper = "yes" if not window._background_pixmap.isNull() else "no"
    print(f"theme={name} saved={window.preferences.theme} wallpaper={wallpaper} "
          f"path={window.background_image_path!r} "
          f"glass_opacity={window.preferences.glass_opacity} "
          f"veil={desktop_scrim.main_panel_veil_alpha(window):.3f} "
          f"lane_stops={summary} "
          f"lane={window.transcript.geometry().getRect()}", flush=True)
    window.close()
    QThreadPool.globalInstance().waitForDone(3000)
    print(output, flush=True)


if __name__ == "__main__":
    main()
