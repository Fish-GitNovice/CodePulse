# -*- coding: utf-8 -*-
"""
基于真实 CodePulse 登录后主界面截图，合成一段循环播放的动态演示图（animated WebP）。
镜头路径：全景 -> 放大"新任务"按钮 -> 下移空间列表 -> 移到输入框 -> 拉远回全景。
内容全部来自真实截图，只做镜头运动与轻微高亮，不伪造任何 UI。
"""
from PIL import Image, ImageDraw, ImageFilter
import math, os

SRC = r"C:\Users\admin\Desktop\CodePulse\site\assets\app-shot.jpg"
OUT = r"C:\Users\admin\Desktop\CodePulse\site\assets\app-demo.webp"

img = Image.open(SRC).convert("RGB")
W, H = img.size          # 1916 x 1233
OW = 1152                # 输出宽
OH = round(OW * H / W)   # 保持与源同比例 -> 741
FPS = 20
SECONDS = 6.0
FRAMES = int(FPS * SECONDS)

# 镜头关键帧: (t, cx, cy, zoom)  cx/cy 为归一化中心, zoom = 可见宽度 = W/zoom
KEYS = [
    (0.00, 0.500, 0.500, 1.00),
    (0.16, 0.106, 0.136, 2.30),   # 新任务按钮
    (0.36, 0.100, 0.340, 2.05),   # 空间列表
    (0.58, 0.602, 0.582, 1.62),   # 输入框
    (0.80, 0.500, 0.480, 1.06),
    (1.00, 0.500, 0.500, 1.00),
]

# 高亮区间: (t0, t1, cx, cy, w, h) 归一化目标区域
GLOWS = [
    (0.14, 0.38, 0.106, 0.136, 0.20, 0.055),
    (0.55, 0.80, 0.602, 0.582, 0.55, 0.13),
]

def smooth(x):
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)

def camera(t):
    """返回 (cx, cy, zoom)，关键帧间平滑插值"""
    for i in range(len(KEYS) - 1):
        t0, x0, y0, z0 = KEYS[i]
        t1, x1, y1, z1 = KEYS[i + 1]
        if t0 <= t <= t1:
            k = smooth((t - t0) / (t1 - t0)) if t1 > t0 else 0
            # zoom 用几何插值更自然
            z = z0 * (z1 / z0) ** k
            return (x0 + (x1 - x0) * k, y0 + (y1 - y0) * k, z)
    return KEYS[-1][1:]

def glow_alpha(t):
    for t0, t1, *_ in GLOWS:
        if t0 <= t <= t1:
            fade = min((t - t0) / 0.06, (t1 - t) / 0.06, 1.0)
            pulse = 0.55 + 0.45 * math.sin(t * FRAMES / FPS * 3.2)
            return max(fade, 0) * pulse
    return 0.0

def render(t):
    cx, cy, z = camera(t)
    vw, vh = W / z, W / z * OH / OW
    left = min(max(cx * W - vw / 2, 0), W - vw)
    top = min(max(cy * H - vh / 2, 0), H - vh)
    frame = img.crop((int(left), int(top), int(left + vw), int(top + vh)))
    frame = frame.resize((OW, OH), Image.LANCZOS)

    ga = glow_alpha(t)
    if ga > 0.01:
        _, _, gx, gy, gw, gh = max(GLOWS, key=lambda g: abs((g[0] + g[1]) / 2 - t) < 1)
        # 找到当前时间覆盖的高亮
        for t0, t1, gx, gy, gw, gh in GLOWS:
            if t0 <= t <= t1:
                break
        # 目标在当前视口中的位置（近似）
        px = (gx * W - left) / vw * OW
        py = (gy * H - top) / vh * OH
        pw = gw * W / vw * OW
        ph = gh * H / vh * OH
        box = (px - pw / 2, py - ph / 2, px + pw / 2, py + ph / 2)
        ov = Image.new("RGBA", (OW, OH), (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        a = int(235 * ga)
        d.rounded_rectangle(box, radius=12, outline=(122, 162, 255, a), width=4)
        ov = ov.filter(ImageFilter.GaussianBlur(1.6))
        frame = Image.alpha_composite(frame.convert("RGBA"), ov).convert("RGB")
    return frame

frames = []
for i in range(FRAMES):
    t = i / FRAMES
    frames.append(render(t))
    if i % 20 == 0:
        print("frame", i, "/", FRAMES)

frames[0].save(
    OUT, save_all=True, append_images=frames[1:],
    duration=int(1000 / FPS), loop=0, quality=82, method=4,
)
print("saved", OUT, os.path.getsize(OUT) // 1024, "KB", f"{OW}x{OH}", FRAMES, "frames")
