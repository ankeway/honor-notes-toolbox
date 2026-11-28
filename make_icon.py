#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成「荣耀笔记工具箱」应用图标：极简圆角方块 + 笔记 + 同步箭头。"""
import math
from PIL import Image, ImageDraw
from pathlib import Path

S = 512  # 画布
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

R = 110  # 圆角半径

def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))

# --- 背景：对角渐变圆角方块（深蓝 → 青蓝） ---
c1, c2 = (30, 90, 190), (40, 170, 220)
grad = Image.new("RGBA", (S, S), (0, 0, 0, 0))
gd = ImageDraw.Draw(grad)
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=R, fill=255)
for y in range(S):
    t = (y / S * 0.6 + (1 - abs(x - S / 2) / S * 0.3)) if False else y / S
    gd.line([(0, y), (S, y)], fill=lerp(c1, c2, t) + (255,))
img.paste(grad, (0, 0), mask)
d = ImageDraw.Draw(img)

# --- 笔记本主体（白色圆角矩形，左下略偏） ---
bx0, by0, bx1, by1 = 128, 108, 384, 404
d.rounded_rectangle([bx0, by0, bx1, by1], radius=36, fill=(255, 255, 255, 255))
# 顶部色条（书签感）
d.rounded_rectangle([bx0, by0, bx1, by0 + 64], radius=36, fill=(235, 245, 255, 255))
d.rectangle([bx0, by0 + 36, bx1, by0 + 64], fill=(235, 245, 255, 255))
# 文本线条
for i, w in enumerate(((150, 190, 130))):
    pass
lines = [(176, 348), (176, 296), (208, 244)]
for y, w in zip((350, 298, 246), (150, 190, 132)):
    d.rounded_rectangle([bx0 + 40, y - 11, bx0 + 40 + w, y + 11], radius=11,
                        fill=(70, 110, 160, 255))

# --- 同步箭头（右上角圆形徽章 + 双箭头环） ---
cx, cy, cr = 372, 128, 84
d.ellipse([cx - cr, cy - cr, cx + cr, cy + cr], fill=(255, 170, 60, 255))
d.ellipse([cx - cr + 10, cy - cr + 10, cx + cr - 10, cy + cr - 10],
          fill=(255, 255, 255, 0) if False else (255, 255, 255, 255))
# 双箭头（青蓝，顺时针循环）：两条弧线 + 端点切线方向的三角箭头
arrow = (25, 110, 185, 255)
aw = 18  # 弧线宽
# Pillow 屏幕坐标角度：0°=右，90°=下，180°=左，270°=上，顺时针增大
# 上弧：从左侧 170° 越过顶部画到右侧 350°；下弧：从右侧 -10° 越过底部画到左侧 170°
d.arc([cx - 46, cy - 46, cx + 46, cy + 46], start=170, end=350, fill=arrow, width=aw)
d.arc([cx - 46, cy - 46, cx + 46, cy + 46], start=-10, end=170, fill=arrow, width=aw)

def arrow_head(cx, cy, r, angle_deg, size=36):
    """在角度 angle_deg 的圆周点放置沿顺时针切线方向的三角箭头。"""
    a = math.radians(angle_deg)
    tang = a + math.pi / 2                       # 顺时针切线方向
    nx, ny = math.cos(a), math.sin(a)            # 半径法向（外）
    tx, ty = math.cos(tang), math.sin(tang)
    tip = (cx + (r + size * 0.35) * nx, cy + (r + size * 0.35) * ny)
    back = (tip[0] - size * tx, tip[1] - size * ty)
    w1 = (back[0] + size * 0.62 * nx, back[1] + size * 0.62 * ny)
    w2 = (back[0] - size * 0.62 * nx, back[1] - size * 0.62 * ny)
    d.polygon([tip, w1, w2], fill=arrow)

arrow_head(cx, cy, 44, 350)   # 上弧终点（右侧），顺时针指向下
arrow_head(cx, cy, 44, 170)   # 下弧终点（左侧），顺时针指向上

# --- 保存多尺寸 ico + png ---
out = Path(__file__).parent
png = out / "app_icon.png"
img.save(png)
sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
img.save(out / "app_icon.ico", sizes=sizes)
print("saved app_icon.png / app_icon.ico")
