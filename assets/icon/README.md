# Ahoy app icon

A white speech bubble holding a navy `>` prompt and two "calling" arcs, on a marigold gradient: *"Ahoy! Your agent is calling you."*

| File | What it is |
|---|---|
| `ahoy-icon.svg` | The master: full-bleed 1024 × 1024. iOS uses it as is, and macOS uses it inside the rounded square. |
| `ahoy-icon-dark.svg` | The iOS 18 dark appearance: a marigold bubble on deep navy. |
| `ahoy-icon-tinted.svg` | The iOS 18 tinted appearance: grayscale on black, which the system tints. |
| `ahoy-icon-small.svg` | A simplified version for the 16 and 32 px macOS sizes, with heavier strokes and one arc. |
| `ahoy-icon-macos-1024.png` | A preview of the macOS master: an 824 px rounded square (radius 185) with a soft shadow on a transparent 1024 canvas. |
| `render.py` | Regenerates every PNG in `apps/Speech2Agent/Sources/Shared/Resources/Assets.xcassets/AppIcon.appiconset/`. |

Palette: the background runs from `#FFCB47` to `#F0960E`, and the glyph is navy `#1B2A4E`. The in-app accent colour is a deeper amber derived from the icon, `#A35500` in light mode and `#D97706` in dark mode. The marigold itself is too light to use for text on white.

## Regenerating the PNGs

```sh
python3 -m venv /tmp/icon-venv && /tmp/icon-venv/bin/pip install resvg-py pillow
/tmp/icon-venv/bin/python assets/icon/render.py
```

## Licence

This artwork is original to this project and is released under **the same licence as the project**, AGPL-3.0-only (see `LICENSE` and `NOTICE`). Copyright © 2026 MIUNOo.
