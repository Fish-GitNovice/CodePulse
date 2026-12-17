# -*- coding: utf-8 -*-
"""
三段展区的循环演示视频（定稿）。

- 固定全景镜头：无缩放、无高亮、无暗角，如实播放。
- 内容来自真实录屏帧的推进序列（site/assets/spot-*.mp4 抽帧），交叉溶解过渡。
- dual 段照实还原主题切换：从窗口右上角圆形扩散，约 0.4s，每循环两轮。
- dual 浅色帧的 Diff 行号在旧录屏里漂移过（整体 +3），这里逐行修正为正确行号。

输出 1800x1122 @30fps，首尾帧相同，可无缝循环。
用法：.venv/Scripts/python.exe scripts/make_showcase_trilogy.py
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[1]
FRAMES_DIR = ROOT / ".test-tmp" / "src-frames"
OUT_DIR = ROOT / "site" / "assets"

OW, OH = 1800, 1122
FPS = 30
SECONDS = 6.0
TOTAL = int(FPS * SECONDS)


def find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    cand = Path(os.environ.get("TEMP", "")) / "ffm" / "imageio_ffmpeg" / "binaries" / "ffmpeg-win-x86_64-v9.0.2.exe"
    if cand.exists():
        return str(cand)
    raise SystemExit("找不到 ffmpeg")


def smooth(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


def full_view(img: Image.Image) -> Image.Image:
    return img.resize((OW, OH), Image.LANCZOS)


def encode(frames_iter, out_path: Path, ffmpeg: str):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [ffmpeg, "-y", "-v", "error",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{OW}x{OH}", "-r", str(FPS),
         "-i", "-",
         "-c:v", "libx264", "-preset", "medium", "-crf", "21",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart",
         str(out_path)],
        stdin=subprocess.PIPE)
    n = 0
    for fr in frames_iter:
        proc.stdin.write(fr.tobytes())
        n += 1
    proc.stdin.close()
    proc.wait()
    if proc.returncode:
        raise SystemExit(f"ffmpeg 编码失败: {out_path}")
    print("saved", out_path.name, f"{n} frames", f"{out_path.stat().st_size // 1024} KB")


# ------------------------------------------------------------- 状态序列引擎
def sequence_states(states, boundaries, fade=0.35):
    """states: 输出尺寸的帧列表；boundaries: 每个状态的起始时间(秒)。
    相邻状态之间用 fade 秒交叉溶解；最后一个状态溶回第一个，首尾帧一致。"""
    assert len(states) == len(boundaries)
    def blend(t):
        idx = 0
        for i, b in enumerate(boundaries):
            if t >= b:
                idx = i
        a_img = states[idx]
        b_img = states[(idx + 1) % len(states)]
        next_b = boundaries[idx + 1] if idx + 1 < len(boundaries) else SECONDS
        if t >= next_b - fade:
            k = smooth((t - (next_b - fade)) / fade)
            return Image.blend(a_img, b_img, k)
        return a_img
    def frames():
        for i in range(TOTAL):
            yield blend(i / TOTAL * SECONDS)
    return frames()


def load_states(prefix, names):
    out = []
    for n in names:
        img = Image.open(FRAMES_DIR / f"{prefix}_{n}.png").convert("RGB")
        img = remove_cursor(img)          # 抹掉录屏自带的鼠标光标
        out.append(full_view(img))
    return out


# ------------------------------------------------------------- 光标移除
def find_cursor_box(img: Image.Image):
    """检测白色鼠标箭头，返回 (x, y, w, h) 或 None。"""
    import numpy as np
    import cv2
    arr = np.asarray(img.convert("RGB"))
    lum = arr.mean(axis=2)
    bright = (lum > 222).astype(np.uint8)
    n, _, stats, _ = cv2.connectedComponentsWithStats(bright, 8)
    best = None
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if not (8 <= w <= 30 and 10 <= h <= 34 and 40 <= area <= 600):
            continue
        fill = area / (w * h)
        if not (0.30 <= fill <= 0.78):
            continue
        if h < w * 0.8 or h > w * 2.2:
            continue
        xa, ya = max(x - 3, 0), max(y - 3, 0)
        xb, yb = min(x + w + 3, arr.shape[1]), min(y + h + 3, arr.shape[0])
        if lum[ya:yb, xa:xb].min() > 90:      # 无暗边 -> 多半是文字
            continue
        if best is None or area > best[4]:
            best = (x, y, w, h, area)
    return best


def remove_cursor(img: Image.Image, box=None) -> Image.Image:
    """整矩形掩膜修补：白色箭头+黑色描边+阴影一并覆盖，不留残影。"""
    import numpy as np
    import cv2
    if box is None:
        box = find_cursor_box(img)
    if box is None:
        return img
    x, y, w, h = box[:4]
    arr = np.asarray(img.convert("RGB")).copy()
    mask = np.zeros(arr.shape[:2], np.uint8)
    mask[max(y-3,0):y+h+3, max(x-3,0):x+w+3] = 255
    out = cv2.inpaint(arr, mask, 4, cv2.INPAINT_TELEA)
    return Image.fromarray(out)


# ------------------------------------------------------------- 故事一：审批
def story_approval():
    states = load_states("approval-v5", ["01", "03", "05", "08", "11", "13", "16"])
    bounds = [0.00, 0.85, 1.70, 2.55, 3.80, 4.60, 5.35]
    return sequence_states(states, bounds, fade=0.35)


# ------------------------------------------------------------- 故事二：Diff 演进
def story_workbench():
    states = load_states("workbench-v2", ["01", "03", "05", "07", "09", "11"])
    bounds = [0.00, 0.95, 1.90, 2.85, 3.80, 4.90]
    return sequence_states(states, bounds, fade=0.40)


# ------------------------------------------------------------- 故事三：主题圆形跃迁
GUTTER_STRIP = (1580, 210, 1612, 1000)            # 行号数字列（避开面板头部）
CORRECT_NUMBERS = [1, 2, 3, 4, 5, 4, 5, 6, 7, 8]  # 深色帧自上而下的正确行号


def find_digit_rows(img: Image.Image, strip):
    """在深色帧的行号列里找数字包围盒，按 y 排序。"""
    x0, y0, x1, y1 = strip
    px = img.crop(strip).convert("L")
    w, h = px.size
    data = px.load()
    rows, cur = [], None
    for y in range(h):
        found = any(60 <= data[x, y] <= 230 for x in range(w))
        if found:
            cur = [y, y] if cur is None else [cur[0], y]
        else:
            if cur is not None and y - cur[1] > 5:
                rows.append(cur)
                cur = None
    if cur is not None:
        rows.append(cur)
    out = []
    for ry0, ry1 in rows:
        if ry1 - ry0 < 6:
            continue
        xs = [x for y in range(ry0, ry1 + 1) for x in range(w) if 70 <= data[x, y] <= 210]
        out.append((x0 + min(xs), y0 + ry0, x0 + max(xs), y0 + ry1))
    return out


def load_mono_font(size):
    for name in ("JetBrainsMono-Regular.ttf", "JetBrainsMonoNF-Regular.ttf",
                 "CascadiaCode.ttf", "consola.ttf"):
        try:
            return ImageFont.truetype(f"C:/Windows/Fonts/{name}", size)
        except Exception:
            continue
    return ImageFont.load_default()


def fixed_light_frame(dark: Image.Image, light: Image.Image) -> Image.Image:
    """浅色帧的行号被旧 bug 漂移过（整体 +3）。

    深浅两帧布局完全一致：从深色帧提取「正确数字」的形状掩膜，
    再按浅色主题的明暗关系重新合成到浅色帧上——字形就是应用自己的
    渲染，位置天然对齐，行号徽标底色原样保留。
    """
    import numpy as np
    x0, y0, x1, y1 = 1568, 210, 1610, 720
    d_l = np.asarray(dark.crop((x0, y0, x1, y1)).convert("L"), float)
    l_l = np.asarray(light.crop((x0, y0, x1, y1)).convert("L"), float)

    dark_bg = float(np.median(d_l))
    digit_hi = float(np.percentile(d_l, 99.5))
    mask = np.clip((d_l - dark_bg) / max(digit_hi - dark_bg, 1.0), 0, 1) ** 0.85
    mask = np.asarray(
        Image.fromarray((mask * 255).astype("uint8")).filter(ImageFilter.GaussianBlur(0.6)),
        float) / 255.0

    # 浅色背景用中值滤波把细笔画数字抹掉（行号徽标底色是整块区域，会保留）；
    # 两次中值 + 轻模糊，确保漂移的两位数残迹也清干净
    region = light.crop((x0, y0, x1, y1)).filter(ImageFilter.MedianFilter(11))
    region = region.filter(ImageFilter.MedianFilter(11)).filter(ImageFilter.GaussianBlur(1.0))
    lbg_l = np.asarray(region.convert("L"), float)
    lbg_rgb = np.asarray(region, float)
    digit_lo = float(np.percentile(l_l, 0.5))          # 浅色数字的灰度

    out_l = lbg_l - (lbg_l - digit_lo) * mask
    factor = out_l / np.maximum(lbg_l, 1.0)
    out_rgb = np.clip(lbg_rgb * factor[..., None], 0, 255).astype("uint8")

    img = light.copy()
    img.paste(Image.fromarray(out_rgb), (x0, y0))
    return img


def redraw_moon_icon(img: Image.Image) -> Image.Image:
    """浅色帧的主题按钮是月亮图标，录屏光标压在它上面；修补后会缺损，
    这里按应用样式（描边月牙）重画一个补上。图标几何取自实测：
    外圆心 (1139, 72) 半径 11，咬合圆偏向右上。"""
    AX, AY, RA = 1139, 72, 11
    BX, BY, RB = 1145, 65, 9.5
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    col = (45, 45, 48, 255)
    # 外圆描边
    d.ellipse((AX-RA, AY-RA, AX+RA, AY+RA), outline=col, width=3)
    # 咬合圆填白（工具栏底色），再描出咬合弧
    d.ellipse((BX-RB, BY-RB, BX+RB, BY+RB), fill=(255, 255, 255, 255))
    # 计算咬合圆上位于外圆内部的角度区间
    import math as _m
    inside = []
    for deg in range(0, 360):
        th = _m.radians(deg)
        px, py = BX + RB * _m.cos(th), BY + RB * _m.sin(th)
        if _m.hypot(px - AX, py - AY) <= RA - 1.5:
            inside.append(deg)
    if inside:
        # 找最大连续区间（跨 360 处理）
        breaks = [i for i in range(1, len(inside)) if inside[i] != inside[i-1] + 1]
        segs = []
        start = 0
        for b in breaks + [len(inside)]:
            segs.append((inside[start], inside[b-1]))
            start = b
        if len(segs) > 1 and inside[0] == 0 and inside[-1] == 359:
            segs[0] = (segs[-1][0], segs[0][1])
            segs.pop()
        a0, a1 = max(segs, key=lambda s: s[1] - s[0])
        d.arc((BX-RB, BY-RB, BX+RB, BY+RB), start=a0, end=a1, fill=col, width=3)
    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")


def redraw_sun_icon(img: Image.Image) -> Image.Image:
    """深色帧的主题按钮是太阳图标，光标压在上面；修补后重画。"""
    import math as _m
    CX, CY = 1140, 71
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    col = (238, 238, 240, 255)
    d.ellipse((CX-7.5, CY-7.5, CX+7.5, CY+7.5), outline=col, width=3)
    for k in range(8):
        th = _m.radians(k * 45)
        x0, y0 = CX + 10.5 * _m.cos(th), CY + 10.5 * _m.sin(th)
        x1, y1 = CX + 14.5 * _m.cos(th), CY + 14.5 * _m.sin(th)
        d.line((x0, y0, x1, y1), fill=col, width=3)
    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")


def story_dual():
    dark = Image.open(FRAMES_DIR / "dual-v2_05.png").convert("RGB")
    dark = remove_cursor(dark, box=(1122, 54, 40, 56))     # 整个图标区 + 光标
    dark = redraw_sun_icon(dark)
    light = Image.open(FRAMES_DIR / "dual-v2_09.png").convert("RGB")
    light = remove_cursor(light, box=(1122, 54, 40, 56))   # 光标压在图标上，整块修补
    light = redraw_moon_icon(light)
    light = fixed_light_frame(dark, light)                  # 行号漂移修正
    dk, lt = full_view(dark), full_view(light)
    R_MAX = math.hypot(OW, OH)     # 右上角圆心到左下角
    SEG = FPS * 8                  # 8 秒：黑 3.2s -> 切白 0.4s -> 白 2.6s -> 切黑 0.4s -> 黑 1.4s

    def frames():
        for i in range(SEG):
            t = i / SEG * 8.0
            if t < 3.2:
                yield dk
            elif t < 3.6:                      # 黑 -> 白：光从右上角扩散
                r = smooth((t - 3.2) / 0.4)
                R = r * R_MAX
                mask = Image.new("L", (OW, OH), 0)
                ImageDraw.Draw(mask).ellipse((OW - R, -R, OW + R, R), fill=255)
                yield Image.composite(lt, dk, mask.filter(ImageFilter.GaussianBlur(1.2)))
            elif t < 6.2:
                yield lt
            else:                              # 白 -> 黑：暗从右上角扩散
                r = smooth((t - 6.2) / 0.4)
                R = r * R_MAX
                mask = Image.new("L", (OW, OH), 0)
                ImageDraw.Draw(mask).ellipse((OW - R, -R, OW + R, R), fill=255)
                yield Image.composite(dk, lt, mask.filter(ImageFilter.GaussianBlur(1.2)))
    return frames()


def main():
    ffmpeg = find_ffmpeg()
    jobs = [
        ("spot-approval-v6.mp4", story_approval),
        ("spot-workbench-v3.mp4", story_workbench),
        ("spot-dual-v3.mp4", story_dual),
    ]
    only = sys.argv[1:] or None
    for name, gen in jobs:
        if only and name not in only:
            continue
        encode(gen(), OUT_DIR / name, ffmpeg)


if __name__ == "__main__":
    main()
