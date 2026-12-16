#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 把 voice_gateway 和 task_server 连同一份可搬动的 Python、和跑它们的启动器「Ahoy Services」打成
# 一棵 Contents/ 子树，给「下载即用」的 Ahoy.app 用（2026-12-06）。scripts/release-mac.sh 调它，
# 再把整棵子树原样并进 Ahoy.app/Contents/。
#
#   bash ./scripts/build-python-bundle.sh build/python-bundle
#   bash ./scripts/build-python-bundle.sh build/python-bundle --version 0.1.0 --build 123
#   bash ./scripts/build-python-bundle.sh build/python-bundle --sign "Developer ID Application: …"
#   bash ./scripts/build-python-bundle.sh build/python-bundle --no-sign
#
# 产物（<输出目录>/ 下）：
#   Contents/Helpers/Ahoy Services                     启动器：进程里嵌 CPython（apps/AhoyServices）
#   Contents/Frameworks/libpython3.12.dylib            启动器经 rpath 链接它
#   Contents/Resources/ahoy-runtime/python/lib/…       标准库 + site-packages（含所有 .so）
#   manifest.txt                                       每个包的确切版本、各步耗时、大小
# 跑起来：<输出目录>/Contents/Helpers/Ahoy\ Services ws | task | selfcheck（见 apps/AhoyServices/Sources/main.c）
# --version / --build 编进启动器（AHOY_SERVICE_VERSION / AHOY_SERVICE_BUILD），默认 VERSION 和 dev。
# --entitlements 换掉启动器的 entitlements（默认：ad-hoc 用 apps/AhoyServices/AhoyServices-adhoc.entitlements，
# 真身份用 apps/AhoyServices/AhoyServices.entitlements）。
#
# 为什么这样做：
# - **没有 python3.12 可执行文件**：exec 一个 python3.12 的话，防火墙、TCC 授权框、活动监视器看到的
#   都是 python3.12。启动器在进程里初始化 CPython（Py_InitializeFromConfig，home 从自己的位置推），
#   进程就叫「Ahoy Services」、带自己的 Info.plist。代价：要留 libpython3.12.dylib（约 17 MB）。
#   构建时照旧用 bin/python3.12 装包、编字节码，签名前删掉。
# - libpython 放 Contents/Frameworks（库该在的地方）；.so 只能留在 python/lib 下面——CPython 按
#   sys.path 的目录找扩展模块，和 .py 挨着。每个 Mach-O 都单独签名，Resources 里的也一样。
# - 解释器用 python-build-standalone 的 install_only_stripped（arm64，3.12）：本身就是
#   为「解压到哪都能跑」做的，链接的只有系统库，没有指向构建机的绝对路径。
# - 每个下载都钉死版本并核对 sha256：解释器一份，wheel 一份一份地列在下面。**不在构建时
#   解依赖**——依赖关系是生成这张清单时用 `uv pip compile` 定下来的，构建只按清单下载、核对、装。
#   换版本：改下面两张表（见文件末尾「怎么更新清单」）。
# - silero-vad 只要它那个 ONNX 模型（vad.py 直接用 onnxruntime 推理），所以按 --no-deps
#   装、不带 PyTorch，和 CI 一样；装完只留 data/silero_vad.onnx。所有包都装进**解释器自己的
#   site-packages**（不用 --target / PYTHONPATH）：老的 vad.default_model_path() 按 purelib 找
#   模型，新的按 find_spec 找，两种在这个布局下都对；服务也就能用 -I（不看任何 PYTHON* 变量）起。
# - 我们自己的两个包按 wheel（非 editable）装进去：editable 装会写一条指向仓库的 .pth，
#   挪个地方就断。注意编的是**当前工作区**（没提交的改动也会进包）；出正式包时先 git stash 或
#   在干净的检出里跑。
# - claude_agent_sdk 的 wheel 自带一份约 200 MB 的 claude（_bundled/claude）。task-server
#   从来不用它：runner.resolve_cli_path 总是把用户自己装、自己登录过的 claude 的路径交给
#   ClaudeAgentOptions.cli_path（找不到就报 ClaudeNotFound，不会回落到 bundled）。删掉。
# - .pyc 预先编好，用 unchecked-hash：签名之后目录是只读的，运行时不该（也不能）再往里写
#   字节码；unchecked-hash 的 .pyc 不看源文件的修改时间，拷贝 / 解压改了时间也照样用。
# - 签名由内而外、一个 Mach-O 一个 Mach-O 地签，不用 --deep。默认 ad-hoc（-）；
#   带 hardened runtime（--options runtime）。真 Developer ID 签名、公证是另一回事，见文末。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

usage() {
    sed -n '3,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

OUT=""
SIGN_ID="-"
ENTITLEMENTS=""
DO_SIGN=1
VERSION="$(tr -d '[:space:]' < "$REPO_ROOT/VERSION")"
BUILD="dev"
while [ $# -gt 0 ]; do
    case "$1" in
        --sign) SIGN_ID="${2:?--sign 后面要跟签名身份（ad-hoc 用 -）}"; shift 2 ;;
        --entitlements) ENTITLEMENTS="${2:?--entitlements 后面要跟 plist 路径}"; shift 2 ;;
        --no-sign) DO_SIGN=0; shift ;;
        --version) VERSION="${2:?--version 后面要跟 X.Y.Z}"; shift 2 ;;
        --build) BUILD="${2:?--build 后面要跟构建号}"; shift 2 ;;
        -h|--help) usage 0 ;;
        -*) echo "不认识的参数：$1" >&2; usage 2 ;;
        *) [ -z "$OUT" ] || { echo "只能给一个输出目录" >&2; exit 2; }; OUT="$1"; shift ;;
    esac
done
[ -n "$OUT" ] || usage 2
[ -z "$ENTITLEMENTS" ] || [ -f "$ENTITLEMENTS" ] || { echo "找不到 entitlements 文件：$ENTITLEMENTS" >&2; exit 2; }
[ "$(uname -s)" = Darwin ] || { echo "只能在 macOS 上构建" >&2; exit 1; }
command -v uv >/dev/null || { echo "要先装 uv（brew install uv）：用它离线装 wheel、编我们自己的两个 wheel" >&2; exit 1; }

mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
CONTENTS="$OUT/Contents"
RUNTIME="$CONTENTS/Resources/ahoy-runtime"
PYROOT="$RUNTIME/python"
LAUNCHER="$CONTENTS/Helpers/Ahoy Services"
LIBPYTHON="$CONTENTS/Frameworks/libpython3.12.dylib"
CACHE="${AHOY_BUNDLE_CACHE:-$OUT/.cache}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/ahoy-pybundle.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$CACHE/wheels" "$CACHE/build-wheels"

T0=$SECONDS
TIMINGS=""
step() { echo; echo "==> $*"; STEP_NAME="$*"; STEP_T=$SECONDS; }
step_done() { TIMINGS+="$(printf '%4ds  %s' $((SECONDS - STEP_T)) "$STEP_NAME")"$'\n'; }

# ─────────── 钉死的下载 ───────────
# python-build-standalone 20261110，CPython 3.12.16，aarch64-apple-darwin，install_only_stripped。
# sha256 和 GitHub release 上该文件的 digest 一致。
PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261110/cpython-3.12.16%2B20261110-aarch64-apple-darwin-install_only_stripped.tar.gz"
PBS_SHA256="2f11b8aa3726bdbd87dd9eb76568412faddf4f47e26913fa45d6a2e424972acd"

# 运行时 wheel（cp312、macOS 14 arm64 能用的那一个）。格式：sha256  URL
# 由 voice_gateway/pyproject.toml + task_server/pyproject.toml 的 dependencies（去掉 silero-vad）
# 加 onnxruntime>=1.29 解出来，再单列 silero-vad（只要模型）。
RUNTIME_WHEELS=$(cat <<'LIST'
6bc31bbbec6dfaaedc1676dbc11dbda96fe22a2b5c400e9ebad113fec44a9dc6  https://files.pythonhosted.org/packages/5e/b1/9530d6bee606979d54501adcc767d958a38929827f11a524b0d93429d2ad/annotated_doc-0.0.7-py3-none-any.whl
f072f4d804ea359e4eaf198b1af7a8b0943881a87f31bb764f8bf219bb9419e0  https://files.pythonhosted.org/packages/99/91/8acff4f5e50511b911bbccb72b8628a49c68ce14148cd9f6431094859a90/annotated_types-0.8.0-py3-none-any.whl
c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026  https://files.pythonhosted.org/packages/a9/16/7757fb84c819accc7d7e9af5291b261e4abb8627ee040f99e7d35ef2457a/anyio-4.16.0-py3-none-any.whl
c647aa4a12dfbad9333ca4e71fe62ddc36f4e63b2d260a37a8b83d2f043ac309  https://files.pythonhosted.org/packages/64/b4/17d4b0b2a2dc85a6df63d1157e028ed19f90d4cd97c36717afef2bc2f395/attrs-26.1.0-py3-none-any.whl
7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f  https://files.pythonhosted.org/packages/6d/39/5eec3296860b94ac20bb8ed807725b88f6adfab3f343df592afd975f5f86/certifi-2026.11.20-py3-none-any.whl
f81b3b8f3d4e343550fa4baa0e479bba9f2d29ce9c2e9b51d1ce1718d7442fcf  https://files.pythonhosted.org/packages/54/7d/16e5a096677b5e313ca80cd5e5170efa3ea44624a82bb111925522da64b1/cffi-2.1.1-cp312-cp312-macosx_11_0_arm64.whl
fc47be7d01732dbdd59cc97f9131c6fa211496e2038d6c8b6217fdc9cca48f7b  https://files.pythonhosted.org/packages/13/f5/4799d4bb28d804244cdfe567f7d23270ce20a8991b9eb2eb4c891b19e01b/claude_agent_sdk-0.2.190-py3-none-macosx_11_0_arm64.whl
8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37  https://files.pythonhosted.org/packages/31/7d/164b7ffc8624fe9efb4221bf9af485d5c1e41b9ae118045d2b6dc5457d8b/click-8.5.1-py3-none-any.whl
bd30acaa76c9f3a0037cb2a9250558bf207b98b9fc97dc1322654986f8a789c2  https://files.pythonhosted.org/packages/49/7f/8e4e67c45d820ac683a7c99e0542f2f2a30cc7431f1233bda41669edbd29/cryptography-51.0.1-cp311-abi3-macosx_11_0_arm64.whl
152bb705f68001b485d84082cd542b33629515ec6c17038e4bc868581de8a8c1  https://files.pythonhosted.org/packages/47/8b/384714796410f3b953ecd5487ba70d0df8ee5dd9021dd9165e598f962e16/fastapi-0.165.2-py3-none-any.whl
7634f50c427838bb021c2d66a3d1168e9d199b0607e6329399f04846d42e20b4  https://files.pythonhosted.org/packages/e8/2d/d2a548598be01649e2d46231d151a6c56d10b964d94043a335ae56ea2d92/flatbuffers-25.12.19-py2.py3-none-any.whl
63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86  https://files.pythonhosted.org/packages/04/4b/29cac41a4d98d144bf5f6d33995617b185d14b22401f75ca86f384e87ff1/h11-0.16.0-py3-none-any.whl
2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55  https://files.pythonhosted.org/packages/7e/f5/f66802a942d491edb555dd61e3a9961140fd64c90bce1eafd741609d334d/httpcore-1.0.9-py3-none-any.whl
6e41b9eb2ab5ec4a295cdb5aafe829bc927870fea18c08b68a59e38401727486  https://files.pythonhosted.org/packages/66/7c/20362d5cb203f5be2b182128967b5fb77dbeb159a5bcda4402468c9b24b0/httpcore2-2.18.0-py3-none-any.whl
f9ccc9884241efceb4547a92955d128574c864681f11b7ea3ecbde295fafbe8b  https://files.pythonhosted.org/packages/da/ed/0916b8b7ebd1deeaf22acba71b68c57b4b6b69aa1918f3812dea208b4276/httptools-0.9.0-cp312-cp312-macosx_11_0_arm64.whl
6734dcf742ced6e8018e45d3f9f7728975b6b3e1085a24f3e2c056069d858bd1  https://files.pythonhosted.org/packages/82/c6/dddba524648da23345e446e6413530474e19e44122dba752d34ae7c4ae57/httpx-0.29.0-py3-none-any.whl
38208e71fc37da11d103abdcfa47811d3c18eb0f4d1bcab87c7734fc8857e9bf  https://files.pythonhosted.org/packages/a8/a5/fe74fb4529649e553510ab82feb8108e2994935b52ff7e6afe7188d895ed/httpx2-2.18.0-py3-none-any.whl
387ab0bbea1ee7a196ea5b24eb007bad0242cc3127fe96713939942bc9e720d7  https://files.pythonhosted.org/packages/1a/b2/3b613e8a32f9de30d202ae40031f4946248eb716797a3ecb4fc9d9610ef5/idna-3.21-py3-none-any.whl
d489f15263b8d200f8387e64b4c3a75f06629559fb73deb8fdfb525f2dab50ce  https://files.pythonhosted.org/packages/69/90/f63fb5873511e014207a475e2bb4e8b2e570d655b00ac19a9a0ca0a385ee/jsonschema-4.26.0-py3-none-any.whl
98802fee3a11ee76ecaca44429fda8a41bff98b00a0f2838151b113f210cc6fe  https://files.pythonhosted.org/packages/41/45/1a4ed80516f02155c51f51e8cedb3c1902296743db0bbc66608a0db2814f/jsonschema_specifications-2025.9.1-py3-none-any.whl
dd0c44c089d16453e8ae31a3877a0054d7a2314caaa81f5e0541b9b1734b2377  https://files.pythonhosted.org/packages/20/d7/4a2878f128df729db3ca04e71bfce26405cc2e0c9ebe19c592feeb4c61b9/mcp-2.3.0-py3-none-any.whl
968efdbdaedfab06adae40d378a34395f1090c5921d4be3c9cde283aaf76d91d  https://files.pythonhosted.org/packages/ce/48/32583066b155bb5d4507e7887dc88ee23118cc4de8e2a12870c49719e2a8/mcp_types-2.3.0-py3-none-any.whl
a3856a97e48ed8371c680fb04120b99fbcc29f2076ebe6dc3deb34f77947c5ca  https://files.pythonhosted.org/packages/8a/92/6de34324a266b73c04ba977db5864b9016500076b26f09078a565f527d34/numpy-2.5.5-cp312-cp312-macosx_14_0_arm64.whl
d52510bbbcc880c13b826f7d75cdf33ac5cf0bb864d960000fc29ce73f0cb83e  https://files.pythonhosted.org/packages/6f/a4/480cd367bc135dd9951c89d461cc6af6be9302cd2ce91e231f6cb0e7ee1b/onnxruntime-1.32.0-cp312-cp312-macosx_14_0_arm64.whl
d1250d198381c8e55dc42239e073a9c413cd4149281419971ab766f9e8e2e4b5  https://files.pythonhosted.org/packages/f1/f0/20152aa78eaed1f3546b5ab5694084370244c562f930f74c4ad8a31170dd/opentelemetry_api-1.46.1-py3-none-any.whl
81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2  https://files.pythonhosted.org/packages/ba/7b/5504f91c9c2733f693d7759e50ede5d27119d4da7e5836c46d3b5ff81d56/packaging-26.4-py3-none-any.whl
cbc70b17ee27e28894c7fee8bb04be1abead49e936bc70eb60052531eee2079e  https://files.pythonhosted.org/packages/32/72/98342feb672507c8f3a69e34b4fa8961f608edba5c1a48a6f47156d92cb5/protobuf-7.36.2-cp310-abi3-macosx_10_9_universal2.whl
a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e  https://files.pythonhosted.org/packages/b6/ae/315bbeee126a769cbde43cf4908acb4b40408d8bf8bbf334dd7368d8dadf/pycparser-3.12-py3-none-any.whl
653a2ad9f6d8858529c77c72717d0ea991d6c6837fe683246b2f4b2bbfc3fadc  https://files.pythonhosted.org/packages/8a/8c/824a686c4ba815ddb0722f9e66272088bccd4e1ae1d2f7015375e4a4fc7f/pydantic-2.14.4-py3-none-any.whl
a9bcf23628860d5a90cacdc188ee3b7d0547a38eb985214f03e7002a6ca0e558  https://files.pythonhosted.org/packages/9f/6f/4e172894c2a4ca3bacd6c5f823ea5576df25eafe7593ffeb3576895b92aa/pydantic_core-2.50.5-cp312-cp312-macosx_11_0_arm64.whl
4847e7bee4579e8cc3c74beb22e462807270811e6aaadb4d07271a481e9daa75  https://files.pythonhosted.org/packages/d3/35/b4540541f66c9bd9508e44e1147af2032a43bed1f279a696c22dfa4e0e4e/pydantic_settings-2.16.4-py3-none-any.whl
42d59d631f7768a1028a64c7ff581a9bf7519804daf91fc5b6c56e30eec5e193  https://files.pythonhosted.org/packages/50/ca/44de4e75f8aadc457f0634be3b542815078ded46dca30efb960edeecad6e/pyjwt-2.15.1-py3-none-any.whl
42269a8a5b3fd54ffa6f3d84b18abed50064717576b4ecf03dc4a55d8aa04fdc  https://files.pythonhosted.org/packages/60/d1/38f3a3405989a89ac18390803e70c6ad7c7760da4f9b83cbeca0c44a0c72/python_dotenv-1.2.4-py3-none-any.whl
ebacd224bd686eee2f9aa1066a657affe07435a185834e05e5235e2e59173e91  https://files.pythonhosted.org/packages/f5/0e/090c52b122d8ec5fa37942c1410fea9cf04ce98bca0c84dde7f0aa11594d/python_multipart-0.0.34-py3-none-any.whl
4d30c2f186612bd2f9f07c08a4c96721af59cfc8da3ec7cb27dfa2834e8bb019  https://files.pythonhosted.org/packages/c7/30/efaabf2d135d11f32cbd4752f3b7df0d592894ee3ca252bbba013a7d5891/pyyaml-6.0.4-cp312-cp312-macosx_11_0_arm64.whl
381329a9f99628c9069361716891d34ad94af76e461dcb0335825aecc7692231  https://files.pythonhosted.org/packages/2c/58/ca301544e1fa93ed4f80d724bf5b194f6e4b945841c5bfd555878eea9fcb/referencing-0.37.0-py3-none-any.whl
e21c1429e205828ea886a2293a4a2c8e01f4c25d9893ca330e97a6cf73f52e7b  https://files.pythonhosted.org/packages/90/81/ac6a0d064982251856ce009c9e1dd51a34110b3c055aa7d1aad18b4899a3/rpds_py-2026.9.1-cp312-cp312-macosx_11_0_arm64.whl
2f6da418d1f1e0fddd844478f41680e794e6051915791a034ff65e5f100525a2  https://files.pythonhosted.org/packages/e9/44/75a9c9421471a6c4805dbf2356f7c181a29c1879239abab1ea2cc8f38b40/sniffio-1.3.1-py3-none-any.whl
c1bb3af0508c6c24cd4ab6257047654bbec01456a424bed36b36e8020cd7a37f  https://files.pythonhosted.org/packages/78/4d/6b0380b7dbb965b84c3368c0bfd85aa6ba1b9b825e9b8f42b8643efbab11/sse_starlette-3.7.1-py3-none-any.whl
478c0ab3b4ced6e82719849c118fa406f0278a3499c1a898cd15cd31bdc38ce4  https://files.pythonhosted.org/packages/88/2e/947cfe02def9371c07cd5bf5b6b61c829e9aecb9904db02a66cfafbc1eec/starlette-1.10.0-py3-none-any.whl
e081a26d6c373e6d201eca24eede26d8ffab07f88f477822e679183428d3d91e  https://files.pythonhosted.org/packages/a9/18/489c97b834dfff9cf2fc2507cede4bcd4b11e67f84bc462acd1992496f86/structlog-26.1.0-py3-none-any.whl
9aaaedaefaf06d8b206278cf8b5012bc897f485a874503501e12d776df78951c  https://files.pythonhosted.org/packages/51/e9/3a7820be2bb0fe53b6bc9c3be26d3d1158004e4c3ab953aa6840b955b1e9/truststore-0.10.5-py3-none-any.whl
481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8  https://files.pythonhosted.org/packages/49/d3/b8441a820a491ddfc024b0b0cf0393375b75ea13866d9c66727e54c2fc80/typing_extensions-4.16.0-py3-none-any.whl
bc210535442b39e1bf2805e0c7a17dfd6a4ace760c84c7f7d16245d23a6b1c39  https://files.pythonhosted.org/packages/de/0c/ea2544850a7c135e15033a5c7a8e7211136184b7ae63e2239d557c2b3019/typing_inspection-0.4.5-py3-none-any.whl
bee604c5af6e15fb0584913c632b222c09db1048c26fc05053203207c4b9e37d  https://files.pythonhosted.org/packages/d2/05/3f8e143f2180eb21ed5e28b3c319143960c797c68852744c4d9116480928/uvicorn-0.55.0-py3-none-any.whl
93935ab27b6eaef4c3e5489aebc84284f0644592f7ab516df60ee1b27eaf5eb3  https://files.pythonhosted.org/packages/05/98/04e766a6de99e6f7f955ecb7829e8d5a557de3427cb85be2236de54dda0c/uvloop-0.23.0-cp312-cp312-macosx_10_13_universal2.whl
bbc1198edfdc90fda0600f825aa94150f428dfcbf8138746f55998e0e660d64c  https://files.pythonhosted.org/packages/c7/8a/894799b485fe9473ad10422a0d9668e53fb78e3a2b5cc6061159572844ad/watchfiles-1.3.0-cp310-abi3-macosx_11_0_arm64.whl
bcad49104711f88b2b7c3ba166de172857d837248205e541b044a552558fecc3  https://files.pythonhosted.org/packages/74/b6/cff249107473f149c6c916a49cba967379fa63b0a7d2dce6896d6848f0a3/websockets-17.4-cp312-cp312-macosx_11_0_arm64.whl
4ac390372ab796e13051684f3f61bb87e2ee49ed947626285f4d55a19e6a3b90  https://files.pythonhosted.org/packages/45/e4/5b8e7edbd7dd64c56a5f2b6794cef3479a9cf6953cd369386a94e5a45f21/silero_vad-6.3-py3-none-any.whl
LIST
)

# 编我们自己两个 wheel 用的构建后端（hatchling）和它的依赖。不进产物。
BUILD_WHEELS=$(cat <<'LIST'
415290b84f464d2884303fca8974d38e7b85579069fab02a15db0828fbb1446d  https://files.pythonhosted.org/packages/32/64/4afe5dd77b2939a93e8c9513f8082dbd049ecba9c1484a379a0f6ae29d6b/hatchling-1.33.0-py3-none-any.whl
81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2  https://files.pythonhosted.org/packages/ba/7b/5504f91c9c2733f693d7759e50ede5d27119d4da7e5836c46d3b5ff81d56/packaging-26.4-py3-none-any.whl
a00ce642f577bf7f473932318056212bc4f8bfdf53128c78bbd5af0b9b20b189  https://files.pythonhosted.org/packages/f1/d9/7fb5aa316bc299258e68c73ba3bddbc499654a07f151cba08f6153988714/pathspec-1.1.1-py3-none-any.whl
7dd7b0d8832ba3cb632c306926ded123429211b83641b35dc5c41ad2d34f9bec  https://files.pythonhosted.org/packages/40/9e/2b38731e0fc536806f16490e1a12d7f0dc2a1235aa8cc07bcc75416a7daa/pluggy-1.7.0-py3-none-any.whl
a83ce6de3b648e68dd9b50aabadad749ba823eb58b1d026f3c0a283c4767a9c1  https://files.pythonhosted.org/packages/c3/49/6b0a22e69c844c0b18cb66c206bdd791693d0cf845badc5f84e6448f2192/tomlkit-0.15.3-py3-none-any.whl
8b1ff4f9c191b1040b71c37f1e445ab99732911e3cd91de52838453a854d7a17  https://files.pythonhosted.org/packages/30/81/0da8afb52a71d0a4f2bd3152357b1a441e393b286374802b9d3addab4ab5/trove_classifiers-2026.9.21.13-py3-none-any.whl
LIST
)

# fetch <sha256> <url> <目录>：已缓存且校验通过就不再下载；校验不过直接失败。
fetch() {
    local sha="$1" url="$2" dir="$3"
    local name; name="$(basename "$url")"; name="${name//%2B/+}"
    local dest="$dir/$name"
    if [ -f "$dest" ] && [ "$(shasum -a 256 "$dest" | cut -d' ' -f1)" = "$sha" ]; then
        return 0
    fi
    curl -fsSL --retry 3 --retry-delay 2 -o "$dest.part" "$url"
    local got; got="$(shasum -a 256 "$dest.part" | cut -d' ' -f1)"
    if [ "$got" != "$sha" ]; then
        rm -f "$dest.part"
        echo "sha256 不符：${name}（要 ${sha}，下到的是 ${got}）" >&2
        return 1
    fi
    mv "$dest.part" "$dest"
}
export -f fetch

# ─────────── 1. 解释器 ───────────
step "下载并核对解释器"
fetch "$PBS_SHA256" "$PBS_URL" "$CACHE"
step_done

step "解压到 $PYROOT"
rm -rf "${CONTENTS:?}" "${OUT:?}/python"   # $OUT/python：老版本脚本的产物位置
mkdir -p "$RUNTIME" "$CONTENTS/Helpers" "$CONTENTS/Frameworks"
tar -xzf "$CACHE/$(basename "${PBS_URL//%2B/+}")" -C "$RUNTIME"
[ -x "$PYROOT/bin/python3.12" ] || { echo "解压出来的目录不对：没有 python/bin/python3.12" >&2; exit 1; }
# 构建时用的解释器（装包、编字节码）。签名前删掉，包里不带。
PY="$PYROOT/bin/python3.12"
step_done

step "编启动器 Ahoy Services（${VERSION}，构建 ${BUILD}）"
# 要用解释器的头文件，所以在下面删 include/ 之前编。
bash "$REPO_ROOT/apps/AhoyServices/build.sh" --python "$PYROOT" --out "$LAUNCHER" --version "$VERSION" --build "$BUILD"
step_done

# ─────────── 2. wheel ───────────
step "下载并核对 wheel（$(printf '%s\n' "$RUNTIME_WHEELS" | wc -l | tr -d ' ') 个运行时 + $(printf '%s\n' "$BUILD_WHEELS" | wc -l | tr -d ' ') 个构建用）"
printf '%s\n' "$RUNTIME_WHEELS" | awk -v d="$CACHE/wheels" '{print $1, $2, d}' \
    | xargs -P 8 -n 3 bash -c 'fetch "$0" "$1" "$2"'
printf '%s\n' "$BUILD_WHEELS" | awk -v d="$CACHE/build-wheels" '{print $1, $2, d}' \
    | xargs -P 8 -n 3 bash -c 'fetch "$0" "$1" "$2"'
step_done

step "编 voice_gateway、task_server 的 wheel（非 editable）"
# 我们自己两个包的版本号就是仓库根的 VERSION（scripts/check-version.sh 查着）。
PKG_VERSION="$(tr -d '[:space:]' < "$REPO_ROOT/VERSION")"
# 构建后端只从刚核对过的 wheel 里装，不碰网络。
printf '%s\n' "$BUILD_WHEELS" | sed -E 's#.*/([^/]+)-([^-]+)-py[^/]*\.whl$#\1==\2#; s#_#-#g' > "$WORK/build-constraints.txt"
for pkg in voice_gateway task_server; do
    uv build --quiet --wheel --no-index --find-links "$CACHE/build-wheels" \
        --build-constraint "$WORK/build-constraints.txt" \
        --out-dir "$WORK/own" "$REPO_ROOT/$pkg"
done
step_done

step "装进解释器自己的 site-packages"
# 按名字装（不是按文件路径），这样不会生成指向构建机的 direct_url.json。
printf '%s\n' "$RUNTIME_WHEELS" | sed -E 's#.*/([^/]+)-([^-]+)-[^-]+-[^-]+-[^-]+\.whl$#\1==\2#' > "$WORK/pins.txt"
uv pip install --quiet --python "$PY" --break-system-packages \
    --no-index --find-links "$CACHE/wheels" --find-links "$WORK/own" \
    --no-deps --link-mode copy --no-cache \
    -r "$WORK/pins.txt" "voice-gateway==$PKG_VERSION" "task-server==$PKG_VERSION"
step_done

# ─────────── 3. 修剪 ───────────
step "删掉用不上的"
SITE="$PYROOT/lib/python3.12/site-packages"
STDLIB="$PYROOT/lib/python3.12"
# SDK 自带的 claude（约 200 MB、没登录、我们不用，见文件头）
rm -rf "$SITE/claude_agent_sdk/_bundled"
# silero-vad：只留模型
find "$SITE/silero_vad" -mindepth 1 -not -path "$SITE/silero_vad/data" \
    -not -path "$SITE/silero_vad/data/silero_vad.onnx" -delete 2>/dev/null || true
[ -f "$SITE/silero_vad/data/silero_vad.onnx" ] || { echo "silero_vad.onnx 不见了" >&2; exit 1; }
# onnxruntime 里只给开发者用的工具（量化、transformers 优化、转换脚本）；推理用不到
rm -rf "$SITE/onnxruntime/tools" "$SITE/onnxruntime/transformers" \
       "$SITE/onnxruntime/quantization" "$SITE/onnxruntime/datasets"
# libonnxruntime.*.dylib（约 35 MB）是给 C API 用的；Python 绑定 onnxruntime_pybind11_state.so
# 自己带着整个运行时，不链接它（otool -L 核对过）。万一哪天新版本改成链接它，这里会停下来。
if otool -L "$SITE"/onnxruntime/capi/onnxruntime_pybind11_state*.so | grep -q libonnxruntime; then
    echo "onnxruntime 的 Python 绑定链接了 libonnxruntime.dylib，不能删，先看一眼再改脚本" >&2; exit 1
fi
rm -f "$SITE"/onnxruntime/capi/libonnxruntime*.dylib
# 装包工具、GUI、IDLE、测试、2to3
rm -rf "$SITE"/pip "$SITE"/pip-*.dist-info "$SITE"/setuptools* "$SITE"/_distutils_hack "$SITE"/distutils-precedence.pth
rm -rf "$STDLIB"/ensurepip "$STDLIB"/idlelib "$STDLIB"/tkinter "$STDLIB"/turtledemo "$STDLIB"/turtle.py \
       "$STDLIB"/test "$STDLIB"/lib2to3 "$STDLIB"/unittest/test "$STDLIB"/lib-dynload/_tkinter.*.so \
       "$STDLIB"/config-3.12-darwin
rm -rf "$PYROOT"/lib/tcl* "$PYROOT"/lib/tk* "$PYROOT"/lib/itcl* "$PYROOT"/lib/thread* \
       "$PYROOT"/lib/libtcl* "$PYROOT"/lib/pkgconfig "$PYROOT"/include "$PYROOT"/share
# libpython3.12.dylib：启动器链接它（进程里嵌 Python），挪到 Contents/Frameworks。扩展模块不链接它
# （python-build-standalone 的 .so 用 -undefined dynamic_lookup，符号从进程里已加载的 libpython 拿）；
# 哪天有一个链接了，它在新位置上就找不到了，这里先停下来。
mv "$PYROOT/lib/libpython3.12.dylib" "$LIBPYTHON"
rm -f "$PYROOT"/lib/libpython3*.dylib
while IFS= read -r -d '' f; do
    if otool -L "$f" 2>/dev/null | tail -n +2 | grep -q libpython; then
        echo "$f 链接了 libpython，挪到 Frameworks 之后会找不到，先看一眼再改脚本" >&2; exit 1
    fi
done < <(find "$PYROOT" -type f \( -name '*.so' -o -name '*.dylib' \) -print0)
find "$PYROOT" -name '*.a' -delete
# bin/ 只留解释器本身：pip、idle、pydoc、2to3、*-config，以及装包时生成的入口脚本
# （它们的 shebang 写死了构建机上的绝对路径，挪走就坏；我们用 -m 起服务，不需要）
find "$PYROOT/bin" -mindepth 1 \( -not -name 'python3.12' -not -name 'python3' -not -name 'python' \) -exec rm -rf {} +
# 各个包自带的测试
find "$SITE" -type d \( -name tests -o -name test \) -prune -exec rm -rf {} +
# 记录了构建机路径的安装元数据
find "$SITE" -name direct_url.json -delete
find "$PYROOT" -type d -name __pycache__ -prune -exec rm -rf {} +
# universal2 的库（uvloop、protobuf 等）只留 arm64 那一半
while IFS= read -r -d '' f; do
    if [ "$(lipo -archs "$f" 2>/dev/null)" != arm64 ] && lipo -archs "$f" 2>/dev/null | grep -qw arm64; then
        lipo -thin arm64 "$f" -output "$f.thin" && mv "$f.thin" "$f"
    fi
done < <(find "$PYROOT" -type f \( -name '*.so' -o -name '*.dylib' \) -print0)
step_done

# ─────────── 4. 字节码 ───────────
step "装自检模块、预编译 .pyc（unchecked-hash，-s/-p 去掉构建机路径）"
# ahoy_selfcheck：`Ahoy Services selfcheck` 跑的模块（导入每个 C 扩展、跑一次 VAD），随包带着，出了问题也能在
# 用户机器上跑一遍。
cp "$REPO_ROOT/apps/AhoyServices/ahoy_selfcheck.py" "$SITE/ahoy_selfcheck.py"
# -B：compileall 自己要导入几十个标准库模块（multiprocessing、concurrent.futures、re……），不带 -B 的话解释器
# 导入时顺手给它们各写一份 .pyc——按修改时间校验的那种，里面记的是这台机器上的绝对路径；接着 compileall
# 一看「已经有了、时间对得上」就跳过，这几十份就原样进了包（出过：74 个 .pyc 带着 /Users/<用户名>/…）。
# -I 会忽略 PYTHONDONTWRITEBYTECODE，所以只能用 -B；-j 起的子进程会继承 -B。
# -f：不管已经有什么，全部重编——包里的 .pyc 只能是这一条命令编出来的。
"$PY" -I -B -m compileall -q -f -j 0 --invalidation-mode unchecked-hash \
    -s "$OUT" -p "/" "$STDLIB" > "$WORK/compileall.log" \
    || { echo "  有文件编不了（多半是包里给别的 Python 版本准备的模板），没编的照样从源码跑："; \
         grep -E '^\*\*\*|Error' "$WORK/compileall.log" | head -5 | sed 's/^/    /'; }
step_done

# 清单要的东西趁构建用的解释器还在先拿到；然后删掉它（包里不带 python 可执行文件，见文件头）。
# 都带 -B（-I 下 PYTHONDONTWRITEBYTECODE 不起作用）：没编成 .pyc 的模块被导入时，别在这里补写一份带本机路径的。
PYVER="$("$PY" -I -B -c 'import sys; print(sys.version.split()[0])')"
PACKAGES="$("$PY" -I -B -c '
from importlib.metadata import distributions
for d in sorted(distributions(), key=lambda d: d.name.lower()):
    lic = d.metadata.get("License-Expression") or d.metadata.get("License") or "?"
    lic = lic.strip().splitlines()[0][:80] if lic.strip() else "?"
    print(f"{d.name}=={d.version}  # {lic}")
')"
rm -rf "${PYROOT:?}/bin"
unset PY

# ─────────── 5. 自检 ───────────
# 用启动器本身跑（和服务同一个进程、同一套 entitlements）：导入每一个带 C 扩展的模块，再真跑一次 VAD 推理。
# 签名前跑一次，签名后（hardened runtime 下）再跑一次。顺带核对：没往包里写 __pycache__、
# 启动器报的版本 / 构建号 / Python 版本对得上。
selfcheck() {
    touch "$WORK/selfcheck-start"
    "$LAUNCHER" selfcheck
    if [ -n "$(find "$CONTENTS" -newer "$WORK/selfcheck-start" -print -quit)" ]; then
        echo "自检往包里写了东西（多半是 __pycache__：解释器的 write_bytecode 没关）：" >&2
        find "$CONTENTS" -newer "$WORK/selfcheck-start" | head -5 >&2
        exit 1
    fi
    "$LAUNCHER" --print-plan ws > "$WORK/plan.txt"
    grep -qx "version=$VERSION" "$WORK/plan.txt" && grep -qx "build=$BUILD" "$WORK/plan.txt" \
        && grep -qx "python_version=$PYVER" "$WORK/plan.txt" \
        || { echo "启动器报的版本 / 构建号 / Python 版本不对：" >&2; cat "$WORK/plan.txt" >&2; exit 1; }
}
step "导入自检（签名前）"
selfcheck
step_done

# ─────────── 6. 签名 ───────────
if [ "$DO_SIGN" = 1 ]; then
    # ad-hoc 签名没有 Team ID，而 hardened runtime 的库校验（library validation）只放行
    # 「和进程同一个 Team ID」或 Apple 自己签的库：ad-hoc 的启动器加载 ad-hoc 的 libpython / .so 会被拒
    # （dlopen: "mapping process and mapped file (non-platform) have different Team IDs"，
    # 实测 numpy、pydantic_core 都倒在这里）。所以 ad-hoc 时启动器带 disable-library-validation，
    # 这只是 ad-hoc 的替身；真 Developer ID 签名时所有文件同一个 Team ID，预计什么 entitlement 都不用
    # （要在真证书上再验一次）。两份文件都在 apps/AhoyServices/，文件头写着为什么。
    if [ -z "$ENTITLEMENTS" ]; then
        if [ "$SIGN_ID" = "-" ]; then
            ENTITLEMENTS="$REPO_ROOT/apps/AhoyServices/AhoyServices-adhoc.entitlements"
        else
            ENTITLEMENTS="$REPO_ROOT/apps/AhoyServices/AhoyServices.entitlements"
        fi
    fi
    step "签名（身份：${SIGN_ID}，hardened runtime，启动器 entitlements：$(basename "$ENTITLEMENTS")）"
    # 由内而外：先签所有 .so / .dylib（含 Frameworks 里的 libpython），最后签启动器（只有它带 entitlements）。
    # 不用 --deep：它会给库也套上 entitlements，而且签名顺序不可控。
    TS_FLAG="--timestamp=none"
    [ "$SIGN_ID" = "-" ] || TS_FLAG="--timestamp"
    find "$PYROOT" "$CONTENTS/Frameworks" -type f \( -name '*.so' -o -name '*.dylib' \) -print0 \
        | xargs -0 -n 50 codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG"
    # 万一有别的 Mach-O（没有扩展名的可执行文件），也签上
    while IFS= read -r -d '' f; do
        case "$f" in *.so|*.dylib) continue ;; esac
        if file -b "$f" | grep -q 'Mach-O'; then
            codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" "$f"
        fi
    done < <(find "$PYROOT" -type f -perm -u+x -print0)
    # identifier 取嵌进去的 Info.plist 的 CFBundleIdentifier（com.speech2agent.services）。
    codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" \
        --entitlements "$ENTITLEMENTS" "$LAUNCHER"
    # 逐个核对
    bad=0
    while IFS= read -r -d '' f; do
        if file -b "$f" | grep -q 'Mach-O'; then
            codesign --verify --strict "$f" 2>/dev/null || { echo "  签名核对失败：$f" >&2; bad=1; }
        fi
    done < <(find "$CONTENTS" -type f -print0)
    [ "$bad" = 0 ] || exit 1
    step_done

    step "导入自检（签名后，hardened runtime）"
    selfcheck
    step_done
fi

# ─────────── 7. 清单与大小 ───────────
step "清单与大小"
{
    echo "# build-python-bundle.sh 产物清单（$(date '+%Y-%m-%d %H:%M')）"
    echo "# 解释器：${PYVER}（$(basename "${PBS_URL//%2B/+}")），嵌在启动器 Ahoy Services 里（${VERSION}，构建 ${BUILD}）"
    echo "# 签名：$([ "$DO_SIGN" = 1 ] && echo "${SIGN_ID}，hardened runtime，启动器 entitlements $(basename "$ENTITLEMENTS")" || echo 未签)"
    echo
    printf '%s\n' "$PACKAGES"
    echo
    echo "# 大小"
    echo "Contents 总计：$(du -sh "$CONTENTS" | cut -f1)（运行时 $(du -sh "$PYROOT" | cut -f1)，libpython $(du -sh "$LIBPYTHON" | cut -f1)，启动器 $(du -sh "$LAUNCHER" | cut -f1)）"
    echo "Mach-O 个数：$(find "$CONTENTS" -type f \( -name '*.so' -o -name '*.dylib' \) | wc -l | tr -d ' ') 个库 + 启动器"
    echo "最大的几个："
    du -sk "$SITE"/* "$STDLIB" "$LIBPYTHON" 2>/dev/null | sort -rn | head -12 | awk '{printf "  %6.1f MB  %s\n", $1/1024, $2}' \
        | sed "s#$OUT/##"
    echo
    echo "# 各步耗时"
    printf '%s' "$TIMINGS"
    echo "总计 $((SECONDS - T0))s"
} > "$OUT/manifest.txt"
cat "$OUT/manifest.txt"

# ─────────── 怎么更新清单 ───────────
# 1. 用 voice_gateway / task_server 的 dependencies（去掉 silero-vad）加 onnxruntime>=1.29 写一个 req.in，
#    `uv pip compile req.in --python-version 3.12 --python-platform aarch64-apple-darwin -o lock.txt`
#    （onnxruntime 1.24 起只出 macOS 14 的 wheel；不写下限的话 uv 会按 macOS 12 回退到 1.23，
#    多拖进 sympy 等约 80 MB。）再追加 silero-vad==<版本>。
# 2. 对每一行 name==version 查 https://pypi.org/pypi/<name>/<version>/json，挑 cp312 / macOS 14 arm64
#    能用的那个 wheel，把它的 sha256 和 url 填进上面的 RUNTIME_WHEELS。构建后端同理（hatchling 和依赖）。
# 3. 解释器：python-build-standalone 的 release 页面上 *-aarch64-apple-darwin-install_only_stripped.tar.gz
#    的 digest 就是 sha256。
#
# 还没做（等 Developer ID 证书）：--sign 换成真身份时会带 --timestamp（要联网到 Apple 的时间戳服务）；
# 整个 App 打包后用 notarytool 公证、stapler 钉票。
