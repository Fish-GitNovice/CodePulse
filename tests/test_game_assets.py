"""Tests for 2D game sprite cutout and WebP Base64 asset bundling."""
from __future__ import annotations

import base64
from io import BytesIO
import json
import subprocess
import sys

from PIL import Image, ImageDraw

from codepulse.media.game_assets import cutout_sprite, pack_assets, slice_sheet


def _make_sprite_with_white_eyes(path, *, bg=(255, 255, 255)):
    img = Image.new('RGB', (200, 200), bg)
    draw = ImageDraw.Draw(img)
    # Green plant body in center
    draw.ellipse((50, 40, 150, 160), fill=(52, 178, 56), outline=(28, 92, 32), width=3)
    # Pure white eyes INSIDE the body (must NEVER be erased by cutout!)
    draw.ellipse((78, 76, 94, 92), fill=(255, 255, 255))
    draw.ellipse((106, 76, 122, 92), fill=(255, 255, 255))
    img.save(path)


def test_cutout_removes_solid_backdrop_and_preserves_interior_whites(tmp_path):
    raw = tmp_path / 'raw_pea.png'
    out = tmp_path / 'pea.png'
    _make_sprite_with_white_eyes(raw)

    meta = cutout_sprite(raw, out, max_size=128)
    assert meta['status'] == 'ok' and out.is_file()
    assert max(meta['width'], meta['height']) <= 128

    with Image.open(out) as sprite:
        rgba = sprite.convert('RGBA')
        w, h = rgba.size
        # Corners must be fully transparent
        assert rgba.getpixel((0, 0))[3] == 0
        assert rgba.getpixel((w - 1, 0))[3] == 0
        assert rgba.getpixel((0, h - 1))[3] == 0
        # Interior white eye region must remain opaque white (alpha == 255)
        opaque_whites = sum(
            1 for y in range(h) for x in range(w)
            if (p := rgba.getpixel((x, y)))[3] == 255 and p[0] > 235 and p[1] > 235 and p[2] > 235
        )
        assert opaque_whites >= 12


def test_pack_assets_builds_compact_webp_bundle_preserving_alpha(tmp_path):
    assets = tmp_path / 'assets'
    (assets / 'sprites').mkdir(parents=True)
    # Large background -> scaled to bg_max
    Image.new('RGB', (1600, 900), (60, 150, 50)).save(assets / 'bg-lawn.png')
    # Cutout transparent sprite -> scaled to sprite_max, alpha preserved
    raw = tmp_path / 'raw.png'
    _make_sprite_with_white_eyes(raw)
    cutout_sprite(raw, assets / 'sprites' / 'peashooter.png', max_size=256)

    out_js = tmp_path / 'src' / 'assets.js'
    summary = pack_assets(assets, out_js, bg_max=960, sprite_max=160, quality=80)
    assert summary['status'] == 'ok' and summary['count'] == 2
    text = out_js.read_text('utf-8')
    assert text.startswith('window.__GAME_ASSETS = ')
    payload = json.loads(text.removeprefix('window.__GAME_ASSETS = ').rstrip(';\n'))
    assert set(payload) == {'bg-lawn', 'sprites/peashooter'}
    assert all(v.startswith('data:image/webp;base64,') for v in payload.values())

    # Decode packed sprite and verify alpha survived WebP encoding
    raw_webp = base64.b64decode(payload['sprites/peashooter'].split(',', 1)[1])
    with Image.open(BytesIO(raw_webp)) as unpacked:
        assert 'A' in unpacked.getbands()
        assert max(unpacked.size) <= 160
        assert unpacked.convert('RGBA').getpixel((0, 0))[3] == 0


def test_game_assets_cli_cutout_and_pack(tmp_path):
    raw = tmp_path / 'raw.png'
    sprites = tmp_path / 'assets'
    out_sprite = sprites / 'hero.png'
    _make_sprite_with_white_eyes(raw, bg=(250, 250, 250))

    r1 = subprocess.run(
        [sys.executable, '-m', 'codepulse.media.game_assets', 'cutout', str(raw), str(out_sprite), '--max-size', '128'],
        capture_output=True, text=True, check=False,
    )
    assert r1.returncode == 0, r1.stderr
    assert json.loads(r1.stdout)['status'] == 'ok'

    out_json = tmp_path / 'bundle.json'
    r2 = subprocess.run(
        [sys.executable, '-m', 'codepulse.media.game_assets', 'pack', str(sprites), '--out', str(out_json)],
        capture_output=True, text=True, check=False,
    )
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout)['count'] == 1
    assert 'hero' in json.loads(out_json.read_text('utf-8'))


def test_cutout_handles_soft_gradient_backdrop_and_warns_on_broken_cutout(tmp_path):
    # 1. Soft studio gradient backdrop (#FAFAFA -> #DCDCDC) around a green sprite is cleanly removed
    grad = Image.new('RGB', (160, 160))
    px = grad.load()
    for y in range(160):
        v = int(250 - (y / 159) * 32)
        for x in range(160):
            px[x, y] = (v, v, v)
    ImageDraw.Draw(grad).ellipse((45, 45, 115, 115), fill=(40, 165, 50), outline=(22, 85, 28), width=3)
    src = tmp_path / 'grad.png'
    dst = tmp_path / 'grad_cut.png'
    grad.save(src)
    meta = cutout_sprite(src, dst, tolerance=32, max_size=128)
    assert meta['transparent_ratio'] > 0.55 and 'warning' not in meta

    # 2. Nearly opaque/unchanged image emits an explicit warning instead of silently passing a square box
    noisy = Image.new('RGB', (80, 80), (40, 120, 60))
    noisy.putpixel((0, 0), (255, 255, 255))
    noisy_src = tmp_path / 'noisy.png'
    noisy.save(noisy_src)
    warn_meta = cutout_sprite(noisy_src, tmp_path / 'noisy_cut.png', bg_color=(255, 255, 255))
    assert warn_meta['transparent_ratio'] < 0.05 and 'warning' in warn_meta


def test_slice_sheet_splits_grid_cuts_out_and_skips_blank_cells(tmp_path):
    # 2x2 sheet on white backdrop: 3 distinct sprites + 1 empty bottom-right cell
    sheet = Image.new('RGB', (400, 400), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    # Cell (0,0): Sunflower (orange circle)
    draw.ellipse((40, 40, 160, 160), fill=(240, 170, 30), outline=(120, 70, 10), width=3)
    # Cell (0,1): Peashooter (green circle + white eye)
    draw.ellipse((240, 40, 360, 160), fill=(50, 180, 50), outline=(25, 90, 25), width=3)
    draw.ellipse((285, 80, 305, 100), fill=(255, 255, 255))
    # Cell (1,0): Wallnut (brown oval)
    draw.ellipse((50, 230, 150, 370), fill=(180, 120, 60), outline=(90, 55, 25), width=3)
    # Cell (1,1): Pure blank white cell -> must be skipped
    sheet_path = tmp_path / 'sheet.png'
    sheet.save(sheet_path)

    out_dir = tmp_path / 'sprites'
    res = slice_sheet(sheet_path, out_dir, cols=2, rows=2, names=['sunflower', 'peashooter', 'wallnut', 'empty'], max_size=128)
    assert res['status'] == 'ok' and res['count'] == 3 and res['skipped'] == 1
    assert [item['name'] for item in res['items']] == ['sunflower', 'peashooter', 'wallnut']
    for name in ('sunflower', 'peashooter', 'wallnut'):
        p = out_dir / f'{name}.png'
        assert p.is_file()
        with Image.open(p) as im:
            assert im.convert('RGBA').getpixel((0, 0))[3] == 0
    assert not (out_dir / 'empty.png').exists()

    # CLI check
    cli_out = tmp_path / 'cli_sprites'
    run = subprocess.run(
        [sys.executable, '-m', 'codepulse.media.game_assets', 'slice', str(sheet_path), str(cli_out),
         '--cols', '2', '--rows', '2', '--names', 'sun,pea,nut'],
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)['count'] == 3
