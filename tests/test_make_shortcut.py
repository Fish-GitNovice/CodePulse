"""快捷方式生成的回归测试。

重点保护三件事，它们都是真实踩过的坑：

1. **目标必须是 pythonw.exe 而不是 .bat** —— 否则双击会闪黑窗口。
2. **图标引用必须带内容指纹** —— Windows 图标缓存以路径为键，
   路径不变则内容改了也照旧显示旧图标。
3. **``versioned_icon()`` 必须幂等** —— 反复调用不能把指纹后缀越叠越长
   （曾出现 ``codepulse-098ebaa20b54-098ebaa20b54.ico``）。
"""
from hashlib import sha1
from pathlib import Path
import re
import sys

import pytest

# scripts/ 不是包，按路径导入
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

pytest.importorskip("pylnk3")
pylnk3 = pytest.importorskip("pylnk3")

from make_shortcut import base_stem, build, versioned_icon  # noqa: E402


@pytest.fixture
def icon_dir(tmp_path):
    """造一个假的图标文件。"""
    icon = tmp_path / "codepulse.ico"
    icon.write_bytes(b"ICO-FAKE-PAYLOAD-1")
    return icon


def test_base_stem_strips_existing_digest():
    assert base_stem("codepulse") == "codepulse"
    assert base_stem("codepulse-098ebaa20b54") == "codepulse"
    # 只有恰好 12 位十六进制才算指纹
    assert base_stem("codepulse-098ebaa20b5") == "codepulse-098ebaa20b5"
    assert base_stem("codepulse-notadigest") == "codepulse-notadigest"


def test_versioned_icon_is_idempotent(icon_dir):
    """连续调用三次必须得到同一个文件名（这是曾出过的 bug）。"""
    a = versioned_icon(icon_dir)
    b = versioned_icon(a)
    c = versioned_icon(b)
    assert a.name == b.name == c.name
    assert a.name == f"codepulse-{sha1(icon_dir.read_bytes()).hexdigest()[:12]}.ico"
    # 不允许出现叠加指纹
    assert not re.search(r"-[0-9a-f]{12}-[0-9a-f]{12}\.", c.name)


def test_versioned_icon_changes_when_content_changes(icon_dir):
    """内容一变，文件名必须跟着变——这是让缓存失效的关键。"""
    first = versioned_icon(icon_dir)
    icon_dir.write_bytes(b"ICO-FAKE-PAYLOAD-2")
    second = versioned_icon(icon_dir)
    assert first.name != second.name


def test_versioned_icon_cleans_stale_copies(icon_dir):
    """旧指纹副本要被清掉，目录里只留当前这一份。"""
    icon_dir.write_bytes(b"PAYLOAD-A")
    versioned_icon(icon_dir)
    icon_dir.write_bytes(b"PAYLOAD-B")
    current = versioned_icon(icon_dir)

    copies = list(icon_dir.parent.glob("codepulse-*.ico"))
    assert len(copies) == 1
    assert copies[0] == current


def test_build_points_at_pythonw_not_bat(tmp_path, icon_dir):
    """目标必须是 pythonw.exe（无控制台），否则会闪黑窗口。"""
    pythonw = tmp_path / "pythonw.exe"
    pythonw.write_bytes(b"MZ")
    script = tmp_path / "launch.py"
    script.write_text("pass")
    lnk = tmp_path / "out.lnk"

    icon = versioned_icon(icon_dir)
    build(
        lnk_path=lnk,
        icon=icon,
        workdir=tmp_path,
        description="t",
        python_exe=pythonw,
        script=script,
    )

    p = pylnk3.parse(str(lnk))
    assert p.path.endswith("pythonw.exe")
    assert ".bat" not in p.path
    assert p.arguments.strip('"').endswith("launch.py")


def test_build_references_versioned_icon_path(tmp_path, icon_dir):
    """快捷方式引用的必须是带指纹的图标，不是原始路径。"""
    pythonw = tmp_path / "pythonw.exe"
    pythonw.write_bytes(b"MZ")
    script = tmp_path / "launch.py"
    script.write_text("pass")
    lnk = tmp_path / "out.lnk"

    versioned = versioned_icon(icon_dir)
    build(
        lnk_path=lnk,
        icon=versioned,
        workdir=tmp_path,
        description="t",
        python_exe=pythonw,
        script=script,
    )

    p = pylnk3.parse(str(lnk))
    assert Path(p.icon).name == versioned.name
    assert re.search(r"-[0-9a-f]{12}\.ico$", Path(p.icon).name)


def test_project_icon_exists_and_has_all_sizes():
    """项目里的 .ico 必须存在，且含 Windows 常用的全部尺寸档。"""
    pytest.importorskip("PIL")
    from PIL import Image

    icon = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "codepulse"
        / "assets"
        / "codepulse.ico"
    )
    assert icon.exists(), "缺少应用图标文件"

    im = Image.open(icon)
    sizes = set(im.info.get("sizes", []))
    # 32/48/256 是资源管理器实际会用到的，缺了会糊
    for need in [(16, 16), (32, 32), (48, 48), (256, 256)]:
        assert need in sizes, f"图标缺少 {need} 档"

    # 每档都要能解码，否则 Windows 可能回退到通用图标
    for s in sorted(sizes):
        im.size = s
        frame = im.convert("RGBA")
        frame.getpixel((s[0] // 2, s[1] // 2))


def test_project_icon_uses_brand_colours():
    """图标主色应是青蓝品牌色，不能是旧的橙色闪电。"""
    pytest.importorskip("PIL")
    from PIL import Image

    icon = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "codepulse"
        / "assets"
        / "codepulse.ico"
    )
    im = Image.open(icon)
    im.size = (64, 64)
    frame = im.convert("RGBA")

    # 取几个非中心点，应当落在蓝青区间
    samples = [
        frame.getpixel((int(64 * 0.25), int(64 * 0.30))),
        frame.getpixel((int(64 * 0.75), int(64 * 0.70))),
    ]
    for r, g, b, a in samples:
        assert a > 0
        # 蓝分量应当明显高于红分量（橙色会反过来）
        assert b > r, f"采样点 {r,g,b} 偏暖，像是旧的橙色图标"
