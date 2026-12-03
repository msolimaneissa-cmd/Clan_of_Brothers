#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""make_assets.py — يولّد صور GIF للألواح في assets/ (مرة واحدة)."""
import os
from PIL import Image, ImageDraw

W, H = 480, 270
FRAMES = 10
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
os.makedirs(OUT, exist_ok=True)


def base(color_top, color_bot):
    img = Image.new("RGB", (W, H), color_top)
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        c = tuple(int(a + (b - a) * t) for a, b in zip(color_top, color_bot))
        d.line([(0, y), (W, y)], fill=c)
    return img


def save(name, frames):
    path = os.path.join(OUT, name)
    frames[0].save(path, save_all=True, append_images=frames[1:],
                   duration=90, loop=0, optimize=True)
    print(f"  ✅ {name} ({os.path.getsize(path)//1024} KB)")


def anim_warning():
    frames = []
    for i in range(FRAMES):
        img = base((30, 20, 5), (120, 60, 0))
        d = ImageDraw.Draw(img)
        off = i * 24
        for x in range(-H, W + H, 48):  # شرائط متحركة
            d.polygon([(x + off, H), (x + off + 24, H),
                       (x + off + 24 + H, 0), (x + off + H, 0)],
                      fill=(255, 140, 0) if (x // 48) % 2 == 0 else (20, 14, 4))
        pulse = 60 + (i % 5) * 6
        d.polygon([(W // 2, 55), (W // 2 - pulse, 215), (W // 2 + pulse, 215)],
                  fill=(255, 190, 0), outline=(40, 25, 0), width=8)
        d.line([(W // 2, 105), (W // 2, 160)], fill=(40, 25, 0), width=14)
        d.ellipse([W // 2 - 8, 178, W // 2 + 8, 194], fill=(40, 25, 0))
        frames.append(img)
    return frames


def anim_verify():
    frames = []
    for i in range(FRAMES):
        img = base((4, 40, 24), (8, 90, 55))
        d = ImageDraw.Draw(img)
        p = i % 5
        r = 70 + p * 6
        cx, cy = W // 2, H // 2
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(0, 255, 130), width=10)
        if p >= 2:
            d.line([(cx - 38, cy), (cx - 8, cy + 34), (cx + 44, cy - 38)],
                   fill=(255, 255, 255), width=16, joint="curve")
        frames.append(img)
    return frames


def anim_rules():
    frames = []
    for i in range(FRAMES):
        img = base((8, 18, 50), (16, 40, 110))
        d = ImageDraw.Draw(img)
        d.rectangle([110, 40, 370, 235], fill=(245, 248, 255), outline=(30, 60, 140), width=6)
        d.rectangle([110, 40, 240, 235], fill=(225, 234, 250))
        d.line([(240, 40), (240, 235)], fill=(30, 60, 140), width=4)
        shift = (i * 6) % 22
        for k in range(6):
            y = 70 + k * 26 + (shift if k > 2 else 0)
            if 60 < y < 220:
                d.line([(260, y), (350, y)], fill=(90, 110, 160), width=7)
        for k in range(5):
            y = 75 + k * 26
            d.line([(135, y), (220, y)], fill=(120, 140, 190), width=6)
        frames.append(img)
    return frames


def anim_welcome():
    frames = []
    colors = [(255, 80, 120), (80, 200, 255), (255, 210, 60), (120, 255, 140),
              (200, 120, 255)]
    for i in range(FRAMES):
        img = base((10, 45, 30), (16, 90, 55))
        d = ImageDraw.Draw(img)
        for n in range(40):  # كونفيتي
            x = (n * 53 + i * 17) % W
            y = (n * 37 + i * 26) % H
            c = colors[n % len(colors)]
            d.ellipse([x, y, x + 10, y + 10], fill=c)
        # قلب نابض
        p = abs(i - 5)
        s = 46 - p * 3
        cx, cy = W // 2, H // 2
        d.ellipse([cx - s, cy - s // 2 - 6, cx, cy + s // 2 - 6], fill=(255, 70, 110))
        d.ellipse([cx, cy - s // 2 - 6, cx + s, cy + s // 2 - 6], fill=(255, 70, 110))
        d.polygon([(cx - s + 6, cy + 4), (cx + s - 6, cy + 4), (cx, cy + s + 14)],
                  fill=(255, 70, 110))
        frames.append(img)
    return frames


def anim_roles():
    frames = []
    for i in range(FRAMES):
        img = base((35, 12, 55), (85, 30, 140))
        d = ImageDraw.Draw(img)
        import math
        cx, cy = W // 2, H // 2
        rot = i * 6
        for ring in (95, 70):
            pts = []
            for a in range(0, 360, 60):
                ang = math.radians(a + rot)
                pts.append((cx + ring * math.cos(ang), cy + ring * math.sin(ang)))
            d.polygon(pts, outline=(255, 215, 80), fill=None, width=6)
        p = i % 5
        r = 34 + p * 4
        pts = []
        for a in range(0, 360, 72):
            ang = math.radians(a - 90)
            pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
            ang2 = math.radians(a - 90 + 36)
            pts.append((cx + r * 0.45 * math.cos(ang2), cy + r * 0.45 * math.sin(ang2)))
        d.polygon(pts, fill=(255, 225, 110), outline=(120, 80, 0))
        frames.append(img)
    return frames


def anim_shop():
    frames = []
    for i in range(FRAMES):
        img = base((50, 35, 4), (110, 80, 8))
        d = ImageDraw.Draw(img)
        bounce = abs((i % 5) - 2) * 5
        y = 90 + bounce
        d.polygon([(140, y), (330, y), (300, y + 80), (170, y + 80)],
                  fill=(255, 190, 40), outline=(70, 45, 0), width=6)
        d.line([(140, y), (120, y - 34), (96, y - 34)], fill=(70, 45, 0), width=10)
        for wx in (185, 285):
            d.ellipse([wx - 18, y + 82, wx + 18, y + 118], fill=(50, 30, 0),
                      outline=(255, 220, 120), width=5)
        for k in range(3):
            d.line([(185 + k * 40, y + 20), (185 + k * 40, y + 60)],
                   fill=(120, 75, 0), width=8)
        frames.append(img)
    return frames


def anim_tickets():
    frames = []
    for i in range(FRAMES):
        img = base((50, 6, 14), (120, 16, 36))
        d = ImageDraw.Draw(img)
        x0, y0, x1, y1 = 90, 80, 390, 190
        d.rounded_rectangle([x0, y0, x1, y1], radius=24, fill=(255, 235, 220),
                            outline=(160, 30, 50), width=8)
        for cy in ((y0 + y1) // 2,):
            d.ellipse([x1 - 26, cy - 26, x1 + 26, cy + 26], fill=(130, 16, 36))
            d.ellipse([x0 - 26, cy - 26, x0 + 26, cy + 26], fill=(130, 16, 36))
        d.line([(x1 - 130, y0 + 18), (x1 - 130, y1 - 18)],
               fill=(200, 90, 110), width=6)
        d.text((x0 + 40, (y0 + y1) // 2 - 10), "TICKET", fill=(160, 30, 50))
        shine = x0 + ((i * 30) % (x1 - x0))
        d.line([(shine, y0 + 8), (shine - 40, y1 - 8)], fill=(255, 255, 255), width=8)
        frames.append(img)
    return frames


if __name__ == "__main__":
    print("🎨 بولّد الصور في assets/ …")
    save("warning.gif", anim_warning())
    save("verify.gif", anim_verify())
    save("rules.gif", anim_rules())
    save("welcome.gif", anim_welcome())
    save("roles.gif", anim_roles())
    save("shop.gif", anim_shop())
    save("tickets.gif", anim_tickets())
    print("✅ خلص — 7 صور جاهزة")
