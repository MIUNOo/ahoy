# SPDX-License-Identifier: AGPL-3.0-only
"""把 assets/icon/*.svg 渲染成 App 资源目录里的 AppIcon PNG（2026-11-28）。

依赖 resvg-py + Pillow（随便一个 venv 里 `pip install resvg-py pillow`，不进项目依赖）：

    python assets/icon/render.py

写到 apps/Speech2Agent/Sources/Shared/Resources/Assets.xcassets/AppIcon.appiconset/：
- iOS：1024 单尺寸，浅色 / 深色 / 着色三份，不透明、满版方块（系统自己切圆角）。
- macOS：16–512 @1x/@2x，图案缩进 824×824、圆角 185 的圆角方块，四周透明 + 一点投影
  （Apple macOS 图标模板的尺寸）。16/32 px 用 ahoy-icon-small.svg（笔画更粗、只留一道弧），
  不然缩下去 `>` 和两道弧糊成一团。
"""
import io
import pathlib

import resvg_py
from PIL import Image, ImageDraw, ImageFilter

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE.parents[1] / "apps/Speech2Agent/Sources/Shared/Resources/Assets.xcassets/AppIcon.appiconset"

CANVAS, BODY, RADIUS = 1024, 824, 185
INSET = (CANVAS - BODY) // 2


def render(name: str, size: int = CANVAS) -> Image.Image:
    svg = (HERE / name).read_text()
    png = bytes(resvg_py.svg_to_bytes(svg_string=svg, width=size, height=size))
    return Image.open(io.BytesIO(png)).convert("RGBA")


def mac_master(art: Image.Image) -> Image.Image:
    """1024 画布上的 macOS 图标：824 圆角方块 + 柔和投影，外面透明。"""
    ss = 4  # 超采样画圆角，边缘干净
    mask = Image.new("L", (CANVAS * ss, CANVAS * ss), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [INSET * ss, INSET * ss, (INSET + BODY) * ss - 1, (INSET + BODY) * ss - 1],
        radius=RADIUS * ss, fill=255)
    mask = mask.resize((CANVAS, CANVAS), Image.LANCZOS)

    shadow = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    shadow.putalpha(mask.point(lambda v: int(v * 0.30)))
    shadow = shadow.transform(shadow.size, Image.AFFINE, (1, 0, 0, 0, 1, -10)).filter(ImageFilter.GaussianBlur(12))

    body = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    body.paste(art.resize((BODY, BODY), Image.LANCZOS), (INSET, INSET))
    body.putalpha(mask)

    out = Image.new("RGBA", (CANVAS, CANVAS), (0, 0, 0, 0))
    out.alpha_composite(shadow)
    out.alpha_composite(body)
    return out


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    # iOS：不透明（App Store 拒带 alpha 的图标），存 RGB。
    for svg, png in (("ahoy-icon.svg", "ios-1024.png"),
                     ("ahoy-icon-dark.svg", "ios-1024-dark.png"),
                     ("ahoy-icon-tinted.svg", "ios-1024-tinted.png")):
        img = render(svg).convert("RGB")
        if "tinted" in png:
            img = img.convert("L")  # 着色图按亮度取色，给灰度图
        img.save(OUT / png)

    big = mac_master(render("ahoy-icon.svg"))
    small = mac_master(render("ahoy-icon-small.svg"))
    for pt in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            px = pt * scale
            src = small if px <= 32 else big
            src.resize((px, px), Image.LANCZOS).save(OUT / f"mac-{pt}@{scale}x.png")
    big.save(HERE / "ahoy-icon-macos-1024.png")
    print("ok →", OUT)


if __name__ == "__main__":
    main()
