"""2D game sprite cutout and single-HTML WebP data-URI asset bundler.

CLI usage:
    python -m codepulse.media.game_assets cutout input.png output.png [--tolerance 36] [--feather 14] [--max-size 256]
    python -m codepulse.media.game_assets pack assets_dir --out src/js/assets.js [--bg-max 1280] [--sprite-max 256] [--quality 82]

Why this exists:
    Image generators (ComfyUI / OpenAI) produce opaque rectangular images.
    Naive global color keying deletes white teeth/eyes inside game sprites.
    Edge-connected flood-fill + anti-aliased alpha feathering + fringe color
    decontamination produces clean transparent RGBA sprites ready for Canvas 2D,
    and WebP data-URI packing keeps a single self-contained HTML compact.
"""
from __future__ import annotations

import argparse
import base64
from collections import deque
from io import BytesIO
import json
import math
from pathlib import Path
import re
import sys

from PIL import Image

IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp'}


def _color_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2)


def _sample_border_bg(image: Image.Image) -> tuple[int, int, int]:
    """Estimate uniform backdrop RGB by taking the median of border pixels."""
    rgb = image.convert('RGB')
    w, h = rgb.size
    px = rgb.load()
    samples: list[tuple[int, int, int]] = []
    step_x = max(1, w // 32)
    step_y = max(1, h // 32)
    for x in range(0, w, step_x):
        samples.append(px[x, 0])
        samples.append(px[x, h - 1])
    for y in range(0, h, step_y):
        samples.append(px[0, y])
        samples.append(px[w - 1, y])
    if not samples:
        return (255, 255, 255)
    rs = sorted(c[0] for c in samples)
    gs = sorted(c[1] for c in samples)
    bs = sorted(c[2] for c in samples)
    mid = len(samples) // 2
    return (rs[mid], gs[mid], bs[mid])


def cutout_sprite(
    src: str | Path,
    dst: str | Path,
    *,
    tolerance: float = 38.0,
    feather: float = 18.0,
    max_size: int = 256,
    pad: int = 4,
    bg_color: tuple[int, int, int] | None = None,
) -> dict:
    """Remove a solid border-connected backdrop cleanly while preserving interior whites."""
    src_path = Path(src)
    dst_path = Path(dst)
    with Image.open(src_path) as opened:
        rgba = opened.convert('RGBA')

    w, h = rgba.size
    if w == 0 or h == 0:
        raise ValueError('输入图片尺寸无效')

    bg = bg_color if bg_color is not None else _sample_border_bg(rgba)
    px = rgba.load()
    hard_tol = max(1.0, float(tolerance))
    soft_tol = hard_tol + max(0.0, float(feather))

    # 1. Edge-connected flood fill marks only exterior backdrop pixels, protecting interior whites (eyes/teeth).
    visited = bytearray(w * h)
    exterior = bytearray(w * h)
    queue: deque[tuple[int, int]] = deque()

    def try_seed(x: int, y: int) -> None:
        idx = y * w + x
        if visited[idx]:
            return
        r, g, b, a = px[x, y]
        if a <= 10 or _color_distance((r, g, b), bg) <= hard_tol:
            visited[idx] = 1
            exterior[idx] = 1
            queue.append((x, y))

    for x in range(w):
        try_seed(x, 0)
        try_seed(x, h - 1)
    for y in range(h):
        try_seed(0, y)
        try_seed(w - 1, y)

    while queue:
        cx, cy = queue.popleft()
        pr, pg, pb, _ = px[cx, cy]
        for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
            if 0 <= nx < w and 0 <= ny < h:
                nidx = ny * w + nx
                if not visited[nidx]:
                    r, g, b, a = px[nx, ny]
                    dist_bg = _color_distance((r, g, b), bg)
                    is_backdrop = (
                        a <= 10
                        or dist_bg <= hard_tol
                        or (dist_bg <= hard_tol * 1.45 and _color_distance((r, g, b), (pr, pg, pb)) <= 12.0)
                    )
                    if is_backdrop:
                        visited[nidx] = 1
                        exterior[nidx] = 1
                        queue.append((nx, ny))

    transparent_count = sum(exterior)
    transparent_ratio = round(transparent_count / max(1, w * h), 4)

    # 2. Clear exterior pixels and feather/decontaminate the 1-2px silhouette fringe touching exterior.
    for y in range(h):
        row_off = y * w
        for x in range(w):
            idx = row_off + x
            if exterior[idx]:
                r, g, b, _ = px[x, y]
                px[x, y] = (r, g, b, 0)
                continue
            if feather <= 0:
                continue
            touches_ext = (
                (x > 0 and exterior[idx - 1])
                or (x + 1 < w and exterior[idx + 1])
                or (y > 0 and exterior[idx - w])
                or (y + 1 < h and exterior[idx + w])
            )
            if not touches_ext:
                continue
            r, g, b, a = px[x, y]
            dist = _color_distance((r, g, b), bg)
            if dist < soft_tol:
                frac = max(0.0, min(1.0, (dist - hard_tol * 0.5) / max(1.0, soft_tol - hard_tol * 0.5)))
                new_a = int(round(a * frac))
                if 0 < frac < 1.0:
                    # Un-premultiply backdrop spill from translucent edge pixel.
                    inv = 1.0 / max(0.25, frac)
                    r = max(0, min(255, int(round(bg[0] + (r - bg[0]) * inv))))
                    g = max(0, min(255, int(round(bg[1] + (g - bg[1]) * inv))))
                    b = max(0, min(255, int(round(bg[2] + (b - bg[2]) * inv))))
                px[x, y] = (r, g, b, new_a)

    # 3. Auto-crop transparent margin with small safe padding.
    bbox = rgba.getbbox()
    if bbox is not None:
        left = max(0, bbox[0] - pad)
        top = max(0, bbox[1] - pad)
        right = min(w, bbox[2] + pad)
        bottom = min(h, bbox[3] + pad)
        rgba = rgba.crop((left, top, right, bottom))

    # 4. Downscale smoothly to game sprite budget if requested.
    if max_size and max(rgba.size) > max_size:
        scale = max_size / max(rgba.size)
        new_size = (max(1, round(rgba.width * scale)), max(1, round(rgba.height * scale)))
        rgba = rgba.resize(new_size, Image.Resampling.LANCZOS)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = dst_path.suffix.lower()
    if suffix == '.webp':
        rgba.save(dst_path, format='WEBP', quality=88, method=6)
    else:
        rgba.save(dst_path, format='PNG', optimize=True)

    warning = ''
    if transparent_ratio < 0.05:
        warning = '背景几乎未被去除（透明占比 < 5%），可能残留整块底色方框；请确认原图是纯色底或适当调大 --tolerance 后重扣并 read_image 核对。'
    elif transparent_ratio > 0.95:
        warning = '透明占比超过 95%，角色主体可能被误扣；请调小 --tolerance 或换更清晰的高对比背景色后重扣并 read_image 核对。'

    result = {
        'status': 'ok',
        'source': str(src_path),
        'output': str(dst_path),
        'width': rgba.width,
        'height': rgba.height,
        'bg_rgb': list(bg),
        'transparent_ratio': transparent_ratio,
        'bytes': dst_path.stat().st_size,
    }
    if warning:
        result['warning'] = warning
    return result


def _asset_key(root: Path, path: Path) -> str:
    rel = path.relative_to(root).with_suffix('').as_posix()
    return re.sub(r'[^a-zA-Z0-9_/-]+', '_', rel).strip('_')


def pack_assets(
    assets_dir: str | Path,
    out_path: str | Path,
    *,
    bg_max: int = 1280,
    sprite_max: int = 256,
    quality: int = 82,
    var_name: str = 'window.__GAME_ASSETS',
) -> dict:
    """Compress all images in assets_dir into WebP Base64 data URIs for single-HTML embedding."""
    root = Path(assets_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f'素材目录不存在：{root}')

    files = sorted(p for p in root.rglob('*') if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)
    if not files:
        raise ValueError(f'素材目录中未找到图片文件：{root}')

    bundle: dict[str, str] = {}
    items: list[dict] = []
    total_raw_bytes = 0
    for file in files:
        key = _asset_key(root, file)
        is_bg = bool(re.search(r'(?:^|[/_-])(?:bg|background|lawn|stage|scene|sky)(?:$|[/_-])', key, re.I))
        limit = bg_max if is_bg else sprite_max
        with Image.open(file) as opened:
            has_alpha = 'A' in opened.getbands()
            img = opened.convert('RGBA' if has_alpha else 'RGB')
            if limit and max(img.size) > limit:
                scale = limit / max(img.size)
                img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                                 Image.Resampling.LANCZOS)
            buf = BytesIO()
            img.save(buf, format='WEBP', quality=max(30, min(98, int(quality))), method=6)
            data = buf.getvalue()
        total_raw_bytes += len(data)
        bundle[key] = 'data:image/webp;base64,' + base64.b64encode(data).decode('ascii')
        items.append({'key': key, 'width': img.width, 'height': img.height, 'bytes': len(data), 'alpha': has_alpha})

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == '.json':
        out.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding='utf-8')
    else:
        payload = json.dumps(bundle, ensure_ascii=False, separators=(',', ':'))
        out.write_text(f'{var_name} = {payload};\n', encoding='utf-8')

    return {
        'status': 'ok',
        'count': len(items),
        'output': str(out),
        'bundle_bytes': out.stat().st_size,
        'webp_bytes': total_raw_bytes,
        'items': items,
    }


def slice_sheet(
    src: str | Path,
    out_dir: str | Path,
    cols: int,
    rows: int,
    *,
    names: list[str] | None = None,
    cutout: bool = True,
    tolerance: float = 38.0,
    feather: float = 18.0,
    max_size: int = 256,
    pad: int = 4,
    bg_color: tuple[int, int, int] | None = None,
) -> dict:
    """Slice a uniform-style cols x rows sprite sheet into individual sprites (optionally cutout)."""
    if cols < 1 or rows < 1 or cols * rows > 128:
        raise ValueError('cols 和 rows 须为正整数且总格数不超过 128')
    src_path = Path(src)
    dst_root = Path(out_dir)
    dst_root.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as opened:
        sheet = opened.convert('RGBA')
    sw, sh = sheet.size
    if sw < cols or sh < rows:
        raise ValueError('精灵表尺寸小于网格行列数')

    cell_w = sw / cols
    cell_h = sh / rows
    items: list[dict] = []
    skipped = 0
    idx = 0
    for r in range(rows):
        for c in range(cols):
            x0, y0 = round(c * cell_w), round(r * cell_h)
            x1, y1 = round((c + 1) * cell_w), round((r + 1) * cell_h)
            tile = sheet.crop((x0, y0, x1, y1))
            if tile.getbbox() is None:
                skipped += 1
                idx += 1
                continue
            raw_name = names[idx].strip() if (names and idx < len(names) and names[idx].strip()) else f'tile_{r}_{c}'
            safe_name = re.sub(r'[^a-zA-Z0-9_-]+', '_', raw_name).strip('_') or f'tile_{r}_{c}'
            tile_path = dst_root / f'{safe_name}.png'
            if cutout:
                tmp_path = dst_root / f'.{safe_name}.raw.png'
                try:
                    tile.save(tmp_path, format='PNG')
                    meta = cutout_sprite(
                        tmp_path, tile_path,
                        tolerance=tolerance, feather=feather,
                        max_size=max_size, pad=pad, bg_color=bg_color,
                    )
                finally:
                    if tmp_path.exists():
                        tmp_path.unlink()
                if meta['transparent_ratio'] >= 0.995:
                    tile_path.unlink(missing_ok=True)
                    skipped += 1
                    idx += 1
                    continue
                items.append({'name': safe_name, 'row': r, 'col': c, **meta})
            else:
                if max_size and max(tile.size) > max_size:
                    scale = max_size / max(tile.size)
                    tile = tile.resize((max(1, round(tile.width * scale)), max(1, round(tile.height * scale))),
                                       Image.Resampling.LANCZOS)
                tile.save(tile_path, format='PNG', optimize=True)
                items.append({
                    'name': safe_name, 'row': r, 'col': c, 'output': str(tile_path),
                    'width': tile.width, 'height': tile.height, 'bytes': tile_path.stat().st_size,
                })
            idx += 1

    return {
        'status': 'ok',
        'source': str(src_path),
        'out_dir': str(dst_root),
        'cols': cols,
        'rows': rows,
        'count': len(items),
        'skipped': skipped,
        'items': items,
    }


def _parse_rgb(text: str | None) -> tuple[int, int, int] | None:
    if not text:
        return None
    cleaned = text.strip().lstrip('#')
    if re.fullmatch(r'[0-9a-fA-F]{6}', cleaned):
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    parts = [p.strip() for p in text.split(',')]
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        vals = tuple(int(p) for p in parts)
        if all(0 <= v <= 255 for v in vals):
            return vals  # type: ignore[return-value]
    raise ValueError('背景色需为 #RRGGBB 或 R,G,B')


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description='2D 游戏生图素材透明抠图与单文件 WebP 内联打包工具')
    sub = parser.add_subparsers(dest='command', required=True)

    p_cut = sub.add_parser('cutout', help='对纯色背景的生图角色/道具做边缘连通去底并自动裁边')
    p_cut.add_argument('src', help='源图片路径')
    p_cut.add_argument('dst', help='输出透明 PNG/WebP 路径')
    p_cut.add_argument('--tolerance', type=float, default=38.0, help='背景色容差（默认 38）')
    p_cut.add_argument('--feather', type=float, default=18.0, help='轮廓抗锯齿羽化宽度（默认 18）')
    p_cut.add_argument('--max-size', type=int, default=256, help='输出最长边像素上限（默认 256，0 不缩放）')
    p_cut.add_argument('--pad', type=int, default=4, help='自动裁边后保留透明边距（默认 4）')
    p_cut.add_argument('--bg', default=None, help='可选背景色（#FFFFFF 或 255,255,255），省略时自动从四边采样')

    p_pack = sub.add_parser('pack', help='将素材目录压缩为 WebP Base64 内联包（JS 或 JSON）')
    p_pack.add_argument('assets_dir', help='素材目录路径')
    p_pack.add_argument('--out', required=True, help='输出 .js 或 .json 文件路径')
    p_pack.add_argument('--bg-max', type=int, default=1280, help='背景图最长边上限（默认 1280）')
    p_pack.add_argument('--sprite-max', type=int, default=256, help='精灵图最长边上限（默认 256）')
    p_pack.add_argument('--quality', type=int, default=82, help='WebP 压缩质量 30-98（默认 82）')
    p_pack.add_argument('--var', default='window.__GAME_ASSETS', help='输出 JS 全局变量名')

    p_slice = sub.add_parser('slice', help='将同画风网格精灵表按行列切分为独立透明精灵')
    p_slice.add_argument('src', help='源精灵表图片路径')
    p_slice.add_argument('out_dir', help='输出精灵目录')
    p_slice.add_argument('--cols', type=int, required=True, help='列数')
    p_slice.add_argument('--rows', type=int, required=True, help='行数')
    p_slice.add_argument('--names', default='', help='可选逗号分隔精灵名，按行优先对应')
    p_slice.add_argument('--no-cutout', action='store_true', help='仅切图不做背景去底（源图已是透明 PNG 时）')
    p_slice.add_argument('--tolerance', type=float, default=38.0, help='背景色容差（默认 38）')
    p_slice.add_argument('--feather', type=float, default=18.0, help='轮廓抗锯齿羽化宽度（默认 18）')
    p_slice.add_argument('--max-size', type=int, default=256, help='输出最长边像素上限（默认 256）')
    p_slice.add_argument('--bg', default=None, help='可选背景色（#FFFFFF 或 255,255,255）')

    args = parser.parse_args(argv)
    try:
        if args.command == 'cutout':
            result = cutout_sprite(
                args.src, args.dst,
                tolerance=args.tolerance, feather=args.feather,
                max_size=args.max_size, pad=args.pad,
                bg_color=_parse_rgb(args.bg),
            )
        elif args.command == 'slice':
            names = [item.strip() for item in args.names.split(',') if item.strip()] if args.names else None
            result = slice_sheet(
                args.src, args.out_dir, args.cols, args.rows,
                names=names, cutout=not args.no_cutout,
                tolerance=args.tolerance, feather=args.feather,
                max_size=args.max_size, bg_color=_parse_rgb(args.bg),
            )
        else:
            result = pack_assets(
                args.assets_dir, args.out,
                bg_max=args.bg_max, sprite_max=args.sprite_max,
                quality=args.quality, var_name=args.var,
            )
        print(json.dumps(result, ensure_ascii=False))
    except Exception as exc:
        print(f'GAME_ASSETS_FAILED: {exc}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
