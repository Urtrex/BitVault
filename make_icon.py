#!/usr/bin/env python3
"""Generate the BitVault application icon (bitvault.ico) with Pillow.

The icon is drawn as clean vector-style geometry on a 1024x1024 transparent
canvas and exported as a multi-resolution Windows .ico file.
Requires: pip install pillow
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
ICO_PATH = ROOT / "bitvault.ico"
PNG_PATH = ROOT / "bitvault.png"

S = 1024  # master canvas size


def hex_rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def rgba(value: str) -> tuple[int, int, int, int]:
    r, g, b = hex_rgb(value)
    return (r, g, b, 255)


BG_TOP = "#161B2E"
BG_BOTTOM = "#0F172A"
EDGE = "#38BDF8"
CYAN = "#38BDF8"
ARROW = "#60A5FA"
WHITE = "#FFFFFF"
GOLD = "#F59E0B"


def draw_icon() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # --- Dark rounded square with vertical gradient -------------------------
    margin = 104
    radius = 205
    box = (margin, margin, S - margin, S - margin)
    card_mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(card_mask).rounded_rectangle(box, radius=radius, fill=255)

    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    top = hex_rgb(BG_TOP)
    bottom = hex_rgb(BG_BOTTOM)
    for y in range(S):
        t = y / (S - 1)
        col = tuple(round(top[i] * (1 - t) + bottom[i] * t) for i in range(3))
        gd.line([(0, y), (S, y)], fill=col + (255,))
    img.paste(grad, (0, 0), card_mask)

    d = ImageDraw.Draw(img)
    # Subtle thin cyan/light-blue outline around the rounded square
    d.rounded_rectangle(box, radius=radius, outline=rgba(EDGE), width=15)

    # --- Crescent moon on the left (open side points to the centre) ----------
    moon_layer = Image.new("L", (S, S), 0)
    md = ImageDraw.Draw(moon_layer)
    md.ellipse((196, 340, 506, 650), fill=255)       # outer circle
    md.ellipse((282, 332, 558, 610), fill=0)          # cut-out to form crescent
    moon_color = Image.new("RGBA", (S, S), rgba(CYAN))
    img.paste(moon_color, (0, 0), moon_layer)

    # --- Circular refresh / transcode arrow around the play button -----------
    cx, cy, r = 606, 502, 198
    width = 34
    theta_start, theta_end = 305.0, 151.0   # clockwise arc, open on the left
    d.arc((cx - r, cy - r, cx + r, cy + r), start=theta_start,
          end=theta_end, fill=rgba(ARROW), width=width)

    # Round start cap
    ts = math.radians(theta_start)
    sx, sy = cx + r * math.cos(ts), cy + r * math.sin(ts)
    d.ellipse((sx - width / 2, sy - width / 2, sx + width / 2, sy + width / 2),
              fill=rgba(ARROW))

    # Arrowhead at the end of the arc (clockwise tangent)
    te = math.radians(theta_end)
    ex, ey = cx + r * math.cos(te), cy + r * math.sin(te)
    tx, ty = -math.sin(te), math.cos(te)       # clockwise tangent
    px, py = -ty, tx                           # perpendicular
    tip = (ex + tx * 70, ey + ty * 70)
    base_c = (ex - tx * 12, ey - ty * 12)
    b1 = (base_c[0] + px * 49, base_c[1] + py * 49)
    b2 = (base_c[0] - px * 49, base_c[1] - py * 49)
    d.polygon([tip, b1, b2], fill=rgba(ARROW))

    # --- White play triangle in the centre/right ------------------------------
    play = [(538, 376), (538, 628), (760, 502)]
    d.polygon(play, fill=rgba(WHITE))
    # slightly round the triangle corners
    for vx, vy in play:
        d.ellipse((vx - 17, vy - 17, vx + 17, vy + 17), fill=rgba(WHITE))

    # --- Small sharp five-point gold star (top right, night accent) ----------
    scx, scy, outer, inner = 792, 294, 56, 24
    points = []
    for i in range(10):
        ang = math.radians(-90 + i * 36)
        rr = outer if i % 2 == 0 else inner
        points.append((scx + rr * math.cos(ang), scy + rr * math.sin(ang)))
    d.polygon(points, fill=rgba(GOLD))

    return img


def main() -> None:
    img = draw_icon()
    img.save(PNG_PATH, format="PNG")
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    img.save(ICO_PATH, format="ICO", sizes=sizes)
    print(f"Wrote {ICO_PATH} and {PNG_PATH}")


if __name__ == "__main__":
    main()
