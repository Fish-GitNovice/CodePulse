"""生成 CodePulse 桌面客户端的 Windows 快捷方式（.lnk）。

使用 pylnk3 的 for_file 高层 API，不依赖 WScript.Shell / COM。

**为什么不用 .bat 作为目标**：双击 .bat 时 Windows 必须先给它分配一个
``cmd.exe`` 控制台窗口，于是会出现"黑窗口闪一下"。这里直接把目标指向
``pythonw.exe``（无控制台子系统）并把启动脚本作为参数传入，整条链路都不
经过 cmd，黑窗口从根上消失。

**为什么图标要带内容指纹**：Windows 的图标缓存（IconCache.db）以**路径**
为键。只要 .ico 的路径不变，即使文件内容换了，资源管理器仍会继续显示旧
图标。这里把图标复制成 ``codepulse-<内容指纹>.ico`` 再引用——图标一改，
文件名跟着变，缓存自然失效，无需删系统缓存或重启 explorer。
"""
from hashlib import sha1
from pathlib import Path
import re
import shutil
import sys

import pylnk3


_DIGEST_RE = re.compile(r"-[0-9a-f]{12}$")


def base_stem(name: str) -> str:
    """剥掉可能已存在的指纹后缀，得到基名。

    幂等的关键：``versioned_icon(versioned_icon(x))`` 必须等于
    ``versioned_icon(x)``，否则重跑一次脚本就会把文件名越叠越长
    （``codepulse-098ebaa20b54-098ebaa20b54.ico``）。
    """
    return _DIGEST_RE.sub("", name)


def versioned_icon(icon: Path) -> Path:
    """把图标复制成带内容指纹的副本，返回实际引用路径。

    指纹只取内容，不含时间戳；同一份图标重复调用得到同一文件名（幂等），
    内容一变文件名就变。
    """
    digest = sha1(icon.read_bytes()).hexdigest()[:12]
    stem = base_stem(icon.stem)
    versioned = icon.with_name(f"{stem}-{digest}{icon.suffix}")
    if not versioned.exists() or versioned.read_bytes() != icon.read_bytes():
        shutil.copy2(icon, versioned)
    # 清掉旧指纹副本，避免目录里越积越多
    for stale in icon.parent.glob(f"{stem}-*{icon.suffix}"):
        if stale != versioned:
            stale.unlink(missing_ok=True)
    return versioned


def build(
    lnk_path: Path,
    icon: Path,
    workdir: Path,
    description: str = "",
    *,
    python_exe: Path,
    script: Path,
) -> Path:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    lnk = pylnk3.for_file(
        target_file=str(python_exe),
        lnk_name=None,
        # 参数里的路径带空格时要加引号
        arguments=f'"{script}"',
        description=description,
        icon_file=str(icon),
        icon_index=0,
        work_dir=str(workdir),
        window_mode=pylnk3.WINDOW_NORMAL,
    )
    lnk.save(str(lnk_path), force_ext=True)
    return lnk_path


if __name__ == "__main__":
    proj = Path(__file__).resolve().parents[1]
    out = (
        Path(sys.argv[1])
        if len(sys.argv) > 1
        else Path.home() / "Desktop" / "CodePulse.lnk"
    )
    icon = versioned_icon(proj / "src" / "codepulse" / "assets" / "codepulse.ico")
    build(
        lnk_path=out,
        icon=icon,
        workdir=proj,
        description="CodePulse 桌面客户端",
        python_exe=proj / ".venv" / "Scripts" / "pythonw.exe",
        script=proj / "scripts" / "launch_desktop.py",
    )
    print(f"created: {out}  {out.stat().st_size} bytes")
    # 回读校验
    p = pylnk3.parse(str(out))
    print(f"  target : {p.path}")
    print(f"  args   : {p.arguments}")
    print(f"  icon   : {p.icon}")
    print(f"  workdir: {p.work_dir}")
