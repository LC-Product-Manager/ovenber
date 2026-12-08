"""光球渲染器：PIL 逐帧画"Siri 风"发光能量球（2026-12-08）。

render(level, angle, text, flash) → PIL RGBA 图
- level 0~1  说话音量（光环扩散/聚拢、核心变亮、飘带提速）
- angle     飘带旋转角（度）
- text      球下方一行提示字
- flash 0~1 唤醒闪亮衰减
"""
from __future__ import annotations

BALL = 168          # 窗口边长（物理像素；进程 DPI-aware）
CORE_R = 54
_TEXT_FONT_SIZE = 13

_font_cache = None


def _font():
    global _font_cache
    if _font_cache is None:
        from PIL import ImageFont

        for p in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhboot.ttc",
                  r"C:\Windows\Fonts\simhei.ttf"):
            try:
                _font_cache = ImageFont.truetype(p, _TEXT_FONT_SIZE)
                break
            except Exception:
                continue
        if _font_cache is None:
            _font_cache = ImageFont.load_default()
    return _font_cache


def render(level: float, angle: float, text: str, flash: float = 0.0):
    import math as m

    from PIL import Image, ImageDraw, ImageFilter

    S = BALL
    c = S // 2
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # ① 底晕（深空紫，随音量/闪亮增强）
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gr = CORE_R + 26 + level * 24 + flash * 14
    ga = int(40 + level * 55 + flash * 90)
    gd.ellipse([c - gr, c - gr, c + gr, c + gr], fill=(42, 44, 128, min(255, ga)))
    glow = glow.filter(ImageFilter.GaussianBlur(18))
    img = Image.alpha_composite(img, glow)

    # ② 说话光环：三圈涟漪（音量越大越外扩）
    if level > 0.03:
        halos = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        hd = ImageDraw.Draw(halos)
        for k, (col, w0) in enumerate([((38, 198, 218), 3), ((255, 82, 135), 2), ((67, 220, 203), 2)]):
            r = CORE_R + 8 + k * 9 + level * 26
            a = int(level * (210 - k * 60))
            if a > 10:
                hd.ellipse([c - r, c - r, c + r, c + r], outline=col + (a,), width=w0)
        halos = halos.filter(ImageFilter.GaussianBlur(1.2))
        img = Image.alpha_composite(img, halos)

    # ③ 三瓣飘带（旋转 + 柔边）
    petals = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    pd = ImageDraw.Draw(petals)
    bands = [
        (6, -28, 34, 17, (255, 82, 135, 135)),
        (-24, 26, 30, 15, (185, 134, 237, 125)),
        (26, 4, 40, 11, (67, 220, 203, 145)),
    ]
    for dx, dy, rx, ry, col in bands:
        rad = m.radians(angle)
        px = c + dx * m.cos(rad) - dy * m.sin(rad)
        py = c + dy * m.cos(rad) + dx * m.sin(rad)
        pd.ellipse([px - rx, py - ry, px + rx, py + ry], fill=col)
    petals = petals.filter(ImageFilter.GaussianBlur(6))
    # 飘带裁进球内
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).ellipse([c - CORE_R - 6, c - CORE_R - 6, c + CORE_R + 6, c + CORE_R + 6], fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(8))
    img.paste(petals, (0, 0), Image.composite(petals.split()[3], Image.new("L", (S, S), 0), mask))

    # ④ 球体：径向渐变（外→内叠，内层亮色压上层）
    ball = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bd = ImageDraw.Draw(ball)
    grad = [
        (CORE_R + 4, (8, 95, 99, 150)),
        (CORE_R - 2, (28, 120, 160, 165)),
        (CORE_R - 9, (90, 60, 200, 180)),
        (CORE_R - 16, (180, 80, 220, 200)),
        (CORE_R - 23, (255, 82, 135, 220)),
        (CORE_R - 31, (255, 200, 228, 240)),
        (11, (255, 255, 255, 255)),
    ]
    for r, col in grad:
        bd.ellipse([c - r, c - r, c + r, c + r], fill=col)
    ball = ball.filter(ImageFilter.GaussianBlur(3))
    img = Image.alpha_composite(img, ball)

    # ⑤ 球壳：环形渐变弧（酒红→紫→湖青，磨砂感）
    shell = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shell)
    ring_r = CORE_R + 2
    seg_colors = [(140, 24, 56), (106, 32, 112), (56, 39, 99), (23, 96, 122), (8, 95, 99)]
    for i, col in enumerate(seg_colors):
        sd.arc([c - ring_r, c - ring_r, c + ring_r, c + ring_r],
               i * 72 + 6, (i + 1) * 72 - 6, fill=col + (140,), width=7)
    shell = shell.filter(ImageFilter.GaussianBlur(2.2))
    img = Image.alpha_composite(img, shell)

    # ⑥ 白色光核（呼吸 + 说话增亮 + 唤醒闪亮）
    import time as _t

    breathe = 0.5 + 0.5 * m.sin(_t.monotonic() * 2.4)
    core_r = 15 + level * 8 + flash * 10 + breathe * 2.5
    ca = int(150 + level * 105 + flash * 100)
    core = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(core).ellipse(
        [c - core_r, c - core_r, c + core_r, c + core_r], fill=(255, 255, 255, min(255, ca)))
    core = core.filter(ImageFilter.GaussianBlur(6))
    img = Image.alpha_composite(img, core)

    # ⑦ 提示文字（球下）
    if text:
        d = ImageDraw.Draw(img)
        f = _font()
        tw = d.textlength(text, font=f)
        th = _TEXT_FONT_SIZE + 4
        d.text((c - tw / 2, S - th - 6), text, font=f, fill=(150, 168, 196, 225))
    return img
