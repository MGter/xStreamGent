"""生成桌面端图标（xsgent.ico / tray.png），绘制规则与网页 favicon（static/icon.svg）一致。

在仓库根目录执行：uv run python packaging/windows/make_icons.py
产物提交进仓库；scripts/build-windows.ps1 在冻结前也会自动调用本脚本，防止图标与打包产物不同步。

当前设计对应 static/icon.svg 的 Fusion B 图标：深色渐变圆角底 + 两条交叉渐变曲线 + 五个节点圆点。
用 1024×1024 母版绘制后再缩小到各尺寸，保证小图边缘平滑。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "src" / "xsgent" / "desktop" / "assets"
SIZES = [16, 24, 32, 48, 64, 128, 256]
MASTER_SIZE = 1024  # 64×64 viewBox 的 16 倍超采样


def _hex(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def _lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        round(a[0] + (b[0] - a[0]) * t),
        round(a[1] + (b[1] - a[1]) * t),
        round(a[2] + (b[2] - a[2]) * t),
    )


def _gradient_image(
    size: int,
    start: tuple[float, float],
    end: tuple[float, float],
    stops: list[tuple[float, tuple[int, int, int]]],
) -> Image.Image:
    """按两点方向生成线性渐变图（坐标是 64×64 viewBox 下的原始单位）。"""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length_sq = dx * dx + dy * dy
    pixels = Image.new("RGBA", (size, size))
    data = pixels.load()
    unit = size / 64
    for y in range(size):
        py = (y + 0.5) / unit
        for x in range(size):
            px = (x + 0.5) / unit
            t = ((px - start[0]) * dx + (py - start[1]) * dy) / length_sq
            t = min(1.0, max(0.0, t))
            for index in range(1, len(stops)):
                t0, c0 = stops[index - 1]
                t1, c1 = stops[index]
                if t <= t1 or index == len(stops) - 1:
                    local = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
                    data[x, y] = (*_lerp(c0, c1, min(1.0, max(0.0, local))), 255)
                    break
    return pixels


def _cubic_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    steps: int = 160,
) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for index in range(steps + 1):
        t = index / steps
        u = 1 - t
        x = u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0]
        y = u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1]
        points.append((x, y))
    return points


def _stroke_mask(points: list[tuple[float, float]], width: float, size: int) -> Image.Image:
    """沿采样点逐个盖圆形成粗线（等价于圆头圆角描边，避免粗折线出现接缝）。"""
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    unit = size / 64
    radius = max(1, round(width * unit)) / 2
    for x, y in points:
        sx, sy = x * unit, y * unit
        draw.ellipse((sx - radius, sy - radius, sx + radius, sy + radius), fill=255)
    return mask


def _draw_icon(size: int) -> Image.Image:
    """按 icon.svg 的几何与配色在 size×size 画布上绘制图标。"""
    unit = size / 64
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    # 圆角底：x=2 y=2 w=60 h=60 rx=15，斜向渐变 #191632 -> #0b0c18
    radius = 15 * unit
    background = _gradient_image(
        size,
        (2, 2),
        (62, 62),
        [(0.0, _hex("#191632")), (1.0, _hex("#0b0c18"))],
    )
    radius_mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(radius_mask).rounded_rectangle(
        (2 * unit, 2 * unit, 62 * unit, 62 * unit), radius=radius, fill=255
    )
    canvas.paste(background, (0, 0), radius_mask)

    # 边框：rgba(167,139,250,0.34)，1.5 宽居中描边
    stroke = 1.5 * unit
    border = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle(
        ((2 - 0.75) * unit, (2 - 0.75) * unit, (62 + 0.75) * unit, (62 + 0.75) * unit),
        radius=radius + 0.75 * unit,
        outline=(167, 139, 250, 87),
        width=max(1, round(stroke)),
    )
    canvas = Image.alpha_composite(canvas, border)

    # 两条交叉曲线，线宽 5 / 5.4，圆头端点
    s2 = _cubic_points((16, 17), (24, 17), (28, 24), (32, 32))
    s2 += _cubic_points((32, 32), (36, 40), (40, 47), (48, 47))[1:]
    s2_gradient = _gradient_image(
        size,
        (16, 17),
        (48, 47),
        [
            (0.0, _hex("#818cf8")),
            (0.55, _hex("#c084fc")),
            (1.0, _hex("#e879f9")),
        ],
    )
    canvas.paste(s2_gradient, (0, 0), _stroke_mask(s2, 5.0, size))

    s1 = _cubic_points((16, 47), (24, 47), (28, 40), (32, 32))
    s1 += _cubic_points((32, 32), (36, 24), (40, 17), (48, 17))[1:]
    s1_gradient = _gradient_image(
        size,
        (16, 47),
        (48, 17),
        [
            (0.0, _hex("#6366f1")),
            (0.55, _hex("#38bdf8")),
            (1.0, _hex("#34d399")),
        ],
    )
    canvas.paste(s1_gradient, (0, 0), _stroke_mask(s1, 5.4, size))

    # 节点圆点：三个空心圆（深色填充 + 彩色描边）、一个实心绿点、中心白点
    draw = ImageDraw.Draw(canvas)
    for cx, cy, r, stroke_color in (
        (16, 17, 4.6, "#818cf8"),
        (16, 47, 4.6, "#6366f1"),
        (48, 47, 4.6, "#e879f9"),
    ):
        outer = r + 1.2
        draw.ellipse(
            ((cx - outer) * unit, (cy - outer) * unit, (cx + outer) * unit, (cy + outer) * unit),
            fill=(*_hex("#121126"), 255),
            outline=(*_hex(stroke_color), 255),
            width=max(1, round(2.4 * unit)),
        )
    draw.ellipse(
        ((48 - 5.2) * unit, (17 - 5.2) * unit, (48 + 5.2) * unit, (17 + 5.2) * unit),
        fill=(*_hex("#34d399"), 255),
    )
    draw.ellipse(
        ((32 - 4.2) * unit, (32 - 4.2) * unit, (32 + 4.2) * unit, (32 + 4.2) * unit),
        fill=(255, 255, 255, 255),
    )
    return canvas


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    master = _draw_icon(MASTER_SIZE)
    icons = [master.resize((size, size), Image.Resampling.LANCZOS) for size in SIZES]
    # 以最大尺寸为主图，其余尺寸作为附加页写入 ICO
    icons[-1].save(ASSETS / "xsgent.ico", format="ICO", sizes=[(s, s) for s in SIZES])
    icons[-2].save(ASSETS / "tray.png")
    print(f"已生成 {ASSETS / 'xsgent.ico'} 与 {ASSETS / 'tray.png'}")


if __name__ == "__main__":
    main()
