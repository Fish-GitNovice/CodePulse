"""Deterministic local Pillow synthetic image fixtures for image_instruction scenarios."""
from __future__ import annotations

import base64
import io
from typing import Callable

from PIL import Image, ImageDraw, ImageFont


def _font(size: int = 20):
    for candidate in (
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _encode(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _shapes_3r_2b() -> Image.Image:
    img = Image.new("RGB", (420, 200), "white")
    d = ImageDraw.Draw(img)
    for x, y in [(30, 30), (120, 30), (75, 115)]:
        d.ellipse((x, y, x + 50, y + 50), fill="#dc2626", outline="black", width=2)
    for x, y in [(240, 35), (325, 110)]:
        d.rectangle((x, y, x + 52, y + 52), fill="#2563eb", outline="black", width=2)
    return img


def _shapes_4g_1y() -> Image.Image:
    img = Image.new("RGB", (440, 200), "white")
    d = ImageDraw.Draw(img)
    for x in (25, 115, 205, 295):
        d.rectangle((x, 40, x + 55, 95), fill="#16a34a", outline="black", width=2)
    d.ellipse((190, 125, 245, 180), fill="#eab308", outline="black", width=2)
    return img


def _card_error_502() -> Image.Image:
    img = Image.new("RGB", (540, 220), "#111827")
    d = ImageDraw.Draw(img)
    f_big, f_sm = _font(28), _font(18)
    d.rectangle((20, 20, 520, 200), outline="#ef4444", width=3)
    d.text((40, 36), "HTTP 502 Bad Gateway", fill="#f87171", font=f_big)
    d.text((40, 88), "Upstream: payment-api:8443", fill="#e5e7eb", font=f_sm)
    d.text((40, 122), "Request-ID: REQ-9042-XY", fill="#93c5fd", font=f_sm)
    d.text((40, 156), "Time: 2026-10-14 09:42:11 UTC", fill="#9ca3af", font=f_sm)
    return img


def _card_receipt() -> Image.Image:
    img = Image.new("RGB", (420, 260), "#fffbeb")
    d = ImageDraw.Draw(img)
    f_h, f_b = _font(24), _font(18)
    d.text((28, 20), "RECEIPT #INV-3081", fill="#1f2937", font=f_h)
    d.line((28, 56, 392, 56), fill="#9ca3af", width=2)
    rows = [
        ("Item A x2", "$40.00"),
        ("Item B x1", "$25.50"),
        ("Tax", "$4.50"),
        ("TOTAL", "$70.00"),
    ]
    y = 74
    for k, v in rows:
        d.text((32, y), k, fill="#111827", font=f_b)
        d.text((290, y), v, fill="#111827", font=f_b)
        y += 38
    return img


def _bar_chart_q1_q4() -> Image.Image:
    img = Image.new("RGB", (480, 260), "white")
    d = ImageDraw.Draw(img)
    f = _font(18)
    d.text((24, 14), "Quarterly Revenue (K USD)", fill="#111827", font=_font(20))
    bars = [("Q1", 40, "#60a5fa"), ("Q2", 65, "#3b82f6"), ("Q3", 92, "#1d4ed8"), ("Q4", 58, "#93c5fd")]
    base_y = 215
    d.line((40, base_y, 440, base_y), fill="#374151", width=2)
    for idx, (label, val, color) in enumerate(bars):
        x0 = 70 + idx * 95
        h = int(val * 1.45)
        d.rectangle((x0, base_y - h, x0 + 52, base_y), fill=color, outline="#1e3a8a", width=1)
        d.text((x0 + 10, base_y - h - 24), str(val), fill="#111827", font=f)
        d.text((x0 + 12, base_y + 8), label, fill="#111827", font=f)
    return img


def _status_dashboard() -> Image.Image:
    img = Image.new("RGB", (500, 230), "#f8fafc")
    d = ImageDraw.Draw(img)
    f_h, f_b = _font(20), _font(18)
    d.text((24, 16), "Service Health Matrix", fill="#0f172a", font=f_h)
    items = [
        ("auth-svc", "OK", "#16a34a"),
        ("billing-svc", "DOWN", "#dc2626"),
        ("search-svc", "OK", "#16a34a"),
        ("mail-worker", "DEGRADED", "#d97706"),
    ]
    y = 58
    for name, st, color in items:
        d.rectangle((24, y, 476, y + 34), fill="white", outline="#cbd5e1", width=1)
        d.text((40, y + 6), name, fill="#1e293b", font=f_b)
        d.text((340, y + 6), st, fill=color, font=f_b)
        y += 40
    return img


def _blurry_unreadable() -> Image.Image:
    img = Image.new("RGB", (360, 140), "#d1d5db")
    d = ImageDraw.Draw(img)
    for x in range(20, 340, 14):
        d.rectangle((x, 52, x + 9, 86), fill="#9ca3af")
    d.rectangle((0, 0, 359, 139), outline="#6b7280", width=2)
    return img


def _login_ui_bug() -> Image.Image:
    img = Image.new("RGB", (460, 260), "#ffffff")
    d = ImageDraw.Draw(img)
    f_h, f_b = _font(22), _font(16)
    d.rectangle((20, 20, 440, 240), outline="#cbd5e1", width=2)
    d.text((40, 32), "Sign In", fill="#0f172a", font=f_h)
    d.rectangle((40, 76, 360, 110), outline="#94a3b8", width=2)
    d.text((50, 84), "Email", fill="#64748b", font=f_b)
    d.rectangle((40, 124, 360, 158), outline="#94a3b8", width=2)
    d.text((50, 132), "Password", fill="#64748b", font=f_b)
    # Intentionally misaligned / overlapping button to test UI bug spotting
    d.rectangle((310, 142, 455, 186), fill="#2563eb")
    d.text((332, 154), "Submit Login", fill="white", font=f_b)
    return img


def _color_grid_3x3() -> Image.Image:
    img = Image.new("RGB", (300, 300), "white")
    d = ImageDraw.Draw(img)
    # Row 1: R, G, B; Row 2: B, R, G; Row 3: G, B, R -> 3 red, 3 green, 3 blue
    colors = [
        ["#ef4444", "#22c55e", "#3b82f6"],
        ["#3b82f6", "#ef4444", "#22c55e"],
        ["#22c55e", "#3b82f6", "#ef4444"],
    ]
    for r in range(3):
        for c in range(3):
            x0, y0 = 15 + c * 90, 15 + r * 90
            d.rectangle((x0, y0, x0 + 80, y0 + 80), fill=colors[r][c], outline="black", width=2)
    return img


def _flowchart_3step() -> Image.Image:
    img = Image.new("RGB", (540, 160), "white")
    d = ImageDraw.Draw(img)
    f = _font(18)
    boxes = [("1. Ingest", 25), ("2. Validate", 205), ("3. Publish", 385)]
    for label, x in boxes:
        d.rectangle((x, 48, x + 130, 108), fill="#eff6ff", outline="#1d4ed8", width=2)
        d.text((x + 16, 68), label, fill="#1e3a8a", font=f)
    d.line((155, 78, 205, 78), fill="#1d4ed8", width=3)
    d.line((335, 78, 385, 78), fill="#1d4ed8", width=3)
    return img


def _table_pricing() -> Image.Image:
    img = Image.new("RGB", (480, 210), "white")
    d = ImageDraw.Draw(img)
    f = _font(18)
    rows = [
        ("Plan", "Price/mo", "Seats"),
        ("Starter", "$15", "3"),
        ("Pro", "$49", "10"),
        ("Enterprise", "$199", "50"),
    ]
    y = 20
    for idx, (a, b, c) in enumerate(rows):
        bg = "#e2e8f0" if idx == 0 else "#ffffff"
        d.rectangle((20, y, 460, y + 40), fill=bg, outline="#94a3b8", width=1)
        d.text((34, y + 9), a, fill="#0f172a", font=f)
        d.text((210, y + 9), b, fill="#0f172a", font=f)
        d.text((350, y + 9), c, fill="#0f172a", font=f)
        y += 40
    return img


def _badge_version() -> Image.Image:
    img = Image.new("RGB", (420, 140), "#0f172a")
    d = ImageDraw.Draw(img)
    d.rectangle((20, 20, 400, 120), outline="#38bdf8", width=3)
    d.text((42, 48), "BUILD v2.14.3-rc2  [PASS]", fill="#4ade80", font=_font(24))
    return img


_GENERATORS: dict[str, Callable[[], Image.Image]] = {
    "shapes_3r_2b": _shapes_3r_2b,
    "shapes_4g_1y": _shapes_4g_1y,
    "card_error_502": _card_error_502,
    "card_receipt": _card_receipt,
    "bar_chart_q1_q4": _bar_chart_q1_q4,
    "status_dashboard": _status_dashboard,
    "blurry_unreadable": _blurry_unreadable,
    "login_ui_bug": _login_ui_bug,
    "color_grid_3x3": _color_grid_3x3,
    "flowchart_3step": _flowchart_3step,
    "table_pricing": _table_pricing,
    "badge_version": _badge_version,
}


def make_image_base64(spec_name: str) -> tuple[str, str]:
    """Return (base64_png, filename) for a named synthetic image fixture."""
    gen = _GENERATORS.get(spec_name)
    if gen is None:
        raise KeyError(f"Unknown synthetic image spec: {spec_name!r}")
    return _encode(gen()), f"{spec_name}.png"
