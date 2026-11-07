"""Render the embedded workspace with isolated settings and no model calls."""
from pathlib import Path
import argparse
import shutil
import sys
from types import SimpleNamespace

from PySide6.QtCore import QThreadPool, QTimer
from PySide6.QtWidgets import QApplication

from _desktop_qa import isolate_desktop_settings
from codepulse.desktop import desktop_glass
from codepulse.desktop.theme.desktop_typography import text_font


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", type=Path, help="Local image to preview inside the workspace")
    args = parser.parse_args()
    isolate_desktop_settings(theme="dark", copy_current=True)
    root = Path(__file__).resolve().parents[1]
    output = root / ".codepulse" / "ui-preview" / "embedded-workspace"
    output.mkdir(parents=True, exist_ok=True)
    preview = root / ".codepulse" / "ui-preview" / "inline-code-after.png"
    if args.image:
        preview = output / "reference" / "CodePulse_界面预览.png"
        preview.parent.mkdir(parents=True, exist_ok=True)
        if args.image.resolve() != preview.resolve():
            shutil.copyfile(args.image, preview)
    providers = [SimpleNamespace(name="local", model="界面验证", context_window=200_000)]
    desktop_glass.load = lambda _path, **_kwargs: SimpleNamespace(providers=providers)
    shadow = desktop_glass.SilverDesktopApp._make_settings()
    shadow.remove(desktop_glass.SilverDesktopApp._project_session_key(root))
    shadow.remove("chat/project_unselected")
    shadow.sync()
    app = QApplication.instance() or QApplication([])
    app.setStyle("Fusion")
    app.setFont(text_font(14))
    window = desktop_glass.SilverDesktopApp(root)
    window.user_config_path = output / "unused-config.yaml"
    window.resize(1720, 980)
    window.show()
    window.transcript.start_message("user", "查看项目里的工作区实现，以及图片预览效果。")
    window.transcript.start_message("assistant", "右侧工作区已打开。你可以浏览项目文件、筛选路径，在多个文件之间切换。\n\n图片支持适应窗口、缩放和另存；变更标签展示当前会话的代码差异。聊天与文件浏览可以同时进行。")
    window._set_chat_mode(True)
    window._set_chat_title("项目文件工作区")
    workspace = window.file_workspace
    if preview.exists():
        workspace.open_file(preview)
    window.workspace_splitter.preferred_width = 0
    window.workspace_splitter.reflow()
    state = {"phase": 0, "ticks": 0}

    def capture():
        state["ticks"] += 1
        if state["ticks"] > 120:
            timer.stop()
            window.close()
            app.exit(1)
            print("workspace preview did not complete", file=sys.stderr)
            return
        if workspace._pending("preview"):
            return
        window._layout_stage()
        if state["phase"] == 0:
            window.grab().save(str(output / "dark.png"))
            workspace.grab().save(str(output / "panel-dark.png"))
            window.apply_theme("light")
            state["phase"] = 1
        elif state["phase"] == 1:
            window.grab().save(str(output / "light.png"))
            workspace.grab().save(str(output / "panel-light.png"))
            window.resize(940, 820)
            state["phase"] = 2
        else:
            window.grab().save(str(output / "narrow.png"))
            timer.stop()
            window.close()
            QThreadPool.globalInstance().waitForDone(3000)
            app.quit()
            print(str(output), flush=True)

    timer = QTimer(window)
    timer.timeout.connect(capture)
    timer.start(100)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
