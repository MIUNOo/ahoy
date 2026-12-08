#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Regenerates assets/demo/ahoy-demo.{en,zh}.{gif,mp4} from index.html.
# Needs macOS with the Xcode command line tools (swiftc) and ffmpeg. Frames are drawn by the system
# WebKit through snap.swift. Frames and the compiled helper go to a work directory outside the
# repository (WORK, default: $TMPDIR/ahoy-demo). Run: bash assets/demo/src/render.sh [en zh]
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
OUT="$(cd "$SRC/.." && pwd)"
WORK="${WORK:-${TMPDIR:-/tmp}/ahoy-demo}"
FPS=30            # frames rendered per second (the MP4 rate)
GIF_FPS=15        # must divide FPS
GIF_COLORS=200
LANGS=("$@"); [ ${#LANGS[@]} -gt 0 ] || LANGS=(en zh)

mkdir -p "$WORK"
swiftc -O -o "$WORK/snap" "$SRC/snap.swift"

for lang in "${LANGS[@]}"; do
  frames="$WORK/frames-$lang"
  rm -rf "$frames"
  "$WORK/snap" "$SRC/index.html" "$lang" "$frames" "$FPS" 2

  # MP4: 1600x1000, H.264, yuv420p
  ffmpeg -loglevel error -y -framerate "$FPS" -i "$frames/%04d.png" \
    -c:v libx264 -preset slow -crf 18 -pix_fmt yuv420p -movflags +faststart \
    "$OUT/ahoy-demo.$lang.mp4"

  # GIF: 800x500, one global palette, no dithering (keeps the flat paper background flat and small)
  step=$((FPS / GIF_FPS))
  vf="select='not(mod(n\,$step))',setpts=N/($GIF_FPS*TB),scale=800:-1:flags=lanczos"
  ffmpeg -loglevel error -y -framerate "$FPS" -i "$frames/%04d.png" \
    -vf "$vf,palettegen=max_colors=$GIF_COLORS:stats_mode=full:reserve_transparent=0" -update 1 "$WORK/palette-$lang.png"
  ffmpeg -loglevel error -y -framerate "$FPS" -i "$frames/%04d.png" -i "$WORK/palette-$lang.png" \
    -lavfi "$vf[x];[x][1:v]paletteuse=dither=none:diff_mode=rectangle" -r "$GIF_FPS" -loop 0 \
    "$OUT/ahoy-demo.$lang.gif"

  /bin/ls -l "$OUT/ahoy-demo.$lang.gif" "$OUT/ahoy-demo.$lang.mp4"
done
