"""强制刷新 Windows 图标缓存，让 CodePulse 快捷方式改用新图标。

**背景**：Windows 的图标缓存分两层——
  1. 磁盘缓存：``%LocalAppData%\\IconCache.db`` 与
     ``%LocalAppData%\\Microsoft\\Windows\\Explorer\\iconcache_*.db``，
     以**路径**为键。改图标内容而不改路径 → 缓存照旧命中旧图标。
  2. 进程内缓存：``explorer.exe`` 把常用图标驻留在内存里，
     即使磁盘缓存更新了，运行中的 explorer 也不会重新读。

本脚本按"从小到大"的代价依次尝试：
  第 1 级：SHChangeNotify 通知 Shell（无感，不重启任何东西）
  第 2 级：删除磁盘缓存文件 + 重启 explorer.exe（彻底，桌面会闪一下）

**为什么必须删文件而不能只重启 explorer**：缓存库是 SQLite/自定义容器，
explorer 重启后若文件仍在，会直接复用旧记录。只有把文件删掉，
系统才会在建回缓存时重新从 .ico 读取。

安全说明：删除图标缓存是 Windows 官方推荐的排障操作，
系统会自动重建，不会丢失任何用户数据（只影响图标外观）。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes as wt
from pathlib import Path


def notify_shell() -> None:
    """第 1 级：只发通知，不动任何文件。"""
    SHCNE_ASSOCCHANGED = 0x08000000
    SHCNF_IDLIST = 0x0000
    ctypes.windll.shell32.SHChangeNotify(
        SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None
    )
    SHCNE_UPDATEITEM = 0x00002000
    SHCNF_PATHW = 0x0005
    lnk = Path.home() / "Desktop" / "CodePulse.lnk"
    if lnk.exists():
        ctypes.windll.shell32.SHChangeNotify(
            SHCNE_UPDATEITEM, SHCNF_PATHW, str(lnk), None
        )


def cache_files() -> list[Path]:
    """列出所有图标缓存文件（含隐藏属性的）。"""
    local = Path(os.environ["LOCALAPPDATA"])
    found: list[Path] = []

    legacy = local / "IconCache.db"
    if legacy.exists():
        found.append(legacy)

    explorer_dir = local / "Microsoft" / "Windows" / "Explorer"
    if explorer_dir.is_dir():
        for p in sorted(explorer_dir.glob("iconcache*.db")):
            found.append(p)

    # thumbcache 也顺手清掉，避免快捷方式缩略图残留
    thumb_dir = local / "Microsoft" / "Windows" / "Explorer"
    if thumb_dir.is_dir():
        for p in sorted(thumb_dir.glob("thumbcache_*.db")):
            found.append(p)

    return found


def kill_explorer() -> bool:
    """结束 explorer.exe。返回是否成功发出结束指令。"""
    # /F 强制，/IM 按映像名。explorer 被结束后 Windows 通常会自动重启它；
    # 若没自动重启，稍后由 start_explorer() 兜底。
    r = subprocess.run(
        ["taskkill", "/F", "/IM", "explorer.exe"],
        capture_output=True, text=True,
    )
    return r.returncode == 0


def start_explorer() -> None:
    """确保 explorer.exe 在跑（若已自动重启则什么都不做）。"""
    # 先看有没有活着的 explorer
    r = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq explorer.exe", "/NH"],
        capture_output=True, text=True,
    )
    if "explorer.exe" in (r.stdout or "").lower():
        return
    subprocess.Popen(
        [str(Path(os.environ["WINDIR"]) / "explorer.exe")],
        close_fds=True,
    )


def rebuild(*, level: int = 2) -> None:
    """执行刷新。

    level=1：只发 SHChangeNotify（零风险）
    level=2：删缓存文件 + 重启 explorer（彻底）
    """
    notify_shell()
    print("[1/3] 已通知 Shell 关联变化")

    if level < 2:
        print("完成（仅通知，未动缓存文件）")
        return

    files = cache_files()
    print(f"[2/3] 待清理缓存文件 {len(files)} 个")

    # 必须先停 explorer，否则文件被占用删不掉
    if kill_explorer():
        print("      explorer.exe 已结束（桌面会短暂消失）")
    else:
        print("      explorer.exe 未在运行或结束失败，继续尝试删除")
    time.sleep(1.2)

    removed, failed = 0, []
    for p in files:
        try:
            p.unlink()
            removed += 1
        except (OSError, PermissionError) as exc:
            failed.append((p, str(exc)))

    print(f"      已删除 {removed}/{len(files)} 个缓存文件")
    for p, err in failed:
        print(f"      跳过 {p.name}: {err}")

    time.sleep(0.6)
    start_explorer()
    print("[3/3] explorer.exe 已（重新）启动")

    # 再补一次通知，确保新缓存立刻生效
    time.sleep(1.0)
    notify_shell()
    print("完成：图标缓存已重建")


if __name__ == "__main__":
    lvl = 2
    for arg in sys.argv[1:]:
        if arg in ("--level", "-l") and sys.argv.index(arg) + 1 < len(sys.argv):
            lvl = int(sys.argv[sys.argv.index(arg) + 1])
        elif arg.isdigit():
            lvl = int(arg)
    rebuild(level=lvl)
