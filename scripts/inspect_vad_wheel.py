#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""看看 silero-vad 的 wheel 里都有什么，特别是 ONNX 模型在不在。

如果模型直接打包在 wheel 里，就能只用 onnxruntime 加载它，
省掉 torch + torchaudio 那 2GB 依赖。
"""

import sys
import zipfile
from pathlib import Path

wheel = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/vadchk/silero_vad-6.2.1-py3-none-any.whl")
with zipfile.ZipFile(wheel) as z:
    for info in sorted(z.infolist(), key=lambda i: -i.file_size):
        print(f"{info.file_size:>12,}  {info.filename}")
