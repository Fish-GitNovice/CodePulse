# -*- coding: utf-8 -*-
"""全局字体调整：字号 +1（小字 +1、正文跟随），配合 font_catalog 的字族/字重切换。
只做精确替换；每一处都报告命中数，命中数不符则标红，便于人工复核。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "codepulse"

# 每个文件里 font-size 的像素映射（必须降序应用，避免链式覆盖）
SIZE_MAPS = {
    "glass/surface.py": {19: 20, 15: 16, 14: 15, 13: 14, 12: 13, 11: 12, 10: 11},
    "desktop_settings_style.py": {24: 25, 20: 21, 19: 20, 13: 14, 12: 13, 11: 12, 9: 10},
    "desktop_popup.py": {14: 15, 13: 14},
    "desktop_aether.py": {16: 17, 13: 14, 11: 12, 10: 11},
    "desktop_chat.py": {16: 17, 14: 15, 13: 14, 12: 13, 11: 12, 9: 10},
    "desktop_diff.py": {15: 16, 13: 14, 12: 13},
    "desktop_glass.py": {13: 14, 11: 12},
    "desktop_navigation.py": {11: 12, 10: 11},
    "desktop_panels.py": {13: 14, 12: 13},
    "desktop_models.py": {13: 14},
    "desktop_preferences_ui.py": {20: 21, 13: 14},
    "desktop_project_menu.py": {14: 15},
    "desktop_reference.py": {11: 12},
    "desktop_workspace.py": {14: 15, 13: 14, 12: 13, 11: 12},
    "glass/controls.py": {13: 14, 12: 13},
    "stream_widgets.py": {14: 15},
    "desktop_tooltip.py": {14: 15},
}

# 精确串替换：(相对路径, 旧串, 新串, 期望次数)
EXACT = [
    # ── desktop_ui.py 的 painted 字体 ──
    ("desktop_ui.py", "p.setFont(ui_font(14, 500))", "p.setFont(ui_font(15, 500))", 1),
    ("desktop_ui.py", "p.setFont(ui_font(12))", "p.setFont(ui_font(13))", 1),
    ("desktop_ui.py", "ui_font(11.5, 500, tracking=.15)", "ui_font(12.5, 500, tracking=.15)", 2),
    # ── desktop_aether.py ──
    ("desktop_aether.py", "ui_font(14, 500 if self.elevated else 400)", "ui_font(15, 500)", 1),
    ("desktop_aether.py", "ui_font(13, 500)", "ui_font(14, 500)", 3),
    ("desktop_aether.py", "ui_font(13, 500 if active else 400)", "ui_font(14, 500)", 1),
    ("desktop_aether.py", "ui_font(13, 500 if self.checked else 400)", "ui_font(14, 500)", 1),
    ("desktop_aether.py", "ui_font(16, 400)", "ui_font(17, 500)", 1),
    ("desktop_aether.py", "ui_font(14, 500))", "ui_font(15, 500))", 1),  # ThemePreview paint (line ~540)
    ("desktop_aether.py", "ui_font(12)", "ui_font(13)", 2),
    ("desktop_aether.py", "ui_font(11)", "ui_font(12)", 3),
    # ── desktop_chat.py ──
    ("desktop_chat.py", "ui.ui_font(12, 400)", "ui.ui_font(13, 400)", 1),
    ("desktop_chat.py", "ui.mono_font(9.5, 500)", "ui.mono_font(10.5, 500)", 1),
    ("desktop_chat.py", "chat_font(14, mono=True)", "chat_font(15, mono=True)", 1),
    ("desktop_chat.py", "chat_font(13)", "chat_font(14)", 6),
    ("desktop_chat.py", "ui.ui_font(11, 500)", "ui.ui_font(12, 500)", 1),
    ("desktop_chat.py", "ui.mono_font(9, 500, tracking=.5)", "ui.mono_font(10, 500, tracking=.5)", 1),
    # ── desktop_diff.py ──
    ("desktop_diff.py", "text_font(13, mono=True)", "text_font(14, mono=True)", 1),
    ("desktop_diff.py", "text_font(13)", "text_font(14)", 1),
    ("desktop_diff.py", "text_font(12)", "text_font(13)", 3),
    # ── desktop_glass.py ──
    ("desktop_glass.py", "text_font(15)", "text_font(16)", 1),
    ("desktop_glass.py", "text_font(14)", "text_font(15)", 4),
    ("desktop_glass.py", "text_font(13, mono=True)", "text_font(14, mono=True)", 1),
    # ── desktop_navigation.py ──
    ("desktop_navigation.py", "ui_font(12 if compact else 13, 500 if selected else 400, tracking=0)",
     "ui_font(13 if compact else 14, 500, tracking=0)", 1),
    ("desktop_navigation.py", "ui_font(11)", "ui_font(12)", 1),
    ("desktop_navigation.py", "mono_font(13, 500)", "mono_font(14, 500)", 1),
    ("desktop_navigation.py", "item.setFont(ui_font(13))", "item.setFont(ui_font(14))", 1),
    # ── desktop_panels.py ──
    ("desktop_panels.py", "self.usage.setFont(text_font(12))", "self.usage.setFont(text_font(13))", 1),
    ("desktop_panels.py", "text_font(14)", "text_font(15)", 1),
    ("desktop_panels.py", "font-weight: 400;", "font-weight: 500;", 1),
    # ── desktop_preferences_ui.py ──
    ("desktop_preferences_ui.py", "caption.setFont(ui_font(20, 600))", "caption.setFont(ui_font(21, 600))", 1),
    ("desktop_preferences_ui.py", "heading.setFont(ui_font(13, 600))", "heading.setFont(ui_font(14, 600))", 1),
    ("desktop_preferences_ui.py", "code.setFont(text_font(13, mono=True))", "code.setFont(text_font(14, mono=True))", 1),
    ("desktop_preferences_ui.py", "font-weight:400", "font-weight:500", 1),
    # ── 其他零散 call sites ──
    ("desktop_project_menu.py", "menu.setFont(text_font(14))", "menu.setFont(text_font(15))", 1),
    ("desktop_reference.py", "self.state.setFont(ui_font(11))", "self.state.setFont(ui_font(12))", 1),
    ("desktop_settings_widgets.py", "self.title.setFont(ui_font(13))", "self.title.setFont(ui_font(14))", 1),
    ("desktop_settings_widgets.py", "note.setFont(ui_font(12))", "note.setFont(ui_font(13))", 1),
    ("desktop_tooltip.py", "tip.setFont(text_font(14))", "tip.setFont(text_font(15))", 1),
    ("desktop_tooltip.py", "QToolTip.setFont(text_font(14))", "QToolTip.setFont(text_font(15))", 1),
    ("desktop_workspace.py", "artifact_label.setFont(text_font(14))", "artifact_label.setFont(text_font(15))", 1),
    ("desktop_workspace.py", "self.text.setFont(text_font(12, mono=True))", "self.text.setFont(text_font(13, mono=True))", 1),
    ("desktop_workspace.py", "self.diff.setFont(text_font(12, mono=True))", "self.diff.setFont(text_font(13, mono=True))", 1),
    ("desktop_workspace.py", "self.document_preview.setFont(text_font(14))", "self.document_preview.setFont(text_font(15))", 1),
    ("desktop_workspace.py", "font-size:12px; font-weight:400;", "font-size:13px; font-weight:500;", 1),
    ("desktop_conversations.py", "field.setFont(text_font(16))", "field.setFont(text_font(17))", 1),
    ("desktop_splash.py", "mf.setPixelSize(12)", "mf.setPixelSize(13)", 1),
    # ── glass/controls.py（ painted + metrics 配对，必须一起动 ）──
    ("glass/controls.py", "QFontMetricsF(ui_font(11.5))", "QFontMetricsF(ui_font(12.5))", 1),
    ("glass/controls.py", "_ui_font(13.5, 500)", "_ui_font(14.5, 500)", 1),
    ("glass/controls.py", "_ui_font(11.5, 400, tracking=.1)", "_ui_font(12.5, 400, tracking=.1)", 1),
    ("glass/controls.py", "self.setFont(text_font(14))", "self.setFont(text_font(15))", 1),
    ("glass/controls.py", "painter.setFont(typography.text_font(18))", "painter.setFont(typography.text_font(19))", 1),
    ("glass/controls.py", "title_font = _ui_font(14, 500)", "title_font = _ui_font(15, 500)", 1),
    ("glass/controls.py", "_mono_font(9, 500, tracking=.4)", "_mono_font(10, 500, tracking=.4)", 1),
    ("glass/controls.py", "_ui_font(11, 400)", "_ui_font(12, 400)", 1),
    ("glass/controls.py", "row.setFont(text_font(13))", "row.setFont(text_font(14))", 1),
    ("glass/controls.py", "_ui_font(12.5 if flat else 13, 500)", "_ui_font(13.5 if flat else 14, 500)", 1),
    # ── 弹层 / 设置页的字族字面量 → 统一字栈 ──
    ("desktop_popup.py",
     'font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"; font-size: 13px;',
     "font-family: {FONT_STACK_CSS}; font-size: 14px;", 1),
    ("desktop_settings_style.py",
     'font-family: "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Noto Sans SC";\n        font-size: 13px; font-weight: 400;',
     "font-family: __FONT_STACK_CSS__;\n        font-size: 14px; font-weight: 500;", 1),
    # ── 全局基底 ──
    ("glass/surface.py", "font-size: 14px; font-weight: 400; }", "font-size: 15px; font-weight: 500; }", 1),
    ("glass/surface.py", "QPushButton#projectButton { background: transparent; font-weight: 400;",
     "QPushButton#projectButton { background: transparent; font-weight: 500;", 1),
]

def main():
    problems = []
    # 1) 精确串替换
    for rel, old, new, expected in EXACT:
        path = SRC / rel
        text = path.read_text(encoding="utf-8")
        count = text.count(old)
        if count != expected:
            problems.append(f"[MISS] {rel}: {old[:60]!r} 期望 {expected} 次, 实际 {count} 次")
            if count == 0:
                continue
        path.write_text(text.replace(old, new), encoding="utf-8")
        print(f"[OK] {rel}: {old[:48]!r} x{count}")
    # 2) font-size 像素映射（文件内降序）
    for rel, mapping in SIZE_MAPS.items():
        path = SRC / rel
        text = path.read_text(encoding="utf-8")
        for old_px, new_px in sorted(mapping.items(), reverse=True):
            pattern = re.compile(r"font-size:\s*%dpx" % old_px)
            hits = len(pattern.findall(text))
            if hits:
                text = pattern.sub(f"font-size:{new_px}px", text)
                print(f"[OK] {rel}: font-size {old_px}->{new_px} x{hits}")
        path.write_text(text, encoding="utf-8")
    print("\n== 问题清单 ==" if problems else "\n== 全部命中 ==")
    for p in problems:
        print(p)

if __name__ == "__main__":
    main()
