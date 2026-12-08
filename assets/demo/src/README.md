<!-- SPDX-License-Identifier: AGPL-3.0-only -->
# Demo animation source

`index.html` draws the README demo as a pure function of time (`window.seek(ms)`; preview in a browser with `?lang=zh&play=1`).
`snap.swift` steps it frame by frame in the system WebKit, and `render.sh` turns the frames into the GIF and MP4 files one level up.
To regenerate everything (macOS with Xcode command line tools and ffmpeg): `bash assets/demo/src/render.sh` (or `... render.sh zh` for one language).
Frames and the compiled helper go to `$WORK` (default `$TMPDIR/ahoy-demo`), never into the repository.
Everything on screen is fictional (project `acme-web`); timings live in the `T` table and strings in `STR`, both in `index.html`.
