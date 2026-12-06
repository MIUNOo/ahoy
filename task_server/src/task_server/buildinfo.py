# SPDX-License-Identifier: AGPL-3.0-only
"""这个进程是哪个版本、哪次构建（2026-12-06，见 docs/2026-12-06-Mac下载即用设计.md §2.3 / §6）。

- ``version``：``AHOY_SERVICE_VERSION``（打包进 Ahoy.app 时启动器设的）优先，没有就用包自己的
  :data:`task_server.__version__`。后者和根目录 ``VERSION``、``pyproject.toml`` 由
  ``scripts/bump-version.sh`` 一起改、``scripts/check-version.sh`` 一起查（§7.5）。
  不读 ``importlib.metadata``：打包后的运行时把 site-packages 放在 ``PYTHONPATH`` 上，不一定
  带 dist-info；仓库里的 editable 安装又可能是改版本号之前装的，报出来的是旧号。
- ``build``：``AHOY_SERVICE_BUILD``，没设 = ``dev``（仓库里跑的、脚本装的 LaunchAgent）。

Mac 上的 App 拿 ``build`` 和自己包里的比，不一样就重启这个服务（§6.3）。两个值都会进
``/health`` 和日志，所以只收短的、安全的字符，别的当没设。
"""

from __future__ import annotations

import os
import re

from . import __version__

ENV_VERSION = "AHOY_SERVICE_VERSION"
ENV_BUILD = "AHOY_SERVICE_BUILD"
DEFAULT_BUILD = "dev"

_SAFE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")


def _clean(raw: object) -> str | None:
    if isinstance(raw, str) and _SAFE.match(raw.strip()):
        return raw.strip()
    return None


def service_version() -> str:
    return _clean(os.environ.get(ENV_VERSION)) or __version__


def service_build() -> str:
    return _clean(os.environ.get(ENV_BUILD)) or DEFAULT_BUILD


def service_info() -> dict[str, str]:
    """``{version, build}``：``/health``、日志里用。"""
    return {"version": service_version(), "build": service_build()}
