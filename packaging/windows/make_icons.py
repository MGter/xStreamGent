"""生成桌面端图标（xsgent.ico / tray.png），绘制规则与网页 favicon（static/icon.svg）一致。

在仓库根目录执行：uv run python packaging/windows/make_icons.py
产物提交进仓库，构建脚本不依赖本脚本；改图标设计时重新生成即可。
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "src" / "xsgent" / "desktop" / "assets"
SIZES = [16, 24, 32, 48, 64, 128, 256]
BACKGROUND = (18, 19, 20, 255)  # icon.svg 的 #121314
ACCENT = (217, 119, 87, 255)  # icon.svg 的 #d97757


def _star(size: int) -> Image.Image:
    """画一张 size×size 的圆角方块 + 四角星（超采样后缩小，保证小尺寸边缘干净）。"""
    scale = 8
    canvas = size * scale
    image = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    radius = canvas * 7 / 32
    draw.rounded_rectangle((0, 0, canvas - 1, canvas - 1), radius=radius, fill=BACKGROUND)

    # 与 SVG 一致：中心 (16,16)，外顶点到中心 12，内凹点到中心 4.1（1/4 边长比例）
    cx = cy = canvas / 2
    outer = canvas * (12 / 32)
    # 小尺寸下单薄的四角星会糊成一团，稍微加粗内凹的比例
    inner = canvas * (5.2 / 32 if size <= 24 else 4.4 / 32)
    points: list[tuple[float, float]] = []
    for index in range(8):
        angle = -math.pi / 2 + index * math.pi / 4
        reach = outer if index % 2 == 0 else inner
        points.append((cx + reach * math.cos(angle), cy + reach * math.sin(angle)))
    draw.polygon(points, fill=ACCENT)
    return image.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    icons = [_star(size) for size in SIZES]
    # 以最大尺寸为主图，其余尺寸作为附加页写入 ICO
    icons[-1].save(ASSETS / "xsgent.ico", format="ICO", sizes=[(s, s) for s in SIZES])
    icons[-2].save(ASSETS / "tray.png")
    print(f"已生成 {ASSETS / 'xsgent.ico'} 与 {ASSETS / 'tray.png'}")


if __name__ == "__main__":
    main()
