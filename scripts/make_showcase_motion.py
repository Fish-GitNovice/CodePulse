# -*- coding: utf-8 -*-
"""三段展区演示视频 —— 分区动效版。

为什么重做
----------
旧版把两张静态截图整帧交叉溶解：整块画面同时淡、同时亮，
没有任何一处先动，观感接近 PPT 换页，所以"会动但死板"。

而且原始素材是稀疏关键帧——审批卡片出现、消失都是 1 帧跳变，
录屏里根本没有中间帧，所以过渡必须合成。

动效语言（克制版）
------------------
1. 局部先动：把 A→B 的差异按「先分栏、再分行」切成矩形，
   每处变化只在自己的框里发生，不再整帧淡入。
2. 有先后：按阅读顺序逐块错时 70~90ms，读起来像"一件事接着一件事"。
3. 小位移：文字行 8px、浮层 26px；卡片带极轻回弹（ease_back，幅度 2px 级）。
4. 静止期有生命：状态行的小 spinner 真的转起来。

用法
----
  python scripts/make_showcase_motion.py probe      # 打印分区 + 画框
  python scripts/make_showcase_motion.py strip      # 只出关键帧胶片条，不编码
  python scripts/make_showcase_motion.py            # 渲染全部
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
FRAMES_DIR = ROOT / ".test-tmp" / "src-frames"
OUT_DIR = ROOT / "site" / "assets"
SHOT_DIR = ROOT / ".test-tmp" / "shots"

OW, OH = 1800, 1122
FPS = 30
SCALE = OW / 2070.0          # 源帧 2070x1290 -> 输出 1800x1122

DIFF_THR = 10
MIN_AREA = 200               # 输出坐标系下的最小变化面积（要能抓到"0s→2s"这种单个数字的变化）
PAD = 4


# ------------------------------------------------------------------ 缓动
def ease_out(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return 1 - (1 - x) ** 3


def ease_io(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


def ease_back(x: float) -> float:
    """标准 easeOutBack：末端过冲约 8% 再落回，只给浮层位移用。"""
    x = min(max(x, 0.0), 1.0)
    c1 = 1.15
    c3 = c1 + 1
    return 1 + c3 * (x - 1) ** 3 + c1 * (x - 1) ** 2


# ------------------------------------------------------------------ 素材
def find_ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    cand = Path(os.environ.get("TEMP", "")) / "ffm" / "imageio_ffmpeg" / "binaries" / "ffmpeg-win-x86_64-v9.0.2.exe"
    if cand.exists():
        return str(cand)
    raise SystemExit("找不到 ffmpeg")


def find_cursor_box(img: Image.Image):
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
        if not (0.30 <= area / (w * h) <= 0.78):
            continue
        if h < w * 0.8 or h > w * 2.2:
            continue
        if lum[max(y - 3, 0):y + h + 3, max(x - 3, 0):x + w + 3].min() > 90:
            continue
        if best is None or area > best[4]:
            best = (x, y, w, h, area)
    return best


def remove_cursor(img: Image.Image, box=None) -> Image.Image:
    import cv2
    if box is None:
        box = find_cursor_box(img)
    if box is None:
        return img
    x, y, w, h = box[:4]
    arr = np.asarray(img.convert("RGB")).copy()
    mask = np.zeros(arr.shape[:2], np.uint8)
    mask[max(y - 3, 0):y + h + 3, max(x - 3, 0):x + w + 3] = 255
    return Image.fromarray(cv2.inpaint(arr, mask, 4, cv2.INPAINT_TELEA))


def load(prefix: str, names: list[str]) -> list[Image.Image]:
    out = []
    for n in names:
        img = Image.open(FRAMES_DIR / f"{prefix}_{n}.png").convert("RGB")
        img = remove_cursor(img)
        out.append(img.resize((OW, OH), Image.LANCZOS))
    return out


# ------------------------------------------------------------------ 分区
def _runs(flags: np.ndarray, gap: int) -> list[tuple[int, int]]:
    idx = np.flatnonzero(flags)
    if idx.size == 0:
        return []
    out, start, prev = [], idx[0], idx[0]
    for i in idx[1:]:
        if i - prev > gap:
            out.append((int(start), int(prev)))
            start = i
        prev = i
    out.append((int(start), int(prev)))
    return out


def region_boxes(a: Image.Image, b: Image.Image, col_gap: int = 32, row_gap: int = 7,
                 pad: int = PAD) -> list[tuple[int, int, int, int]]:
    """把 A→B 的差异切成矩形：先按栏切（横向留白断开），再在栏内按行切。"""
    da = np.asarray(a.convert("L"), np.int16)
    db = np.asarray(b.convert("L"), np.int16)
    mask = np.abs(da - db) > DIFF_THR
    if not mask.any():
        return []

    boxes: list[list[int]] = []
    for cx0, cx1 in _runs(mask.any(axis=0), col_gap):
        sub = mask[:, cx0:cx1 + 1]
        for ry0, ry1 in _runs(sub.any(axis=1), row_gap):
            cell = sub[ry0:ry1 + 1]
            xs = np.flatnonzero(cell.any(axis=0))
            if xs.size == 0 or cell.sum() < MIN_AREA:
                continue
            boxes.append([max(cx0 + int(xs[0]) - pad, 0), max(ry0 - pad, 0),
                          min(cx0 + int(xs[-1]) + pad + 1, a.width), min(ry1 + pad + 1, a.height)])

    boxes.sort(key=lambda r: (r[1], r[0]))
    out: list[list[int]] = []
    for bx in boxes:
        if out and bx[1] - out[-1][3] <= 3 and min(bx[2], out[-1][2]) - max(bx[0], out[-1][0]) > 0:
            out[-1] = [min(out[-1][0], bx[0]), min(out[-1][1], bx[1]),
                       max(out[-1][2], bx[2]), max(out[-1][3], bx[3])]
        else:
            out.append(bx)
    return [tuple(int(v) for v in r) for r in out]


def drop(boxes, ignore):
    """丢掉落进 ignore 区域里的噪声块（光标残影、窗口按钮 hover 等）。"""
    keep = []
    for b in boxes:
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        if any(r[0] <= cx <= r[2] and r[1] <= cy <= r[3] for r in ignore):
            continue
        keep.append(b)
    return keep


# ------------------------------------------------------------------ 合成
def slide_in(canvas: Image.Image, target: Image.Image, box, k: float, dy: float,
             pos: float | None = None) -> Image.Image:
    """box 内：target 从下方 dy 处滑入并淡入到 k。

    k 控制不透明度，pos 控制位移进度——两者分开，浮层才能"淡得柔和、
    落得带一点回弹"，而不是整体被同一条曲线推着走。
    box 外两图一致，所以硬边遮罩不会留下接缝。
    """
    if k <= 0:
        return canvas
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return canvas

    p = k if pos is None else pos
    off = int(round(dy * (1 - p)))
    layer = canvas.copy()
    region = target.crop(box)
    if off > 0 and h - off > 0:
        layer.paste(region.crop((0, 0, w, h - off)), (x0, y0 + off))
    else:
        layer.paste(region, (x0, y0))

    if k >= 0.999:
        return layer
    mask = Image.new("L", canvas.size, 0)
    ImageDraw.Draw(mask).rectangle((x0, y0, x1 - 1, y1 - 1), fill=int(round(255 * min(k, 1.0))))
    return Image.composite(layer, canvas, mask)


def swap_in(canvas: Image.Image, target: Image.Image, box, k: float) -> Image.Image:
    """文字块的替换：前半段旧内容淡到背景，后半段新内容从背景淡入。

    直接交叉溶解会让两段不同的文字叠在一起糊成一团，这样切干净得多，
    视觉上就是"这一块重画了"。
    """
    if k <= 0:
        return canvas
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return canvas
    cur = canvas.crop(box)
    tgt = target.crop(box)
    bg = Image.new("RGB", (w, h), canvas.getpixel((x0, y0)))
    if k < 0.5:
        out = Image.blend(cur, bg, ease_io(k * 2))
    else:
        out = Image.blend(bg, tgt, ease_io((k - 0.5) * 2))
    c = canvas.copy()
    c.paste(out, (x0, y0))
    return c


def fade_out(canvas: Image.Image, target: Image.Image, box, k: float, dy: float = 0.0) -> Image.Image:
    """box 内旧内容向下轻移并淡出，露出 target（用于浮层消失）。"""
    if k <= 0:
        return canvas
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return canvas
    cur = canvas.crop(box)
    tgt = target.crop(box)
    off = int(round(dy * k))
    shifted = Image.new("RGB", (w, h), tgt.getpixel((0, 0)))
    if off > 0 and off < h:
        shifted.paste(cur.crop((0, 0, w, h - off)), (0, off))
    else:
        shifted = cur
    merged = Image.blend(tgt, shifted, 1 - k)
    out = canvas.copy()
    out.paste(merged, (x0, y0))
    return out


def spin(img: Image.Image, box, turns: float) -> Image.Image:
    """让状态行的小 spinner 真的转起来（源帧是静止的缺口圆环）。

    旋转非正方形区域时四角会被填黑，所以先扩成正方形、并用区域边缘的
    中位色作为填充色，这样转起来不会出现方块或黑角。
    """
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    s = max(int(max(w, h) * 1.7), 8)
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    sx0, sy0 = max(cx - s // 2, 0), max(cy - s // 2, 0)
    sx1, sy1 = min(sx0 + s, img.width), min(sy0 + s, img.height)
    sx0, sy0 = max(sx1 - s, 0), max(sy1 - s, 0)

    icon = img.crop((sx0, sy0, sx1, sy1))
    edge = np.concatenate([
        np.asarray(icon.crop((0, 0, icon.width, 1))).reshape(-1, 3),
        np.asarray(icon.crop((0, icon.height - 1, icon.width, icon.height))).reshape(-1, 3),
        np.asarray(icon.crop((0, 0, 1, icon.height))).reshape(-1, 3),
        np.asarray(icon.crop((icon.width - 1, 0, icon.width, icon.height))).reshape(-1, 3),
    ])
    bg = tuple(int(v) for v in np.median(edge, axis=0))

    rot = icon.rotate(-360.0 * turns % 360.0, resample=Image.BICUBIC, fillcolor=bg,
                      center=(icon.width / 2, icon.height / 2))
    out = img.copy()
    out.paste(rot, (sx0, sy0))
    return out


# ------------------------------------------------------------------ 拍子
def is_surface(img: Image.Image, box) -> bool:
    """A 帧里这块区域是不是一片空白（= 新浮层即将出现）。

    用灰度标准差判断：整块平坦说明原来什么都没有，那么 B 里出现的
    就是一张卡片/面板，该走"升起 + 回弹"；否则是文字行，只该轻推一下。
    """
    g = np.asarray(img.crop(box).convert("L"), float)
    return g.size > 0 and g.std() < 4.0


class Beat:
    """一次 A→B 切换：t0 起，各分区依次启动。"""

    def __init__(self, a, b, t0, boxes, dur=0.22, stagger=0.08, tall=26, small=8,
                 exit_boxes=(), exit_dur=0.18):
        self.a, self.b, self.t0 = a, b, t0
        self.boxes = list(boxes)
        self.exit = list(exit_boxes)
        self.dur, self.stagger = dur, stagger
        self.tall, self.small = tall, small
        self.exit_dur = exit_dur
        self.kinds = [is_surface(a, bx) for bx in self.boxes]

    def end(self) -> float:
        n = len(self.boxes) + len(self.exit)
        return self.t0 + self.stagger * max(n - 1, 0) + max(self.dur, self.exit_dur)

    def render(self, t: float, base: Image.Image | None = None):
        if t < self.t0:
            return base if base is not None else self.a
        canvas = (base if base is not None else self.a).copy()
        i = 0
        for box in self.exit:
            raw = (t - (self.t0 + i * self.stagger)) / self.exit_dur
            canvas = fade_out(canvas, self.b, box, ease_io(raw), dy=8)
            i += 1
        for box, surface in zip(self.boxes, self.kinds):
            raw = (t - (self.t0 + i * self.stagger)) / self.dur
            if raw > 0:
                if surface:
                    # 浮层：不透明度柔和淡入，位移带一点回弹落下
                    canvas = slide_in(canvas, self.b, box,
                                      ease_out(raw), self.tall, pos=ease_back(raw))
                elif self.small == 0:
                    canvas = swap_in(canvas, self.b, box, ease_io(raw))
                else:
                    canvas = slide_in(canvas, self.b, box, ease_out(raw), self.small)
            i += 1
        return canvas


class Timeline:
    def __init__(self, states, beats, seconds):
        self.states = states
        self.beats = beats
        self.seconds = seconds
        self.total = int(FPS * seconds)

    def frame(self, t: float) -> Image.Image:
        # 按顺序叠拍：每一拍接在上一拍的产物上继续合成，
        # 同一时刻的多个拍子才不会互相覆盖。
        img = self.states[0].copy()
        for bt in self.beats:
            img = bt.render(t, img)
        return img


# ------------------------------------------------------------------ 故事
def scale_box(b):
    return tuple(int(round(v * SCALE)) for v in b)


def story_approval():
    """执行中 -> 弹出审批卡 -> 卡片收起 -> 完成。

    原始录屏是稀疏关键帧，卡片出现/收起都是 1 帧跳变，没有中间帧，
    所以这里按"日志先更新、卡片后升起；点批准后卡片先收、日志再刷新"
    的因果顺序重新编排，每一处变化只在自己的区域里发生。
    """
    st = load("approval-v5", ["01", "04", "11", "14"])
    s1, s2, s3, s4 = st

    # 光标残影、窗口按钮悬停都不算内容变化
    ign = [scale_box((1250, 690, 1330, 790)), scale_box((1985, 35, 2070, 110))]

    b1 = drop(region_boxes(s1, s2), ign)
    card = [x for x in b1 if is_surface(s1, x)]          # 空白处冒出来的浮层
    logs = [x for x in b1 if x not in card]

    # 源帧 11 里卡片还留着一点淡出残影（录屏时卡片正在消失），
    # 用 s1 的同一块背景盖掉，否则整段会一直挂着一个幽灵方框。
    for bx in card:
        s3.paste(s1.crop(bx), (bx[0], bx[1]))

    b3 = drop(region_boxes(s3, s4), ign)

    # 收尾：把日志局部"归位"回初始态，循环才不会硬跳回第一帧
    back = drop(region_boxes(s4, s1), ign)

    beats = [
        Beat(s1, s2, 0.80, logs + card, dur=0.26, stagger=0.09, tall=28, small=0),
        Beat(s2, s3, 3.55, [], exit_boxes=card, exit_dur=0.20),
        Beat(s3, s4, 3.86, b3, dur=0.26, stagger=0.07, tall=12, small=0),
        Beat(s4, s1, 6.30, back, dur=0.26, stagger=0.06, tall=10, small=0),
    ]

    # 两处 spinner 的缺口圆环位置（只转这两个，别把铅笔/文档图标转起来）
    spin_01 = scale_box((636, 384, 662, 408))     # "正在执行工具…" 行
    spin_04 = scale_box((634, 415, 664, 441))     # "等待你的授权" 行

    def extra(img, t):
        if t < 0.80:
            return spin(img, spin_01, t / 1.1)
        if t < 3.95:
            return spin(img, spin_04, (t - 0.80) / 1.1)
        return img

    return Timeline(st, beats, 6.9), extra


def story_workbench():
    """左栏点选文件 -> 右栏切到该文件的 Diff。

    这一步在真实应用里是"点一下、立刻换"，所以不做整帧溶解：
    标签栏先换、正文后到，各自在自己的框里淡入。
    """
    st = load("workbench-v2", ["01", "09"])
    a, b = st
    ign = [scale_box((1250, 490, 1330, 630)),      # 光标
           scale_box((6, 90, 386, 162))]           # "+ 新任务" 悬停描边，与剧情无关

    boxes = drop(region_boxes(a, b, col_gap=26), ign)
    panel = [x for x in boxes if x[0] >= OW * 0.55]
    other = [x for x in boxes if x[0] < OW * 0.55]

    tab, body = [], []
    for p in panel:
        cut = p[1] + 40
        tab.append((p[0], p[1], p[2], cut))
        body.append((p[0], cut, p[2], p[3]))

    back = drop(region_boxes(b, a, col_gap=26), ign)

    beats = [
        Beat(a, b, 1.00, tab, dur=0.12, stagger=0.0, small=0, tall=0),
        Beat(a, b, 1.06, body, dur=0.14, stagger=0.0, small=0, tall=0),
        Beat(a, b, 1.06, other, dur=0.14, stagger=0.0, small=0, tall=0),
        # 切回上一个文件，让 4.9s 的循环首尾接得上
        Beat(b, a, 4.35, back, dur=0.14, stagger=0.0, small=0, tall=0),
    ]
    return Timeline(st, beats, 4.9), None


def story_dual():
    """深浅主题：从右上角圆形扩散（真实行为，保留）。"""
    from PIL import ImageFilter

    dark = Image.open(FRAMES_DIR / "dual-v2_05.png").convert("RGB")
    dark = remove_cursor(dark, box=(1122, 54, 40, 56))
    light = Image.open(FRAMES_DIR / "dual-v2_09.png").convert("RGB")
    light = remove_cursor(light, box=(1122, 54, 40, 56))
    dk = dark.resize((OW, OH), Image.LANCZOS)
    lt = light.resize((OW, OH), Image.LANCZOS)

    R_MAX = math.hypot(OW, OH)
    SEG = FPS * 8

    class Dual:
        total = SEG
        seconds = 8.0

        def frame(self, t):
            if t < 3.2:
                return dk
            if t < 3.6:
                r = ease_io((t - 3.2) / 0.4)
                mask = Image.new("L", (OW, OH), 0)
                ImageDraw.Draw(mask).ellipse((OW - r * R_MAX, -r * R_MAX, OW + r * R_MAX, r * R_MAX), fill=255)
                return Image.composite(lt, dk, mask.filter(ImageFilter.GaussianBlur(1.2)))
            if t < 6.2:
                return lt
            r = ease_io((t - 6.2) / 0.4)
            mask = Image.new("L", (OW, OH), 0)
            ImageDraw.Draw(mask).ellipse((OW - r * R_MAX, -r * R_MAX, OW + r * R_MAX, r * R_MAX), fill=255)
            return Image.composite(dk, lt, mask.filter(ImageFilter.GaussianBlur(1.2)))

    return Dual(), None


# ------------------------------------------------------------------ 输出
def encode(tl, extra, out_path: Path, ffmpeg: str):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [ffmpeg, "-y", "-v", "error",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{OW}x{OH}", "-r", str(FPS), "-i", "-",
         "-c:v", "libx264", "-preset", "medium", "-crf", "21",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_path)],
        stdin=subprocess.PIPE)
    n = 0
    for i in range(tl.total):
        t = i / tl.total * tl.seconds
        img = tl.frame(t)
        if extra:
            img = extra(img, t)
        proc.stdin.write(img.tobytes())
        n += 1
    proc.stdin.close()
    proc.wait()
    if proc.returncode:
        raise SystemExit(f"ffmpeg 编码失败: {out_path}")
    print("saved", out_path.name, f"{n} frames", f"{out_path.stat().st_size // 1024} KB")


def strip(tl, extra, name: str, times: list[float]):
    """把若干时刻的画面拼成胶片条，用来肉眼检查动效。"""
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    tiles = []
    for t in times:
        img = tl.frame(t)
        if extra:
            img = extra(img, t)
        tiles.append((t, img.resize((360, 224), Image.LANCZOS)))
    cols = min(len(tiles), 6)
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * 360, rows * 224), (0, 0, 0))
    d = ImageDraw.Draw(sheet)
    for i, (t, im) in enumerate(tiles):
        x, y = (i % cols) * 360, (i // cols) * 224
        sheet.paste(im, (x, y))
        d.text((x + 5, y + 5), f"{t:.2f}s", fill=(255, 80, 80))
    p = SHOT_DIR / f"strip_{name}.png"
    sheet.save(p)
    print("strip ->", p)


STORIES = {
    "spot-approval-v6.mp4": story_approval,
    "spot-workbench-v3.mp4": story_workbench,
    "spot-dual-v3.mp4": story_dual,
}


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "probe":
        for pa, pb in [("approval-v5_01", "approval-v5_04"), ("approval-v5_04", "approval-v5_14"),
                       ("workbench-v2_01", "workbench-v2_09")]:
            A = Image.open(FRAMES_DIR / f"{pa}.png").convert("RGB")
            B = Image.open(FRAMES_DIR / f"{pb}.png").convert("RGB")
            bx = region_boxes(A.resize((OW, OH), Image.LANCZOS), B.resize((OW, OH), Image.LANCZOS))
            print(f"\n{pa} -> {pb}: {len(bx)} 块")
            for b in bx:
                print("   ", b, f"h={b[3]-b[1]} w={b[2]-b[0]}")
            vis = A.copy()
            d = ImageDraw.Draw(vis)
            for i, b in enumerate(bx):
                sb = tuple(v / SCALE for v in b)
                d.rectangle(sb, outline=(255, 60, 60), width=3)
                d.text((sb[0] + 6, sb[1] + 4), str(i), fill=(255, 200, 60))
            vis.resize((1035, 645), Image.LANCZOS).save(SHOT_DIR / f"boxes_{pa}.png")
        return

    if mode == "strip":
        for name, fn in STORIES.items():
            tl, extra = fn()
            times = [round(tl.seconds * i / 11, 2) for i in range(12)]
            strip(tl, extra, name.replace(".mp4", ""), times)
        return

    ffmpeg = find_ffmpeg()
    only = [a for a in sys.argv[1:] if a.endswith(".mp4")] or None
    for name, fn in STORIES.items():
        if only and name not in only:
            continue
        tl, extra = fn()
        encode(tl, extra, OUT_DIR / name, ffmpeg)


if __name__ == "__main__":
    main()
